"""Forensic, fail-closed repair for the reviewed Tier A identity incident.

Dry-run is the default.  Apply mode requires an explicit stopped-backend
acknowledgement, a new SQLite backup path, and a new JSON report path.  The
repair never rewrites append-only snapshots; their current identity is resolved
at read time by ``canonical_identity_resolver``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable

from sqlalchemy import create_engine, or_, text
from sqlalchemy.orm import Session, sessionmaker

from backend.core.tier_a_catalog import TIER_A_LEAGUES
from backend.models.database import TeamCanonical, TeamProviderId, TeamStats
from backend.scraper.espn import canonical_season
from backend.services.canonical_identity_resolver import resolve_canonical_id
from backend.services.team_identity_merge import merge_canonical_entities
from backend.services.team_identity_service import identity_team_names, normalize_team_name
from backend.services.tier_a_coverage_service import build_tier_a_coverage


class RepairSafetyError(RuntimeError):
    """A precondition or post-repair acceptance check failed."""


# (historical/loser, current/survivor).  These IDs were manually reviewed in
# Phase 4; the tool must not infer or fuzzy-expand this list.
REVIEWED_REDIRECTS: tuple[tuple[int, int], ...] = (
    (899, 1586),
    (400, 1587),
    (2362, 1031),
    (2343, 1627),
    (1258, 1627),
    (1186, 1632),
    (2342, 1632),
)

# (provider, provider ID, canonical ID, provider-native display name).
EXPECTED_PROVIDER_OWNERS: tuple[tuple[str, str, int, str], ...] = (
    ("sofascore", "2889", 1632, "Royal Antwerp FC"),
    ("sofascore", "2898", 1627, "RC Sporting Charleroi"),
    ("whoscored", "752", 1632, "Antwerp"),
    ("whoscored", "260", 1627, "Charleroi"),
)

TARGET_CANONICAL_IDS = {1627, 1632}
TARGET_PROVIDER_IDS = {"2889": 1632, "2898": 1627}
ACTIVE_JOB_STATUSES = {"QUEUED", "RUNNING"}
IDENTITY_COLUMNS = {
    "id",
    "team_name",
    "canonical_team_id",
    "sofascore_team_id",
    "league",
    "season",
    "updated_at",
}


def backend_is_running() -> bool:
    """Detect this repo's API process without confusing unrelated services."""
    repository = Path(__file__).resolve().parents[2]
    proc = Path("/proc")
    if not proc.is_dir():
        # Non-Linux operators still have to provide the explicit stopped ack.
        return False
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(
                "utf-8",
                errors="replace",
            )
            working_directory = (entry / "cwd").resolve()
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if (
            "backend.main:app" in command
            and (
                working_directory == repository
                or repository in working_directory.parents
            )
        ):
            return True
    return False


def _sqlite_connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    return sqlite3.connect(str(path), timeout=30)


def _integrity(path: Path) -> str:
    with _sqlite_connect(path, readonly=True) as conn:
        rows = [str(row[0]) for row in conn.execute("PRAGMA integrity_check")]
    return "ok" if rows == ["ok"] else "; ".join(rows)


def _has_redirect_column(path: Path) -> bool:
    with _sqlite_connect(path, readonly=True) as conn:
        columns = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(teams_canonical)")
        }
    return "merged_into_canonical_id" in columns


def _ensure_redirect_schema(path: Path) -> None:
    with _sqlite_connect(path) as conn:
        columns = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(teams_canonical)")
        }
        if "merged_into_canonical_id" not in columns:
            conn.execute(
                "ALTER TABLE teams_canonical ADD COLUMN "
                "merged_into_canonical_id INTEGER REFERENCES teams_canonical(id)"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_teams_canonical_merged_into "
            "ON teams_canonical (merged_into_canonical_id)"
        )
        conn.commit()


def _active_tier_a_jobs(path: Path) -> list[int]:
    with _sqlite_connect(path, readonly=True) as conn:
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scrape_jobs'"
        ).fetchone()
        if table is None:
            return []
        return [
            int(row[0])
            for row in conn.execute(
                "SELECT id FROM scrape_jobs "
                "WHERE job_type='TIER_A_TEAM_STATS' "
                "AND status IN ('QUEUED','RUNNING') ORDER BY id"
            )
        ]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _create_backup(source: Path, destination: Path) -> dict[str, Any]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise RepairSafetyError(f"backup path already exists: {destination}")
    try:
        with _sqlite_connect(source, readonly=True) as source_conn:
            with _sqlite_connect(destination) as backup_conn:
                source_conn.backup(backup_conn)
        backup_integrity = _integrity(destination)
        if backup_integrity != "ok":
            raise RepairSafetyError(
                f"backup integrity check failed: {backup_integrity}"
            )
        return {
            "path": str(destination.resolve()),
            "size_bytes": destination.stat().st_size,
            "sha256": _sha256(destination),
            "integrity": backup_integrity,
        }
    except Exception:
        if destination.exists():
            destination.unlink()
        raise


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _canonical_rows(db: Session, has_redirect: bool) -> list[dict[str, Any]]:
    redirect = "merged_into_canonical_id" if has_redirect else "NULL"
    rows = db.execute(text(
        "SELECT id, canonical_name, status, "
        f"{redirect} AS merged_into_canonical_id FROM teams_canonical"
    )).mappings().all()
    return [dict(row) for row in rows]


def _redirect_root(
    redirects: dict[int, int | None],
    canonical_id: int | None,
    *,
    max_hops: int = 16,
) -> int | None:
    if canonical_id is None:
        return None
    current = int(canonical_id)
    seen: set[int] = set()
    for _hop in range(max_hops + 1):
        if current in seen:
            raise RepairSafetyError(f"canonical redirect cycle at {current}")
        seen.add(current)
        target = redirects.get(current)
        if target is None:
            return current
        if int(target) == current:
            raise RepairSafetyError(f"canonical self redirect at {current}")
        current = int(target)
    raise RepairSafetyError(f"canonical redirect hop limit from {canonical_id}")


def _target_team_stats(db: Session) -> list[TeamStats]:
    reviewed_ids = {item for pair in REVIEWED_REDIRECTS for item in pair}
    return (
        db.query(TeamStats)
        .filter(
            TeamStats.league == "Pro League",
            or_(
                TeamStats.canonical_team_id.in_(reviewed_ids),
                TeamStats.sofascore_team_id.in_([2889, 2898]),
            ),
        )
        .order_by(TeamStats.season, TeamStats.id)
        .all()
    )


def _serialize_team_stats(rows: list[TeamStats]) -> list[dict[str, Any]]:
    columns = [column.name for column in TeamStats.__table__.columns]
    return [
        {name: _json_value(getattr(row, name)) for name in columns}
        for row in rows
    ]


def _coverage_duplicate_count(
    db: Session,
    redirects: dict[int, int | None],
) -> int:
    duplicates = 0
    for league in TIER_A_LEAGUES:
        rows = (
            db.query(TeamStats)
            .filter(
                TeamStats.league == league.name,
                TeamStats.season == canonical_season(league.name),
            )
            .all()
        )
        counts: dict[tuple[str, Any], int] = {}
        for row in rows:
            key = (
                ("canonical", _redirect_root(redirects, row.canonical_team_id))
                if row.canonical_team_id is not None
                else ("name", normalize_team_name(row.team_name))
            )
            counts[key] = counts.get(key, 0) + 1
        duplicates += sum(max(0, count - 1) for count in counts.values())
    return duplicates


def _audit(db: Session, *, integrity: str, has_redirect: bool) -> dict[str, Any]:
    canonical_rows = _canonical_rows(db, has_redirect)
    redirects = {
        int(row["id"]): (
            int(row["merged_into_canonical_id"])
            if row["merged_into_canonical_id"] is not None
            else None
        )
        for row in canonical_rows
    }
    canonical_by_id = {int(row["id"]): row for row in canonical_rows}
    provider_rows = db.query(TeamProviderId).all()
    provider_by_key = {
        (str(row.provider), str(row.provider_team_id)): row
        for row in provider_rows
    }
    ownership: list[dict[str, Any]] = []
    provider_mismatches = 0
    for provider, provider_id, expected_id, expected_name in EXPECTED_PROVIDER_OWNERS:
        row = provider_by_key.get((provider, provider_id))
        actual_id = int(row.canonical_team_id) if row is not None else None
        if actual_id != expected_id:
            provider_mismatches += 1
        ownership.append({
            "provider": provider,
            "provider_team_id": provider_id,
            "expected_canonical_id": expected_id,
            "actual_canonical_id": actual_id,
            "provider_team_name": row.provider_team_name if row is not None else None,
            "expected_provider_team_name": expected_name,
        })

    redirect_rows: list[dict[str, Any]] = []
    redirect_missing = 0
    for loser, survivor in REVIEWED_REDIRECTS:
        row = canonical_by_id.get(loser)
        actual = redirects.get(loser)
        ok = row is not None and actual == survivor and row["status"] == "MERGED"
        if not ok:
            redirect_missing += 1
        redirect_rows.append({
            "loser_id": loser,
            "survivor_id": survivor,
            "actual_target_id": actual,
            "status": row["status"] if row is not None else None,
            "ok": ok,
        })

    target_rows = _target_team_stats(db)
    sc_fields = [
        column.name
        for column in TeamStats.__table__.columns
        if column.name.startswith("sc_")
    ]
    contamination: list[int] = []
    for row in target_rows:
        sofa_id = str(row.sofascore_team_id or "")
        expected = TARGET_PROVIDER_IDS.get(sofa_id)
        if expected is None or not any(getattr(row, field) is not None for field in sc_fields):
            continue
        stored = _redirect_root(redirects, row.canonical_team_id)
        if stored != expected:
            contamination.append(int(row.id))

    coverage_statuses = None
    if has_redirect:
        coverage_statuses = {
            row["league_key"]: row["status"]
            for row in build_tier_a_coverage(db)["leagues"]
        }
    return {
        "integrity": integrity,
        "tier_a_registry_count": len(TIER_A_LEAGUES),
        "active_tier_a_job_ids": [
            int(row[0])
            for row in db.execute(text(
                "SELECT id FROM scrape_jobs WHERE job_type='TIER_A_TEAM_STATS' "
                "AND status IN ('QUEUED','RUNNING') ORDER BY id"
            )).all()
        ],
        "provider_ownership": ownership,
        "provider_ownership_mismatches": provider_mismatches,
        "reviewed_redirects": redirect_rows,
        "merged_redirect_missing": redirect_missing,
        "duplicate_logical_rows": _coverage_duplicate_count(db, redirects),
        "source_cross_contamination_rows": contamination,
        "target_team_stats": _serialize_team_stats(target_rows),
        "coverage_statuses": coverage_statuses,
    }


def _planned(before: dict[str, Any]) -> dict[str, int]:
    rows = before["target_team_stats"]
    by_group: dict[tuple[Any, Any], int] = {}
    for row in rows:
        key = (row["league"], row["season"])
        by_group[key] = by_group.get(key, 0) + 1
    return {
        "redirects": int(before["merged_redirect_missing"]),
        "provider_reassignments": int(before["provider_ownership_mismatches"]),
        "mixed_source_rows": len(before["source_cross_contamination_rows"]),
        "duplicate_team_stats_rows": sum(
            max(0, count - 2) for count in by_group.values()
        ),
    }


def _set_if_changed(row: Any, field: str, value: Any) -> int:
    if getattr(row, field) == value:
        return 0
    setattr(row, field, value)
    return 1


def _merge_family_values(
    donors: list[TeamStats],
    field: str,
    quarantined: list[dict[str, Any]],
    *,
    target_id: int,
    season: str,
) -> Any:
    values: list[Any] = []
    for donor in donors:
        value = getattr(donor, field)
        if value is not None and value not in values:
            values.append(value)
    if len(values) <= 1:
        return values[0] if values else None
    quarantined.append({
        "canonical_team_id": target_id,
        "season": season,
        "field": field,
        "values": [_json_value(value) for value in values],
        "reason": "AMBIGUOUS_CONFLICTING_SOURCE_VALUES",
    })
    return None


def _consolidate_target_team_stats(db: Session) -> dict[str, Any]:
    rows = _target_team_stats(db)
    if not rows:
        return {"deleted": 0, "fields_changed": 0, "quarantined": []}
    original_rows = list(rows)
    sc_fields = [
        column.name
        for column in TeamStats.__table__.columns
        if column.name.startswith("sc_")
    ]
    ws_fields = [
        column.name
        for column in TeamStats.__table__.columns
        if column.name.startswith("ws_")
    ]
    generic_fields = [
        column.name
        for column in TeamStats.__table__.columns
        if column.name not in IDENTITY_COLUMNS
        and not column.name.startswith("sc_")
        and not column.name.startswith("ws_")
    ]
    names_by_target = {
        target: {
            normalize_team_name(name)
            for name in identity_team_names(db, target)
            if name
        }
        for target in TARGET_CANONICAL_IDS
    }
    canonical_names = {
        target: db.get(TeamCanonical, target).canonical_name
        for target in TARGET_CANONICAL_IDS
    }

    evidence: dict[int, dict[str, int | None]] = {}
    for row in rows:
        stored = (
            int(resolve_canonical_id(db, row.canonical_team_id))
            if row.canonical_team_id is not None
            else None
        )
        sofa = TARGET_PROVIDER_IDS.get(str(row.sofascore_team_id or ""))
        normalized = normalize_team_name(row.team_name)
        name_target = next(
            (
                target
                for target, names in names_by_target.items()
                if normalized in names
            ),
            None,
        )
        evidence[int(row.id)] = {
            "stored": stored if stored in TARGET_CANONICAL_IDS else None,
            "sofascore": sofa,
            "name": name_target,
        }

    changed_fields = 0
    quarantined: list[dict[str, Any]] = []
    destinations: set[int] = set()
    created: list[TeamStats] = []
    seasons = sorted({str(row.season or "") for row in rows})
    for season in seasons:
        season_rows = [row for row in rows if str(row.season or "") == season]
        for target in sorted(TARGET_CANONICAL_IDS):
            candidates = [
                row
                for row in season_rows
                if target in set(evidence[int(row.id)].values())
            ]
            if not candidates:
                continue

            def is_clean(row: TeamStats) -> bool:
                roots = {
                    value
                    for value in evidence[int(row.id)].values()
                    if value is not None
                }
                return roots == {target}

            clean = [row for row in candidates if is_clean(row)]
            available = [row for row in clean if int(row.id) not in destinations]
            if available:
                destination = max(
                    available,
                    key=lambda row: (
                        evidence[int(row.id)]["stored"] == target,
                        evidence[int(row.id)]["sofascore"] == target,
                        evidence[int(row.id)]["name"] == target,
                        -int(row.id),
                    ),
                )
            else:
                destination = TeamStats(
                    team_name=canonical_names[target],
                    canonical_team_id=target,
                    league="Pro League",
                    season=season or None,
                )
                db.add(destination)
                db.flush()
                rows.append(destination)
                destinations.add(int(destination.id))
                created.append(destination)

            destinations.add(int(destination.id))
            sc_donors = [
                row for row in candidates
                if evidence[int(row.id)]["sofascore"] == target
            ]
            ws_donors = [
                row for row in candidates
                if evidence[int(row.id)]["stored"] == target
                or evidence[int(row.id)]["name"] == target
            ]
            generic_donors = [row for row in candidates if is_clean(row)]

            changed_fields += _set_if_changed(
                destination,
                "team_name",
                canonical_names[target],
            )
            changed_fields += _set_if_changed(
                destination,
                "canonical_team_id",
                target,
            )
            changed_fields += _set_if_changed(destination, "league", "Pro League")
            changed_fields += _set_if_changed(
                destination,
                "season",
                season or None,
            )
            expected_sofa_id = next(
                int(provider_id)
                for provider_id, owner in TARGET_PROVIDER_IDS.items()
                if owner == target
            )
            changed_fields += _set_if_changed(
                destination,
                "sofascore_team_id",
                expected_sofa_id if sc_donors else None,
            )

            for field in sc_fields:
                value = _merge_family_values(
                    sc_donors,
                    field,
                    quarantined,
                    target_id=target,
                    season=season,
                )
                changed_fields += _set_if_changed(destination, field, value)
            for field in ws_fields:
                value = _merge_family_values(
                    ws_donors,
                    field,
                    quarantined,
                    target_id=target,
                    season=season,
                )
                changed_fields += _set_if_changed(destination, field, value)
            for field in generic_fields:
                value = _merge_family_values(
                    generic_donors,
                    field,
                    quarantined,
                    target_id=target,
                    season=season,
                )
                changed_fields += _set_if_changed(destination, field, value)

    deleted = 0
    for row in original_rows:
        if int(row.id) not in destinations:
            db.delete(row)
            deleted += 1
    return {
        "deleted": deleted,
        "fields_changed": changed_fields,
        "created": len(created),
        "quarantined": quarantined,
    }


def _apply_repair(db: Session) -> dict[str, Any]:
    changes: dict[str, Any] = {
        "redirects": 0,
        "provider_reassignments": 0,
        "deleted_team_stats": 0,
        "created_team_stats": 0,
        "team_stats_fields": 0,
        "quarantined_fields": [],
    }
    for loser, survivor in REVIEWED_REDIRECTS:
        if db.get(TeamCanonical, loser) is None or db.get(TeamCanonical, survivor) is None:
            continue
        result = merge_canonical_entities(db, survivor, loser)
        changes["redirects"] += int(result.get("redirects") or 0)
    db.flush()

    for provider, provider_id, target, provider_name in EXPECTED_PROVIDER_OWNERS:
        row = (
            db.query(TeamProviderId)
            .filter(
                TeamProviderId.provider == provider,
                TeamProviderId.provider_team_id == provider_id,
            )
            .first()
        )
        row_changed = 0
        if row is None:
            row = TeamProviderId(
                canonical_team_id=target,
                provider=provider,
                provider_team_id=provider_id,
                provider_team_name=provider_name,
                status="AUTO_VERIFIED",
                confidence=1.0,
                source="tier_a_phase4_forensic_repair",
            )
            db.add(row)
            row_changed = 1
        else:
            row_changed += _set_if_changed(row, "canonical_team_id", target)
            row_changed += _set_if_changed(row, "provider_team_name", provider_name)
            row_changed += _set_if_changed(row, "status", "AUTO_VERIFIED")
            row_changed += _set_if_changed(
                row,
                "source",
                "tier_a_phase4_forensic_repair",
            )
        if row_changed:
            changes["provider_reassignments"] += 1
    db.flush()

    consolidation = _consolidate_target_team_stats(db)
    changes["deleted_team_stats"] = consolidation["deleted"]
    changes["created_team_stats"] = consolidation["created"]
    changes["team_stats_fields"] = consolidation["fields_changed"]
    changes["quarantined_fields"] = consolidation["quarantined"]
    db.flush()
    return changes


def _assert_acceptance(before: dict[str, Any], after: dict[str, Any]) -> None:
    failures: list[str] = []
    if after["tier_a_registry_count"] != 17:
        failures.append("Tier A registry no longer contains 17 leagues")
    if after["active_tier_a_job_ids"]:
        failures.append("active Tier A jobs remain")
    if after["provider_ownership_mismatches"]:
        failures.append("provider ownership remains incorrect")
    if after["merged_redirect_missing"]:
        failures.append("reviewed merge redirects remain missing")
    if after["duplicate_logical_rows"]:
        failures.append("duplicate Tier A logical rows remain")
    if after["source_cross_contamination_rows"]:
        failures.append("source cross-contamination remains")
    before_status = before.get("coverage_statuses") or {}
    after_status = after.get("coverage_statuses") or {}
    stale_before = {key for key, value in before_status.items() if value == "stale"}
    if any(after_status.get(key) != "stale" for key in stale_before):
        failures.append("stale coverage was incorrectly promoted")
    if failures:
        raise RepairSafetyError("acceptance failed: " + "; ".join(failures))


def _write_report(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def run_repair(
    *,
    database_path: str | Path = "football.db",
    apply: bool = False,
    backup_path: str | Path | None = None,
    report_path: str | Path | None = None,
    confirm_backend_stopped: bool = False,
    backend_probe: Callable[[], bool] = backend_is_running,
) -> dict[str, Any]:
    database = Path(database_path).resolve()
    if not database.is_file():
        raise RepairSafetyError(f"database not found: {database}")
    integrity = _integrity(database)
    if integrity != "ok":
        raise RepairSafetyError(f"database integrity failed: {integrity}")
    active_jobs = _active_tier_a_jobs(database)

    if apply:
        if not confirm_backend_stopped:
            raise RepairSafetyError(
                "apply requires explicit backend stopped confirmation"
            )
        if backend_probe():
            raise RepairSafetyError("backend appears to still be running")
        if active_jobs:
            raise RepairSafetyError(
                f"active Tier A scrape jobs block repair: {active_jobs}"
            )
        if backup_path is None or report_path is None:
            raise RepairSafetyError("apply requires backup and report paths")
        backup = Path(backup_path).resolve()
        report = Path(report_path).resolve()
        if backup == database or report == database or backup == report:
            raise RepairSafetyError("database, backup, and report paths must differ")
        if report.exists():
            raise RepairSafetyError(f"report path already exists: {report}")
        # Preflight report writability before the database transaction.
        _write_report(report, {"status": "PREFLIGHT_ONLY"})
        report.unlink()
        try:
            backup_info = _create_backup(database, backup)
        except Exception as error:
            raise RepairSafetyError(f"backup failed: {error}") from error
        _ensure_redirect_schema(database)
    else:
        backup_info = None
        report = Path(report_path).resolve() if report_path is not None else None

    has_redirect = _has_redirect_column(database)
    engine = create_engine(
        f"sqlite:///{database}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    db = sessionmaker(bind=engine, autoflush=False)()
    try:
        before = _audit(db, integrity=integrity, has_redirect=has_redirect)
        if not apply:
            payload = {
                "mode": "dry-run",
                "database": str(database),
                "before": before,
                "planned": _planned(before),
            }
            if report is not None:
                if report.exists():
                    raise RepairSafetyError(f"report path already exists: {report}")
                _write_report(report, payload)
            return payload

        # The read-only before-image audit uses SQLAlchemy autobegin.  End that
        # transaction before opening the one atomic repair transaction.
        db.rollback()
        with db.begin():
            changes = _apply_repair(db)
            after = _audit(db, integrity="pending-post-commit", has_redirect=True)
            _assert_acceptance(before, after)
        final_integrity = _integrity(database)
        if final_integrity != "ok":
            raise RepairSafetyError(
                f"post-repair integrity failed: {final_integrity}; restore backup"
            )
        after["integrity"] = final_integrity
        payload = {
            "mode": "apply",
            "database": str(database),
            "backup": backup_info,
            "before": before,
            "changes": changes,
            "after": after,
        }
        _write_report(report, payload)
        return payload
    finally:
        db.close()
        engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="football.db")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup")
    parser.add_argument("--report")
    parser.add_argument("--confirm-backend-stopped", action="store_true")
    args = parser.parse_args()
    result = run_repair(
        database_path=args.database,
        apply=args.apply,
        backup_path=args.backup,
        report_path=args.report,
        confirm_backend_stopped=args.confirm_backend_stopped,
    )
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
