from __future__ import annotations

from pathlib import Path
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.tools.migrate_domestic_cup_strength_shadow import (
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


def test_plan_missing_database_is_read_only(tmp_path):
    database = tmp_path / "football.db"

    plan = plan_migration(database)

    assert plan["pending"] is True
    assert not database.exists()


def test_apply_creates_backup_ledger_tables_and_append_only_triggers(tmp_path):
    database = tmp_path / "football.db"
    _base_database(database)

    first = apply_migration(database, backup_dir=tmp_path / "backups")
    second = apply_migration(database, backup_dir=tmp_path / "backups")

    assert first["applied"] is True
    assert Path(first["backup"]).exists()
    assert second["already_current"] is True
    connection = sqlite3.connect(database)
    try:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        triggers = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        )}
        ledger = connection.execute(
            "SELECT checksum FROM schema_migrations WHERE version=?",
            (MIGRATION_VERSION,),
        ).fetchone()
        connection.execute(
            "INSERT INTO domestic_cup_strength_shadow_snapshots "
            "(observation_id,prediction_id,match_id,competition_key,captured_at,"
            "is_pre_kickoff,policy_version,eligible,status,reason_codes_json,"
            "feature_snapshot_json,used_for_final_prediction,production_allowed,created_at) "
            "VALUES ('o','p',1,'FA Cup',datetime('now'),1,'v1',0,'INELIGIBLE','[]','{}',0,0,datetime('now'))"
        )
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "UPDATE domestic_cup_strength_shadow_snapshots SET status='CAPTURED' WHERE observation_id='o'"
            )
    finally:
        connection.close()
    assert "domestic_cup_strength_shadow_snapshots" in tables
    assert "domestic_cup_strength_shadow_results" in tables
    assert len([name for name in triggers if name.startswith(
        "trg_domestic_cup_strength_shadow")]) == 4
    assert ledger == (MIGRATION_CHECKSUM,)
    assert len(list((tmp_path / "backups").glob("*.bak"))) == 1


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
