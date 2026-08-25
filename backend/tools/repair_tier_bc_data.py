"""Forensic repair for reviewed SofaScore Tier B/C contamination.

Dry-run is the default.  The repair is intentionally limited to Thai League 1
and Indonesia Liga 1, the two split-season competitions previously treated as
calendar-year leagues.  Apply mode requires a stopped backend acknowledgement,
a fresh SQLite backup, and a fresh JSON report path.

The tool may:

* relabel a calendar-season TeamStats row only when an immutable provider
  snapshot for the same league/team proves the exact split season;
* align TeamStats canonical IDs to an already verified SofaScore provider ID;
* merge duplicate logical rows produced by those repairs, retaining the most
  complete row and filling only null SofaScore-owned fields.

It never rewrites provider snapshots or guesses an identity by fuzzy name.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from backend.core.league_seasons import canonical_season_from_name
from backend.core.sofascore_team_stats_contract import SOFASCORE_MATERIALIZED_FIELDS
from backend.models.database import TeamProviderId, TeamStatSnapshot, TeamStats, TeamXgEstimate
from backend.services.canonical_identity_resolver import resolve_canonical_id
from backend.services.team_identity_service import VERIFIED_STATUSES, normalize_team_name
from backend.services.tier_bc_coverage_service import _league_coverage
from backend.tools.repair_tier_a_identity import (
    RepairSafetyError,
    _create_backup,
    _integrity,
    _write_report,
    backend_is_running,
)


TARGET_LEAGUES: tuple[str, ...] = ("Thai League 1", "Liga 1")
ACTIVE_JOB_STATUSES = ("QUEUED", "RUNNING")


def _active_sofascore_jobs(path: Path) -> list[int]:
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30) as conn:
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scrape_jobs'"
        ).fetchone()
        if table is None:
            return []
        return [
            int(row[0])
            for row in conn.execute(
                "SELECT id FROM scrape_jobs "
                "WHERE job_type='TEAM_STATS' "
                "AND scope_key LIKE 'sofascore-tier-%' "
                "AND status IN ('QUEUED','RUNNING') ORDER BY id"
            )
        ]


def _snapshot_season_evidence(db: Session) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Exact provider-season evidence grouped by competition/provider team."""
    rows = (
        db.query(TeamStatSnapshot)
        .filter(
            TeamStatSnapshot.provider == "sofascore",
            TeamStatSnapshot.competition_name.in_(TARGET_LEAGUES),
            TeamStatSnapshot.scope == "overall",
            ~TeamStatSnapshot.ingestion_run_id.like("sofascore-match-xg:%"),
        )
        .order_by(TeamStatSnapshot.scraped_at.desc(), TeamStatSnapshot.id.desc())
        .all()
    )
    result: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    seen: set[tuple[str, str, str, str]] = set()
    for snapshot in rows:
        provider_id = str(snapshot.provider_team_id or "").strip()
        if not provider_id:
            continue
        key = (str(snapshot.competition_name), provider_id)
        raw_name = str((snapshot.raw_json or {}).get("season_name") or "").strip()
        inferred = canonical_season_from_name(str(snapshot.competition_name), raw_name)
        if inferred is None and "-" in str(snapshot.season_key):
            inferred = str(snapshot.season_key)
        evidence_key = (
            key[0],
            key[1],
            str(inferred or ""),
            str(snapshot.content_hash),
        )
        if inferred is None or evidence_key in seen:
            continue
        seen.add(evidence_key)
        result[key].append({
            "season": inferred,
            "provider_season_name": raw_name or None,
            "snapshot_id": int(snapshot.id),
            "scraped_at": snapshot.scraped_at.isoformat(),
            "raw": dict(snapshot.raw_json or {}),
        })
    return dict(result)


def _same_value(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return False
    try:
        return abs(float(left) - float(right)) <= 1e-6
    except (TypeError, ValueError):
        return str(left) == str(right)


def _matching_season_evidence(
    row: TeamStats,
    candidates: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Require strong row/payload agreement before changing a season label."""
    scored: list[tuple[float, int, dict[str, Any]]] = []
    fields = (
        "matches_played",
        *(field for field in SOFASCORE_MATERIALIZED_FIELDS if field not in {
            "matches_played",
            "sofascore_team_id",
        }),
    )
    for evidence in candidates:
        raw = evidence["raw"]
        compared = 0
        matched = 0
        for field in fields:
            row_value = getattr(row, field, None)
            provider_value = raw.get(field)
            if row_value is None or provider_value is None:
                continue
            compared += 1
            matched += int(_same_value(row_value, provider_value))
        if compared < 4 or not _same_value(row.matches_played, raw.get("matches_played")):
            continue
        ratio = matched / compared
        if ratio >= 0.90:
            scored.append((ratio, compared, evidence))
    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], item[1], item[2]["scraped_at"]), reverse=True)
    best_ratio, best_count, best = scored[0]
    equally_strong_seasons = {
        item[2]["season"]
        for item in scored
        if item[0] == best_ratio and item[1] == best_count
    }
    if len(equally_strong_seasons) != 1:
        return None
    return {
        key: value
        for key, value in best.items()
        if key != "raw"
    } | {
        "compared_fields": best_count,
        "match_ratio": round(best_ratio, 4),
    }


def _verified_identity_roots(db: Session) -> dict[str, int]:
    rows = (
        db.query(TeamProviderId)
        .filter(
            TeamProviderId.provider == "sofascore",
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        )
        .all()
    )
    return {
        str(row.provider_team_id): int(resolve_canonical_id(db, row.canonical_team_id))
        for row in rows
    }


def _completeness(row: TeamStats) -> int:
    return sum(
        1
        for field in SOFASCORE_MATERIALIZED_FIELDS
        if getattr(row, field, None) is not None
    )


def _row_state(
    db: Session,
    row: TeamStats,
    *,
    evidence: dict[tuple[str, str], list[dict[str, Any]]],
    roots: dict[str, int],
) -> dict[str, Any]:
    provider_id = str(row.sofascore_team_id or "").strip()
    planned_season = str(row.season or "")
    season_evidence = (
        _matching_season_evidence(row, evidence.get((row.league, provider_id), []))
        if provider_id
        else None
    )
    if planned_season.isdigit() and len(planned_season) == 4 and season_evidence:
        planned_season = str(season_evidence.get("season") or planned_season)

    planned_canonical = row.canonical_team_id
    if provider_id in roots:
        planned_canonical = roots[provider_id]
    elif planned_canonical is not None:
        planned_canonical = int(resolve_canonical_id(db, planned_canonical))

    logical_key: tuple[str, Any]
    if planned_canonical is not None:
        logical_key = ("canonical", int(planned_canonical))
    elif provider_id:
        logical_key = ("provider", provider_id)
    else:
        logical_key = ("name", normalize_team_name(row.team_name))

    return {
        "id": int(row.id),
        "league": row.league,
        "team_name": row.team_name,
        "provider_id": provider_id or None,
        "season_before": row.season,
        "season_after": planned_season,
        "canonical_before": row.canonical_team_id,
        "canonical_after": planned_canonical,
        "logical_key": logical_key,
        "completeness": _completeness(row),
        "updated_at": row.updated_at or datetime.min,
        "season_evidence": season_evidence,
    }


def _plan(db: Session) -> dict[str, Any]:
    evidence = _snapshot_season_evidence(db)
    roots = _verified_identity_roots(db)
    rows = (
        db.query(TeamStats)
        .filter(TeamStats.league.in_(TARGET_LEAGUES))
        .order_by(TeamStats.league, TeamStats.season, TeamStats.id)
        .all()
    )
    states = [_row_state(db, row, evidence=evidence, roots=roots) for row in rows]
    season_changes = [
        {
            "team_stats_id": state["id"],
            "league": state["league"],
            "team_name": state["team_name"],
            "from": state["season_before"],
            "to": state["season_after"],
            "evidence": state["season_evidence"],
        }
        for state in states
        if state["season_after"] != state["season_before"]
    ]
    identity_changes = [
        {
            "team_stats_id": state["id"],
            "league": state["league"],
            "team_name": state["team_name"],
            "provider_id": state["provider_id"],
            "from": state["canonical_before"],
            "to": state["canonical_after"],
        }
        for state in states
        if state["canonical_after"] != state["canonical_before"]
        and state["provider_id"] in roots
    ]

    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for state in states:
        if (
            str(state["season_before"] or "").isdigit()
            and len(str(state["season_before"])) == 4
            and state["season_after"] == state["season_before"]
        ):
            warnings.append({
                "code": "SEASON_EVIDENCE_MISSING",
                "team_stats_id": state["id"],
                "league": state["league"],
                "team_name": state["team_name"],
                "provider_id": state["provider_id"],
                "season": state["season_before"],
            })
        if (
            state["season_after"] != state["season_before"]
            and state["provider_id"]
            and state["provider_id"] not in roots
        ):
            blockers.append({
                "code": "VERIFIED_IDENTITY_MISSING",
                "team_stats_id": state["id"],
                "league": state["league"],
                "team_name": state["team_name"],
                "provider_id": state["provider_id"],
            })

    groups: dict[tuple[str, str, tuple[str, Any]], list[dict[str, Any]]] = defaultdict(list)
    for state in states:
        groups[(state["league"], state["season_after"], state["logical_key"])].append(state)

    duplicate_merges: list[dict[str, Any]] = []
    for (_league, _season, _key), members in groups.items():
        if len(members) < 2:
            continue
        ordered = sorted(
            members,
            key=lambda state: (
                state["completeness"],
                state["updated_at"],
                state["id"],
            ),
            reverse=True,
        )
        survivor, losers = ordered[0], ordered[1:]
        dependent_ids = [
            int(item[0])
            for item in db.query(TeamXgEstimate.id)
            .filter(TeamXgEstimate.team_stats_id.in_([item["id"] for item in losers]))
            .all()
        ]
        duplicate_merges.append({
            "league": survivor["league"],
            "season": survivor["season_after"],
            "logical_key": list(survivor["logical_key"]),
            "survivor_id": survivor["id"],
            "loser_ids": [item["id"] for item in losers],
            "dependent_xg_estimate_ids": dependent_ids,
        })

    coverage_before = {
        league: _league_coverage(db, league, "B") for league in TARGET_LEAGUES
    }
    planned_identity_names = {
        (item["league"], item["team_name"])
        for item in identity_changes
    }
    for league, league_coverage in coverage_before.items():
        for issue in league_coverage.get("issues", []):
            if issue.get("code") != "IDENTITY_CONFLICT":
                continue
            unresolved_names = [
                name
                for name in issue.get("team_names", [])
                if (league, name) not in planned_identity_names
            ]
            if unresolved_names:
                blockers.append({
                    "code": "REVIEWED_IDENTITY_DECISION_REQUIRED",
                    "league": league,
                    "team_names": unresolved_names,
                })
    return {
        "scope": list(TARGET_LEAGUES),
        "row_count": len(rows),
        "season_changes": season_changes,
        "identity_changes": identity_changes,
        "duplicate_merges": duplicate_merges,
        "blockers": blockers,
        "warnings": warnings,
        "coverage": coverage_before,
    }


def _apply_plan(db: Session, plan: dict[str, Any]) -> dict[str, Any]:
    if plan["blockers"]:
        raise RepairSafetyError(
            f"repair has {len(plan['blockers'])} unresolved blocker(s); inspect dry-run report"
        )
    changed_rows: set[int] = set()
    for action in plan["season_changes"]:
        row = db.get(TeamStats, int(action["team_stats_id"]))
        if row is None:
            raise RepairSafetyError(f"TeamStats row disappeared: {action['team_stats_id']}")
        row.season = action["to"]
        changed_rows.add(int(row.id))
    for action in plan["identity_changes"]:
        row = db.get(TeamStats, int(action["team_stats_id"]))
        if row is None:
            raise RepairSafetyError(f"TeamStats row disappeared: {action['team_stats_id']}")
        row.canonical_team_id = int(action["to"])
        changed_rows.add(int(row.id))

    merge_results: list[dict[str, Any]] = []
    for action in plan["duplicate_merges"]:
        survivor = db.get(TeamStats, int(action["survivor_id"]))
        losers = [db.get(TeamStats, int(row_id)) for row_id in action["loser_ids"]]
        if survivor is None or any(row is None for row in losers):
            raise RepairSafetyError(f"duplicate merge rows disappeared: {action}")
        conflicts: list[str] = []
        filled: list[str] = []
        estimate_migrations: list[dict[str, Any]] = []
        survivor_estimates = {
            estimate.model_version: estimate
            for estimate in db.query(TeamXgEstimate)
            .filter(TeamXgEstimate.team_stats_id == survivor.id)
            .all()
        }
        for loser in losers:
            for field in SOFASCORE_MATERIALIZED_FIELDS:
                survivor_value = getattr(survivor, field, None)
                loser_value = getattr(loser, field, None)
                if survivor_value is None and loser_value is not None:
                    setattr(survivor, field, loser_value)
                    filled.append(field)
                elif (
                    survivor_value is not None
                    and loser_value is not None
                    and survivor_value != loser_value
                ):
                    conflicts.append(field)
            for estimate in (
                db.query(TeamXgEstimate)
                .filter(TeamXgEstimate.team_stats_id == loser.id)
                .all()
            ):
                existing = survivor_estimates.get(estimate.model_version)
                if existing is None:
                    estimate.team_stats_id = survivor.id
                    estimate.league = survivor.league
                    estimate.season = survivor.season
                    estimate.team_name = survivor.team_name
                    estimate.sofascore_team_id = survivor.sofascore_team_id
                    survivor_estimates[estimate.model_version] = estimate
                    estimate_migrations.append({
                        "estimate_id": int(estimate.id),
                        "action": "repointed",
                        "from_team_stats_id": int(loser.id),
                    })
                else:
                    estimate_migrations.append({
                        "estimate_id": int(estimate.id),
                        "action": "removed_duplicate_model",
                        "retained_estimate_id": int(existing.id),
                        "from_team_stats_id": int(loser.id),
                    })
                    db.delete(estimate)
            db.delete(loser)
        for estimate in survivor_estimates.values():
            estimate.league = survivor.league
            estimate.season = survivor.season
            estimate.team_name = survivor.team_name
            estimate.sofascore_team_id = survivor.sofascore_team_id
        changed_rows.add(int(survivor.id))
        merge_results.append({
            **action,
            "filled_fields": sorted(set(filled)),
            "retained_conflicts": sorted(set(conflicts)),
            "xg_estimate_migrations": estimate_migrations,
        })
    db.flush()
    return {
        "changed_team_stats_ids": sorted(changed_rows),
        "merges": merge_results,
    }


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
    active_jobs = _active_sofascore_jobs(database)

    report = Path(report_path).resolve() if report_path is not None else None
    backup_info = None
    if apply:
        if not confirm_backend_stopped:
            raise RepairSafetyError("apply requires explicit backend stopped confirmation")
        if backend_probe():
            raise RepairSafetyError("backend appears to still be running")
        if active_jobs:
            raise RepairSafetyError(f"active SofaScore scrape jobs block repair: {active_jobs}")
        if backup_path is None or report is None:
            raise RepairSafetyError("apply requires backup and report paths")
        backup = Path(backup_path).resolve()
        if backup in (database, report) or report == database:
            raise RepairSafetyError("database, backup, and report paths must differ")
        if report.exists():
            raise RepairSafetyError(f"report path already exists: {report}")
        _write_report(report, {"status": "PREFLIGHT_ONLY"})
        report.unlink()
        backup_info = _create_backup(database, backup)

    engine = create_engine(
        f"sqlite:///{database}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    db = sessionmaker(bind=engine, autoflush=False)()
    try:
        before = _plan(db)
        if not apply:
            payload = {
                "mode": "dry-run",
                "database": str(database),
                "integrity": integrity,
                "active_jobs": active_jobs,
                "planned": before,
            }
            if report is not None:
                if report.exists():
                    raise RepairSafetyError(f"report path already exists: {report}")
                _write_report(report, payload)
            return payload

        db.rollback()
        with db.begin():
            # Re-plan inside the write transaction to reject state drift between
            # the audit and mutation.
            transaction_plan = _plan(db)
            changes = _apply_plan(db, transaction_plan)
            after = _plan(db)
            if after["season_changes"] or after["identity_changes"] or after["duplicate_merges"]:
                raise RepairSafetyError("post-repair acceptance failed: repair actions remain")
            if after["blockers"]:
                raise RepairSafetyError("post-repair acceptance failed: blockers remain")
        final_integrity = _integrity(database)
        if final_integrity != "ok":
            raise RepairSafetyError("post-repair integrity failed; restore the backup")
        payload = {
            "mode": "apply",
            "database": str(database),
            "backup": backup_info,
            "before": before,
            "changes": changes,
            "after": after,
            "integrity": final_integrity,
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
