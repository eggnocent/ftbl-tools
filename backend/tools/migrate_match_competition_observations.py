"""Versioned additive migration for competition-state observations."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from sqlalchemy import create_engine, inspect, text

from backend.models.database import MatchCompetitionObservation, SchemaMigration


MIGRATION_VERSION = "20260826_004"
MIGRATION_NAME = "match_competition_observations"
_MODEL = MatchCompetitionObservation
_TRIGGERS = tuple(
    (f"trg_{_MODEL.__tablename__}_no_{action.casefold()}", action)
    for action in ("UPDATE", "DELETE")
)
_MANIFEST = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "table": _MODEL.__tablename__,
    "columns": [column.name for column in _MODEL.__table__.columns],
    "indexes": sorted(index.name for index in _MODEL.__table__.indexes if index.name),
    "constraints": sorted(
        constraint.name for constraint in _MODEL.__table__.constraints
        if constraint.name
    ),
    "triggers": [name for name, _ in _TRIGGERS],
}
MIGRATION_CHECKSUM = hashlib.sha256(
    json.dumps(_MANIFEST, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


def _tables(connection) -> set[str]:
    return set(inspect(connection).get_table_names())


def _triggers(connection) -> set[str]:
    return {
        str(row.name) for row in connection.execute(text(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        )).all()
    }


def _audit(connection) -> dict[str, Any]:
    tables = _tables(connection)
    present = _MODEL.__tablename__ in tables
    actual_columns = (
        {column["name"] for column in inspect(connection).get_columns(_MODEL.__tablename__)}
        if present else set()
    )
    actual_indexes = (
        {index["name"] for index in inspect(connection).get_indexes(_MODEL.__tablename__)}
        if present else set()
    )
    return {
        "matches_table_present": "matches" in tables,
        "table_present": present,
        "missing_columns": sorted(set(_MANIFEST["columns"]) - actual_columns),
        "missing_indexes": sorted(set(_MANIFEST["indexes"]) - actual_indexes),
        "missing_triggers": sorted(set(_MANIFEST["triggers"]) - _triggers(connection)),
    }


def _ledger_row(connection) -> tuple[str, str] | None:
    if "schema_migrations" not in _tables(connection):
        return None
    row = connection.execute(text(
        "SELECT name, checksum FROM schema_migrations WHERE version = :version"
    ), {"version": MIGRATION_VERSION}).first()
    return (str(row.name), str(row.checksum)) if row else None


def plan_migration(database: str | Path) -> dict[str, Any]:
    path = Path(database).expanduser().resolve()
    if not path.exists():
        return {
            "database": str(path),
            "database_exists": False,
            "pending": True,
            "would_change": True,
        }
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as connection:
            audit = _audit(connection)
            ledger = _ledger_row(connection)
            if ledger and ledger[1] != MIGRATION_CHECKSUM:
                raise RuntimeError(
                    f"migration checksum mismatch for {MIGRATION_VERSION}: "
                    f"{ledger[1]} != {MIGRATION_CHECKSUM}"
                )
            if audit["table_present"] and audit["missing_columns"]:
                raise RuntimeError(
                    "incompatible match_competition_observations table; missing "
                    f"columns: {', '.join(audit['missing_columns'])}"
                )
            if ledger and (audit["missing_indexes"] or audit["missing_triggers"]):
                raise RuntimeError(
                    "applied competition-state migration has schema drift: "
                    f"{audit}"
                )
            pending = ledger is None
            return {
                "database": str(path),
                "database_exists": True,
                "pending": pending,
                "would_change": pending,
                "migration_version": MIGRATION_VERSION,
                "migration_checksum": MIGRATION_CHECKSUM,
                "audit": audit,
            }
    finally:
        engine.dispose()


def _validate_backup(source_path: Path, backup_path: Path) -> dict[str, Any]:
    source = sqlite3.connect(source_path)
    backup = sqlite3.connect(backup_path)
    try:
        source_pages = int(source.execute("PRAGMA page_count").fetchone()[0])
        backup_pages = int(backup.execute("PRAGMA page_count").fetchone()[0])
        integrity = str(backup.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        backup.close()
        source.close()
    valid = (
        backup_path.is_file()
        and backup_path.stat().st_size > 0
        and integrity.casefold() == "ok"
        and source_pages == backup_pages
    )
    result = {
        "valid": valid,
        "integrity_check": integrity,
        "source_pages": source_pages,
        "backup_pages": backup_pages,
        "bytes": backup_path.stat().st_size if backup_path.exists() else 0,
    }
    if not valid:
        raise RuntimeError(f"backup validation failed: {result}")
    return result


def _backup_database(path: Path, backup_dir: Path) -> tuple[Path, dict[str, Any]]:
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"{path.stem}.{MIGRATION_VERSION}.{int(time.time())}.bak"
    source = sqlite3.connect(path)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    return target, _validate_backup(path, target)


def _create_append_only_triggers(connection) -> None:
    table = _MODEL.__tablename__
    for name, action in _TRIGGERS:
        connection.execute(text(f"""
            CREATE TRIGGER IF NOT EXISTS {name}
            BEFORE {action} ON {table}
            BEGIN
                SELECT RAISE(ABORT, '{table} is append-only');
            END
        """))


def _prune_backups(database: Path, backup_dir: Path, retain_backups: int) -> list[str]:
    if retain_backups < 1:
        raise ValueError("retain_backups must be at least 1")
    candidates = sorted(
        backup_dir.glob(f"{database.stem}.*.bak"),
        key=lambda path: (path.stat().st_mtime_ns, path.name),
        reverse=True,
    )
    removed: list[str] = []
    for path in candidates[retain_backups:]:
        path.unlink()
        removed.append(str(path))
    return removed


def apply_migration(
    database: str | Path,
    *,
    backup_dir: str | Path | None = None,
    retain_backups: int = 2,
) -> dict[str, Any]:
    path = Path(database).expanduser().resolve()
    plan = plan_migration(path)
    if not path.exists() or not plan.get("audit", {}).get("matches_table_present"):
        raise RuntimeError("matches table missing; initialize the application schema first")
    if not plan["pending"]:
        return {
            **plan,
            "already_current": True,
            "backup": None,
            "backup_validation": None,
            "removed_backups": [],
            "applied": False,
        }
    destination = (
        Path(backup_dir).expanduser().resolve()
        if backup_dir else path.parent / ".backups"
    )
    backup, backup_validation = _backup_database(path, destination)
    engine = create_engine(f"sqlite:///{path}")
    started = time.monotonic()
    try:
        with engine.begin() as connection:
            SchemaMigration.__table__.create(bind=connection, checkfirst=True)
            _MODEL.__table__.create(bind=connection, checkfirst=True)
            for index in _MODEL.__table__.indexes:
                index.create(bind=connection, checkfirst=True)
            _create_append_only_triggers(connection)
            audit = _audit(connection)
            if (
                audit["missing_columns"] or audit["missing_indexes"]
                or audit["missing_triggers"]
            ):
                raise RuntimeError(f"competition-state schema incomplete: {audit}")
            connection.execute(SchemaMigration.__table__.insert().values(
                version=MIGRATION_VERSION,
                name=MIGRATION_NAME,
                checksum=MIGRATION_CHECKSUM,
                execution_ms=int((time.monotonic() - started) * 1000),
                details_json={
                    "manifest": _MANIFEST,
                    "audit": audit,
                    "backup_validation": backup_validation,
                },
            ))
    finally:
        engine.dispose()
    current = plan_migration(path)
    if current["pending"] or any((
        current["audit"]["missing_columns"],
        current["audit"]["missing_indexes"],
        current["audit"]["missing_triggers"],
    )):
        raise RuntimeError(f"post-migration validation failed: {current}")
    removed = _prune_backups(path, destination, retain_backups)
    return {
        **current,
        "already_current": False,
        "backup": str(backup),
        "backup_validation": backup_validation,
        "removed_backups": removed,
        "retained_backup_count": retain_backups,
        "applied": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="football.db")
    parser.add_argument("--backup-dir", default=None)
    parser.add_argument("--retain-backups", type=int, default=2)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    result = (
        apply_migration(
            args.db,
            backup_dir=args.backup_dir,
            retain_backups=args.retain_backups,
        )
        if args.apply else plan_migration(args.db)
    )
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
