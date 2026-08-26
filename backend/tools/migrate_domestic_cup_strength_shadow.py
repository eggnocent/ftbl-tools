"""Versioned migration for append-only domestic-cup strength shadow evidence."""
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
    DomesticCupStrengthShadowResult,
    DomesticCupStrengthShadowSnapshot,
    SchemaMigration,
)


MIGRATION_VERSION = "20260826_001"
MIGRATION_NAME = "domestic_cup_strength_shadow_evidence"
_MODELS = (DomesticCupStrengthShadowSnapshot, DomesticCupStrengthShadowResult)
_TRIGGERS = (
    (
        "trg_domestic_cup_strength_shadow_snapshots_no_update",
        "domestic_cup_strength_shadow_snapshots", "UPDATE",
    ),
    (
        "trg_domestic_cup_strength_shadow_snapshots_no_delete",
        "domestic_cup_strength_shadow_snapshots", "DELETE",
    ),
    (
        "trg_domestic_cup_strength_shadow_results_no_update",
        "domestic_cup_strength_shadow_results", "UPDATE",
    ),
    (
        "trg_domestic_cup_strength_shadow_results_no_delete",
        "domestic_cup_strength_shadow_results", "DELETE",
    ),
)
_MANIFEST = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "tables": {
        model.__tablename__: {
            "columns": [column.name for column in model.__table__.columns],
            "indexes": sorted(
                index.name for index in model.__table__.indexes if index.name),
            "constraints": sorted(
                constraint.name for constraint in model.__table__.constraints
                if constraint.name
            ),
        }
        for model in _MODELS
    },
    "triggers": [name for name, _, _ in _TRIGGERS],
}
MIGRATION_CHECKSUM = hashlib.sha256(
    json.dumps(_MANIFEST, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


def _tables(connection) -> set[str]:
    return set(inspect(connection).get_table_names())


def _triggers(connection) -> set[str]:
    return {
        str(row.name)
        for row in connection.execute(text(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        )).all()
    }


def _audit(connection) -> dict[str, Any]:
    tables = _tables(connection)
    missing_columns: dict[str, list[str]] = {}
    for table, spec in _MANIFEST["tables"].items():
        actual = (
            {column["name"] for column in inspect(connection).get_columns(table)}
            if table in tables else set()
        )
        missing_columns[table] = sorted(set(spec["columns"]) - actual)
    triggers = _triggers(connection)
    return {
        "matches_table_present": "matches" in tables,
        "tables_present": {
            table: table in tables for table in _MANIFEST["tables"]
        },
        "missing_columns": missing_columns,
        "missing_triggers": sorted(set(_MANIFEST["triggers"]) - triggers),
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
            "database": str(path), "database_exists": False,
            "pending": True, "would_change": True,
        }
    engine = create_engine(f"sqlite:///{path}")
    with engine.connect() as connection:
        audit = _audit(connection)
        ledger = _ledger_row(connection)
        if ledger and ledger[1] != MIGRATION_CHECKSUM:
            raise RuntimeError(
                f"migration checksum mismatch for {MIGRATION_VERSION}: "
                f"{ledger[1]} != {MIGRATION_CHECKSUM}"
            )
        for table, missing in audit["missing_columns"].items():
            if audit["tables_present"][table] and missing:
                raise RuntimeError(
                    f"incompatible {table} table; missing columns: {', '.join(missing)}"
                )
        pending = ledger is None
        return {
            "database": str(path), "database_exists": True,
            "pending": pending, "would_change": pending,
            "migration_version": MIGRATION_VERSION,
            "migration_checksum": MIGRATION_CHECKSUM,
            "audit": audit,
        }


def _backup_database(path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"{path.stem}.{MIGRATION_VERSION}.{int(time.time())}.bak"
    source = sqlite3.connect(path)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    return target


def _create_append_only_triggers(connection) -> None:
    for name, table, action in _TRIGGERS:
        connection.execute(text(f"""
            CREATE TRIGGER IF NOT EXISTS {name}
            BEFORE {action} ON {table}
            BEGIN
                SELECT RAISE(ABORT, '{table} is append-only');
            END
        """))


def apply_migration(
    database: str | Path,
    *,
    backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    path = Path(database).expanduser().resolve()
    plan = plan_migration(path)
    if not path.exists() or not plan.get("audit", {}).get("matches_table_present"):
        raise RuntimeError("matches table missing; initialize the application schema first")
    if not plan["pending"]:
        return {**plan, "already_current": True, "backup": None, "applied": False}
    destination = (
        Path(backup_dir).expanduser().resolve()
        if backup_dir else path.parent / ".backups"
    )
    backup = _backup_database(path, destination)
    engine = create_engine(f"sqlite:///{path}")
    started = time.monotonic()
    with engine.begin() as connection:
        SchemaMigration.__table__.create(bind=connection, checkfirst=True)
        for model in _MODELS:
            model.__table__.create(bind=connection, checkfirst=True)
        _create_append_only_triggers(connection)
        audit = _audit(connection)
        if any(audit["missing_columns"].values()) or audit["missing_triggers"]:
            raise RuntimeError(f"shadow schema incomplete after create: {audit}")
        connection.execute(SchemaMigration.__table__.insert().values(
            version=MIGRATION_VERSION,
            name=MIGRATION_NAME,
            checksum=MIGRATION_CHECKSUM,
            execution_ms=int((time.monotonic() - started) * 1000),
            details_json={"manifest": _MANIFEST, "audit": audit},
        ))
    return {
        **plan_migration(path),
        "already_current": False,
        "backup": str(backup),
        "applied": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="football.db")
    parser.add_argument("--backup-dir", default=None)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    result = (
        apply_migration(args.db, backup_dir=args.backup_dir)
        if args.apply else plan_migration(args.db)
    )
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
