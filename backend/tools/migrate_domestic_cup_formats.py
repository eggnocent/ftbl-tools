"""Additive migration for versioned domestic-cup format and tie identity.

The migration upgrades the two existing domestic-cup tables in place.  It is
safe for SQLite: only nullable columns or columns with deterministic defaults
are added, then indexes are created after the columns exist.  Planning is
read-only; ``--apply`` takes and validates an online backup first.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from sqlalchemy import create_engine, inspect, text

from backend.models.database import (
    DomesticCupMatchStateObservation,
    DomesticCupPolicyDecisionRow,
    MatchCompetitionContext,
    SchemaMigration,
)
from backend.tools.migrate_domestic_cup_match_state import (
    _prune_backups,
    _validate_backup,
)


MIGRATION_VERSION = "20260827_001"
MIGRATION_NAME = "domestic_cup_format_registry_v1"
_MODELS = (
    MatchCompetitionContext,
    DomesticCupMatchStateObservation,
    DomesticCupPolicyDecisionRow,
)
_ADDITIVE_COLUMNS = {
    MatchCompetitionContext.__tablename__: {
        "stage_code": "TEXT",
        "round_code": "TEXT",
        "tie_id": "TEXT",
        "format_family": "TEXT",
        "format_resolution_status": "TEXT NOT NULL DEFAULT 'UNRESOLVED'",
        "parent_resolution_status": "TEXT NOT NULL DEFAULT 'UNRESOLVED'",
        "format_rule_version": "TEXT",
        "format_rule_checksum": "TEXT",
    },
    DomesticCupMatchStateObservation.__tablename__: {
        "stage_code": "TEXT",
        "round_code": "TEXT",
        "tie_id": "TEXT",
        "format_family": "TEXT",
        "format_resolution_status": "TEXT NOT NULL DEFAULT 'UNRESOLVED'",
        "format_rule_version": "TEXT",
        "format_rule_checksum": "TEXT",
    },
    DomesticCupPolicyDecisionRow.__tablename__: {
        "profile_selection_json": "JSON NOT NULL DEFAULT '{}'",
    },
}
_MANIFEST = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "tables": {
        model.__tablename__: {
            "columns": [column.name for column in model.__table__.columns],
            "indexes": sorted(index.name for index in model.__table__.indexes if index.name),
        }
        for model in _MODELS
    },
    "additive_columns": _ADDITIVE_COLUMNS,
}
MIGRATION_CHECKSUM = hashlib.sha256(
    json.dumps(_MANIFEST, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


def _tables(connection) -> set[str]:
    return set(inspect(connection).get_table_names())


def _ledger(connection) -> str | None:
    if "schema_migrations" not in _tables(connection):
        return None
    row = connection.execute(text(
        "SELECT checksum FROM schema_migrations WHERE version=:version"
    ), {"version": MIGRATION_VERSION}).first()
    return str(row.checksum) if row else None


def _audit(connection) -> dict[str, Any]:
    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    missing_columns: dict[str, list[str]] = {}
    missing_indexes: dict[str, list[str]] = {}
    for model in _MODELS:
        table = model.__tablename__
        if table not in tables:
            missing_columns[table] = list(_MANIFEST["tables"][table]["columns"])
            missing_indexes[table] = list(_MANIFEST["tables"][table]["indexes"])
            continue
        actual_columns = {str(item["name"]) for item in inspector.get_columns(table)}
        actual_indexes = {
            str(item["name"]) for item in inspector.get_indexes(table) if item.get("name")
        }
        missing_columns[table] = sorted(
            set(_MANIFEST["tables"][table]["columns"]) - actual_columns
        )
        missing_indexes[table] = sorted(
            set(_MANIFEST["tables"][table]["indexes"]) - actual_indexes
        )
    return {
        "matches_table_present": "matches" in tables,
        "tables_present": {
            model.__tablename__: model.__tablename__ in tables for model in _MODELS
        },
        "missing_columns": missing_columns,
        "missing_indexes": missing_indexes,
    }


def _complete(audit: dict[str, Any]) -> bool:
    return bool(
        audit.get("matches_table_present")
        and all(dict(audit.get("tables_present") or {}).values())
        and not any(dict(audit.get("missing_columns") or {}).values())
        and not any(dict(audit.get("missing_indexes") or {}).values())
    )


def plan_migration(database: str | Path) -> dict[str, Any]:
    path = Path(database).expanduser().resolve()
    if not path.exists():
        return {
            "database": str(path), "database_exists": False,
            "pending": True, "would_change": True,
        }
    engine = create_engine(f"sqlite:///{path}")
    with engine.connect() as connection:
        checksum = _ledger(connection)
        if checksum and checksum != MIGRATION_CHECKSUM:
            raise RuntimeError(f"migration checksum mismatch for {MIGRATION_VERSION}")
        audit = _audit(connection)
        if checksum and not _complete(audit):
            raise RuntimeError(f"migration ledger has incomplete schema: {audit}")
        return {
            "database": str(path), "database_exists": True,
            "pending": checksum is None, "would_change": checksum is None,
            "migration_version": MIGRATION_VERSION,
            "migration_checksum": MIGRATION_CHECKSUM,
            "audit": audit,
        }


def _backup_database(path: Path, backup_dir: Path) -> tuple[Path, dict[str, Any]]:
    """Create a migration-owned backup with this migration's version label."""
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
            **plan, "already_current": True, "applied": False,
            "backup": None, "backup_validation": None, "removed_backups": [],
        }

    audit_before = dict(plan.get("audit") or {})
    for table, missing in dict(audit_before.get("missing_columns") or {}).items():
        if not audit_before.get("tables_present", {}).get(table):
            continue
        unsafe = set(missing) - set(_ADDITIVE_COLUMNS[table])
        if unsafe:
            raise RuntimeError(
                f"{table} has non-additive missing columns: {sorted(unsafe)}"
            )

    destination = (
        Path(backup_dir).expanduser().resolve()
        if backup_dir else path.parent / ".backups"
    )
    backup, validation = _backup_database(path, destination)
    engine = create_engine(f"sqlite:///{path}")
    started = time.monotonic()
    with engine.begin() as connection:
        SchemaMigration.__table__.create(bind=connection, checkfirst=True)
        for model in _MODELS:
            table = model.__tablename__
            model.__table__.create(bind=connection, checkfirst=True)
            existing = {
                str(item["name"]) for item in inspect(connection).get_columns(table)
            }
            for column, definition in _ADDITIVE_COLUMNS[table].items():
                if column not in existing:
                    connection.execute(text(
                        f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                    ))
            for index in model.__table__.indexes:
                index.create(bind=connection, checkfirst=True)
        audit = _audit(connection)
        if not _complete(audit):
            raise RuntimeError(f"domestic-cup format schema incomplete: {audit}")
        connection.execute(SchemaMigration.__table__.insert().values(
            version=MIGRATION_VERSION,
            name=MIGRATION_NAME,
            checksum=MIGRATION_CHECKSUM,
            execution_ms=int((time.monotonic() - started) * 1000),
            details_json={
                "manifest": _MANIFEST,
                "audit": audit,
                "backup_validation": validation,
            },
        ))
    current = plan_migration(path)
    removed = _prune_backups(path, destination, retain_backups=retain_backups)
    return {
        **current, "already_current": False, "applied": True,
        "backup": str(backup), "backup_validation": validation,
        "removed_backups": removed,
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
