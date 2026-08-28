from pathlib import Path
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.tools.migrate_uefa_phase_policy import (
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


def test_migration_is_idempotent_and_ledgers_are_append_only(tmp_path):
    database = tmp_path / "football.db"
    _base_database(database)
    first = apply_migration(database, backup_dir=tmp_path / "backups")
    second = apply_migration(database, backup_dir=tmp_path / "backups")
    assert first["applied"] is True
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
            "INSERT INTO uefa_phase_policy_decisions "
            "(decision_id,prediction_id,match_id,competition_code,captured_at,is_pre_kickoff,"
            "policy_version,policy_checksum,status,evidence_mode,phase_key,profile_key,"
            "match_state_json,policy_snapshot_json,pre_phase_lambda_json,published_lambda_json,"
            "published_probabilities_json,market_effects_json,reason_codes_json,production_effect,"
            "used_for_final_prediction,created_at) VALUES "
            "('d','p',1,'UCL','2026-08-26',1,'v','c','ACTIVE','FORWARD_PIT','LEAGUE_PHASE',"
            "'UCL:LEAGUE_PHASE','{}','{}','{}','{}','{}','{}','[]','PHASE_AND_MARKETS',1,'2026-08-26')"
        )
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "UPDATE uefa_phase_policy_decisions SET status='GENERIC_FALLBACK'"
            )
    finally:
        connection.close()
    assert {
        "uefa_phase_policy_decisions", "uefa_phase_policy_results",
        "uefa_phase_evidence_runs", "uefa_phase_rollout_events",
    }.issubset(tables)
    assert len([name for name in triggers if name.startswith("trg_uefa_phase_")]) == 8
    assert ledger == (MIGRATION_CHECKSUM,)
    connection = sqlite3.connect(database)
    try:
        bootstrap = connection.execute(
            "SELECT previous_state,target_state,canary_percent "
            "FROM uefa_phase_rollout_events"
        ).fetchone()
        legacy = connection.execute(
            "SELECT rollout_status,effective_arm,evidence_eligible "
            "FROM uefa_phase_policy_decisions WHERE decision_id='d'"
        ).fetchone()
    finally:
        connection.close()
    # A schema migration installs tables; it must not grant production
    # authority.  It used to seed CANARY 10% on the offline holdout alone, by
    # inserting the rollout event directly and bypassing the evidence gate.
    assert bootstrap == ("SHADOW", "SHADOW", 0.0)
    assert legacy == ("LEGACY_UNPAIRED", "CONTROL", 0)


def test_plan_does_not_create_missing_database(tmp_path):
    database = tmp_path / "missing.db"
    assert plan_migration(database)["pending"] is True
    assert not database.exists()


def test_partial_existing_table_cannot_be_sealed_as_current(tmp_path):
    database = tmp_path / "football.db"
    _base_database(database)
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE uefa_phase_policy_decisions (id INTEGER PRIMARY KEY)"
    )
    connection.commit()
    connection.close()

    plan = plan_migration(database)

    assert "decision_id" in plan["audit"]["missing_columns"][
        "uefa_phase_policy_decisions"
    ]
    with pytest.raises(RuntimeError, match="schema incomplete"):
        apply_migration(database, backup_dir=tmp_path / "backups")
