from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.tools.migrate_match_competition_context import (
    MIGRATION_CHECKSUM,
    MIGRATION_VERSION,
    apply_migration,
    plan_migration,
)


def _base_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE matches (id INTEGER PRIMARY KEY)")
    connection.commit()
    connection.close()


def test_plan_for_missing_database_is_read_only(tmp_path):
    database = tmp_path / "football.db"

    plan = plan_migration(database)

    assert plan["pending"] is True
    assert not database.exists()


def test_apply_creates_backup_table_and_ledger_idempotently(tmp_path):
    database = tmp_path / "football.db"
    _base_database(database)

    first = apply_migration(database, backup_dir=tmp_path / "backups")
    second = apply_migration(database, backup_dir=tmp_path / "backups")

    assert first["applied"] is True
    assert Path(first["backup"]).exists()
    assert second["already_current"] is True
    assert second["backup"] is None
    connection = sqlite3.connect(database)
    try:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        ledger = connection.execute(
            "SELECT checksum FROM schema_migrations WHERE version=?", (MIGRATION_VERSION,)
        ).fetchone()
    finally:
        connection.close()
    assert "match_competition_contexts" in tables
    assert ledger == (MIGRATION_CHECKSUM,)
    assert len(list((tmp_path / "backups").glob("*.bak"))) == 1


def test_checksum_mismatch_fails_hard(tmp_path):
    database = tmp_path / "football.db"
    _base_database(database)
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, name TEXT NOT NULL, "
        "checksum TEXT NOT NULL, execution_ms INTEGER NOT NULL, details_json JSON, applied_at DATETIME)"
    )
    connection.execute(
        "INSERT INTO schema_migrations VALUES (?, 'tampered', 'bad', 0, NULL, datetime('now'))",
        (MIGRATION_VERSION,),
    )
    connection.commit()
    connection.close()

    with pytest.raises(RuntimeError, match="checksum mismatch"):
        plan_migration(database)
