from pathlib import Path
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.tools.migrate_domestic_cup_formats import (
    MIGRATION_CHECKSUM,
    MIGRATION_VERSION,
    apply_migration,
    plan_migration,
)


def _legacy_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE matches (id INTEGER PRIMARY KEY)")
        connection.execute("""
            CREATE TABLE match_competition_contexts (
                id INTEGER PRIMARY KEY,
                match_id INTEGER NOT NULL UNIQUE,
                competition_key TEXT NOT NULL,
                season_key TEXT,
                country_code TEXT,
                home_parent_competition_key TEXT,
                home_pyramid_level INTEGER,
                away_parent_competition_key TEXT,
                away_pyramid_level INTEGER,
                division_gap INTEGER,
                higher_division_side TEXT NOT NULL DEFAULT 'UNKNOWN',
                round_name TEXT,
                round_number INTEGER,
                tie_format TEXT NOT NULL DEFAULT 'UNKNOWN',
                leg_number INTEGER,
                venue_mode TEXT NOT NULL DEFAULT 'UNKNOWN',
                resolution_status TEXT NOT NULL DEFAULT 'UNRESOLVED',
                reason_codes_json JSON NOT NULL DEFAULT '[]',
                provenance_json JSON NOT NULL DEFAULT '{}',
                resolver_version TEXT NOT NULL,
                observed_at DATETIME NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE domestic_cup_match_state_observations (
                id INTEGER PRIMARY KEY,
                observation_id TEXT NOT NULL UNIQUE,
                match_id INTEGER NOT NULL,
                provider TEXT NOT NULL,
                source TEXT NOT NULL,
                evidence_mode TEXT NOT NULL,
                competition_key TEXT NOT NULL,
                season_key TEXT,
                observed_at DATETIME NOT NULL,
                ingested_at DATETIME NOT NULL,
                round_name TEXT,
                round_number INTEGER,
                tie_format TEXT NOT NULL DEFAULT 'UNKNOWN',
                leg_number INTEGER,
                venue_mode TEXT NOT NULL DEFAULT 'UNKNOWN',
                neutral_site BOOLEAN,
                regulation_home_score INTEGER,
                regulation_away_score INTEGER,
                result_period_status TEXT NOT NULL DEFAULT 'UNKNOWN',
                raw_payload_hash TEXT NOT NULL,
                reason_codes_json JSON NOT NULL DEFAULT '[]',
                provenance_json JSON NOT NULL DEFAULT '{}',
                created_at DATETIME NOT NULL
            )
        """)
        connection.commit()
    finally:
        connection.close()


def test_migration_upgrades_legacy_tables_and_is_idempotent(tmp_path):
    database = tmp_path / "football.db"
    _legacy_database(database)

    planned = plan_migration(database)
    first = apply_migration(database, backup_dir=tmp_path / "backups")
    second = apply_migration(database, backup_dir=tmp_path / "backups")

    assert planned["pending"] is True
    assert first["applied"] is True
    assert second["already_current"] is True
    connection = sqlite3.connect(database)
    try:
        context_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(match_competition_contexts)")
        }
        observation_columns = {
            row[1] for row in connection.execute(
                "PRAGMA table_info(domestic_cup_match_state_observations)"
            )
        }
        policy_columns = {
            row[1] for row in connection.execute(
                "PRAGMA table_info(domestic_cup_policy_decisions)"
            )
        }
        ledger = connection.execute(
            "SELECT checksum FROM schema_migrations WHERE version=?",
            (MIGRATION_VERSION,),
        ).fetchone()
    finally:
        connection.close()
    assert {"stage_code", "round_code", "tie_id", "format_resolution_status"} <= context_columns
    assert {"stage_code", "round_code", "tie_id", "format_rule_checksum"} <= observation_columns
    assert "profile_selection_json" in policy_columns
    assert ledger == (MIGRATION_CHECKSUM,)


def test_plan_does_not_create_missing_database(tmp_path):
    database = tmp_path / "missing.db"
    assert plan_migration(database)["pending"] is True
    assert not database.exists()
