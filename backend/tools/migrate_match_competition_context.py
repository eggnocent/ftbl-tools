"""Versioned migration for canonical domestic-cup match context.

Planning is read-only.  ``--apply`` creates an online SQLite backup before the
schema transaction and records the immutable checksum in ``schema_migrations``.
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

from backend.models.database import MatchCompetitionContext, SchemaMigration


MIGRATION_VERSION = "20260825_001"
MIGRATION_NAME = "canonical_domestic_cup_match_context"
_MANIFEST = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "table": MatchCompetitionContext.__tablename__,
    "columns": [column.name for column in MatchCompetitionContext.__table__.columns],
    "indexes": sorted(index.name for index in MatchCompetitionContext.__table__.indexes if index.name),
    "constraints": sorted(
        constraint.name for constraint in MatchCompetitionContext.__table__.constraints
        if constraint.name
    ),
}
MIGRATION_CHECKSUM = hashlib.sha256(
    json.dumps(_MANIFEST, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


def _tables(connection) -> set[str]:
    return set(inspect(connection).get_table_names())


def _audit(connection) -> dict[str, Any]:
    tables = _tables(connection)
    expected = set(_MANIFEST["columns"])
    actual = (
        {column["name"] for column in inspect(connection).get_columns("match_competition_contexts")}
        if "match_competition_contexts" in tables else set()
    )
    return {
        "matches_table_present": "matches" in tables,
        "context_table_present": "match_competition_contexts" in tables,
        "missing_context_columns": sorted(expected - actual),
        "extra_context_columns": sorted(actual - expected),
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
            "audit": {"matches_table_present": False, "context_table_present": False},
        }
    engine = create_engine(f"sqlite:///{path}")
    with engine.connect() as connection:
        audit = _audit(connection)
        ledger = _ledger_row(connection)
        if ledger and ledger[1] != MIGRATION_CHECKSUM:
            raise RuntimeError(
                f"migration checksum mismatch for {MIGRATION_VERSION}: {ledger[1]} != {MIGRATION_CHECKSUM}"
            )
        if audit["context_table_present"] and audit["missing_context_columns"]:
            raise RuntimeError(
                "incompatible match_competition_contexts table; missing columns: "
                + ", ".join(audit["missing_context_columns"])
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


def apply_migration(
    database: str | Path,
    *,
    backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    path = Path(database).expanduser().resolve()
    plan = plan_migration(path)
    if not path.exists() or not plan["audit"].get("matches_table_present"):
        raise RuntimeError("matches table missing; initialize the application schema first")
    if not plan["pending"]:
        return {**plan, "already_current": True, "backup": None, "applied": False}
    destination = Path(backup_dir).expanduser().resolve() if backup_dir else path.parent / "backups"
    backup = _backup_database(path, destination)
    engine = create_engine(f"sqlite:///{path}")
    started = time.monotonic()
    try:
        with engine.begin() as connection:
            SchemaMigration.__table__.create(bind=connection, checkfirst=True)
            MatchCompetitionContext.__table__.create(bind=connection, checkfirst=True)
            audit = _audit(connection)
            if audit["missing_context_columns"]:
                raise RuntimeError(f"context schema incomplete after create: {audit}")
            connection.execute(SchemaMigration.__table__.insert().values(
                version=MIGRATION_VERSION,
                name=MIGRATION_NAME,
                checksum=MIGRATION_CHECKSUM,
                execution_ms=int((time.monotonic() - started) * 1000),
                details_json={"manifest": _MANIFEST, "audit": audit},
            ))
    except Exception:
        # The live file remains transactional; the backup is intentionally kept
        # for operator recovery and diagnosis.
        raise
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
