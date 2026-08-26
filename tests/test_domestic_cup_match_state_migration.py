from __future__ import annotations

from pathlib import Path
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.tools.migrate_domestic_cup_match_state import (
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


def test_apply_validates_backup_schema_and_append_only_triggers(tmp_path):
    database = tmp_path / "football.db"
    backup_dir = tmp_path / "backups"
    _base_database(database)

    first = apply_migration(database, backup_dir=backup_dir)
    second = apply_migration(database, backup_dir=backup_dir)

    assert first["applied"] is True
    assert first["backup_validation"]["valid"] is True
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
            "INSERT INTO domestic_cup_match_state_observations "
            "(observation_id,match_id,provider,source,evidence_mode,competition_key,"
            "observed_at,ingested_at,tie_format,venue_mode,result_period_status,raw_payload_hash,"
            "reason_codes_json,provenance_json,created_at) VALUES "
            "('o',1,'espn','espn','FORWARD_PIT','FA Cup',datetime('now'),datetime('now'),"
            "'UNKNOWN','UNKNOWN','UNKNOWN','h','[]','{}',datetime('now'))"
        )
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "UPDATE domestic_cup_match_state_observations "
                "SET source='changed' WHERE observation_id='o'"
            )
    finally:
        connection.close()
    assert {
        "domestic_cup_match_state_observations",
        "domestic_cup_match_state_shadow_snapshots",
        "domestic_cup_match_state_shadow_results",
    }.issubset(tables)
    assert len([name for name in triggers if name.startswith(
        "trg_domestic_cup_match_state")]) == 6
    assert ledger == (MIGRATION_CHECKSUM,)


def test_successful_apply_keeps_only_two_newest_validated_backups(tmp_path):
    database = tmp_path / "football.db"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    _base_database(database)
    oldest = backup_dir / "football.20260825_001.1.bak"
    middle = backup_dir / "football.20260826_001.2.bak"
    oldest.write_bytes(b"old")
    middle.write_bytes(b"middle")
    os.utime(oldest, (1, 1))
    os.utime(middle, (2, 2))

    result = apply_migration(
        database, backup_dir=backup_dir, retain_backups=2,
    )

    backups = sorted(backup_dir.glob("football.*.bak"))
    assert len(backups) == 2
    assert not oldest.exists()
    assert middle.exists()
    assert str(oldest) in result["removed_backups"]
