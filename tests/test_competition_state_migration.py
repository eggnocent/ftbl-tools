from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.tools.migrate_match_competition_observations import (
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


def test_plan_is_read_only_for_missing_database(tmp_path):
    database = tmp_path / "football.db"
    assert plan_migration(database)["pending"] is True
    assert not database.exists()


def test_apply_is_idempotent_backed_up_and_append_only(tmp_path):
    database = tmp_path / "football.db"
    _base_database(database)

    first = apply_migration(database, backup_dir=tmp_path / "backups")
    second = apply_migration(database, backup_dir=tmp_path / "backups")

    assert first["applied"] is True
    assert first["backup_validation"]["valid"] is True
    assert second["already_current"] is True
    connection = sqlite3.connect(database)
    try:
        ledger = connection.execute(
            "SELECT checksum FROM schema_migrations WHERE version=?",
            (MIGRATION_VERSION,),
        ).fetchone()
        triggers = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        )}
    finally:
        connection.close()
    assert ledger == (MIGRATION_CHECKSUM,)
    assert {
        "trg_match_competition_observations_no_update",
        "trg_match_competition_observations_no_delete",
    }.issubset(triggers)


def test_checksum_mismatch_fails_hard(tmp_path):
    database = tmp_path / "football.db"
    _base_database(database)
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, name TEXT NOT NULL, "
        "checksum TEXT NOT NULL, execution_ms INTEGER NOT NULL, details_json JSON, "
        "applied_at DATETIME)"
    )
    connection.execute(
        "INSERT INTO schema_migrations VALUES (?, 'tampered', 'bad', 0, NULL, datetime('now'))",
        (MIGRATION_VERSION,),
    )
    connection.commit()
    connection.close()

    with pytest.raises(RuntimeError, match="checksum mismatch"):
        plan_migration(database)
