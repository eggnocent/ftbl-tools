from pathlib import Path
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.tools.migrate_domestic_cup_policy import (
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


def test_policy_migration_is_idempotent_seeds_shadow_and_protects_all_ledgers(tmp_path):
    database = tmp_path / "football.db"
    backup_dir = tmp_path / "backups"
    _base_database(database)

    first = apply_migration(database, backup_dir=backup_dir)
    second = apply_migration(database, backup_dir=backup_dir)

    assert first["applied"] is True
    assert first["backup_validation"]["valid"] is True
    assert f".{MIGRATION_VERSION}." in Path(first["backup"]).name
    assert second["already_current"] is True
    connection = sqlite3.connect(database)
    try:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        triggers = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        )}
        states = connection.execute(
            "SELECT component,target_state,canary_percent "
            "FROM domestic_cup_rollout_events ORDER BY component"
        ).fetchall()
        ledger = connection.execute(
            "SELECT checksum FROM schema_migrations WHERE version=?",
            (MIGRATION_VERSION,),
        ).fetchone()
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "UPDATE domestic_cup_rollout_events SET target_state='FULL'"
            )
    finally:
        connection.close()

    assert {
        "domestic_cup_policy_decisions",
        "domestic_cup_policy_results",
        "domestic_cup_evidence_runs",
        "domestic_cup_rollout_events",
    }.issubset(tables)
    assert len([name for name in triggers if name.startswith("trg_domestic_cup_")]) >= 8
    assert states == [
        ("joint", "SHADOW", 0.0),
        ("match_state", "SHADOW", 0.0),
        ("strength", "SHADOW", 0.0),
    ]
    assert ledger == (MIGRATION_CHECKSUM,)


def test_policy_migration_plan_does_not_create_missing_database(tmp_path):
    database = tmp_path / "football.db"

    assert plan_migration(database)["pending"] is True
    assert not database.exists()
