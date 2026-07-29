from __future__ import annotations

import sqlite3
import json

import pytest
from sqlalchemy.exc import SQLAlchemyError

import backend.tools.migrate_team_stat_snapshots as migration_module
from backend.tools.migrate_team_stat_snapshots import (
    ALL_MIGRATION_VERSIONS,
    BASE_MIGRATION_VERSION,
    MIGRATION_VERSION,
    apply_migrations,
    plan_migrations,
)


def _create_base_dependencies(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TABLE teams_canonical (id INTEGER PRIMARY KEY)"
    )
    connection.execute(
        """
        CREATE TABLE scrape_jobs (
            id INTEGER PRIMARY KEY,
            job_type TEXT NOT NULL,
            scope_type TEXT,
            scope_key TEXT,
            status TEXT NOT NULL
        )
        """
    )


def _initialize_base_database(database) -> None:
    connection = sqlite3.connect(database)
    try:
        _create_base_dependencies(connection)
        connection.commit()
    finally:
        connection.close()


def _insert_minimal_snapshot(
    connection: sqlite3.Connection,
    *,
    metric_count: int = 0,
) -> int:
    cursor = connection.execute(
        """
        INSERT INTO team_stat_snapshots (
            snapshot_key, content_hash, metric_count, ingestion_run_id,
            provider, source, provider_team_name, competition_key,
            season_key, stage_key, scope, is_national_team, available_at,
            scraped_at, quality_status, payload_hash, adapter_version,
            schema_version, created_at
        ) VALUES (
            ?, ?, ?, 'test-run', 'sofascore', 'test', 'Test United',
            'eng.1', '2026-2027', '', 'overall', 0,
            datetime('now'), datetime('now'), 'ELIGIBLE', ?, 'v1', 'v1',
            datetime('now')
        )
        """,
        ("a" * 64, "b" * 64, metric_count, "c" * 64),
    )
    return int(cursor.lastrowid)


def test_plan_is_read_only_for_missing_database(tmp_path):
    database = tmp_path / "football.db"

    plan = plan_migrations(database)

    assert plan.pending_versions == ALL_MIGRATION_VERSIONS
    assert plan.audit["database_exists"] is False
    assert not database.exists()


def test_apply_fails_before_creating_database_without_base_dependencies(tmp_path):
    database = tmp_path / "football.db"

    with pytest.raises(RuntimeError, match="base dependency tables missing"):
        apply_migrations(database, backup_dir=tmp_path / "backups")

    assert not database.exists()


def test_apply_creates_backup_ledger_and_is_idempotent(tmp_path):
    database = tmp_path / "football.db"
    connection = sqlite3.connect(database)
    _create_base_dependencies(connection)
    connection.execute("CREATE TABLE existing_data (id INTEGER PRIMARY KEY, value TEXT)")
    connection.execute("INSERT INTO existing_data(value) VALUES ('preserved')")
    connection.commit()
    connection.close()
    backup_dir = tmp_path / "backups"

    first = apply_migrations(database, backup_dir=backup_dir)
    second = apply_migrations(database, backup_dir=backup_dir)

    assert first["applied_versions"] == list(ALL_MIGRATION_VERSIONS)
    assert first["backup"] is not None
    assert second["already_current"] is True
    assert second["backup"] is None
    assert len(list(backup_dir.glob("*.bak"))) == 1
    connection = sqlite3.connect(database)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        versions = tuple(
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )
        )
        preserved = connection.execute(
            "SELECT value FROM existing_data"
        ).fetchone()[0]
    finally:
        connection.close()
    assert {
        "team_stat_snapshots",
        "team_stat_values",
        "source_arbitration_eval_snapshots",
        "schema_migrations",
    }.issubset(tables)
    assert versions == ALL_MIGRATION_VERSIONS
    assert preserved == "preserved"


def test_checksum_mismatch_fails_hard(tmp_path):
    database = tmp_path / "football.db"
    connection = sqlite3.connect(database)
    connection.execute(
        """
        CREATE TABLE schema_migrations (
            version TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            checksum TEXT NOT NULL,
            execution_ms INTEGER NOT NULL,
            details_json JSON,
            applied_at DATETIME NOT NULL
        )
        """
    )
    connection.execute(
        "INSERT INTO schema_migrations VALUES (?, ?, ?, ?, ?, datetime('now'))",
        (BASE_MIGRATION_VERSION, "tampered", "bad-checksum", 0, None),
    )
    connection.commit()
    connection.close()

    with pytest.raises(RuntimeError, match="checksum mismatch"):
        plan_migrations(database)


def test_incompatible_preexisting_table_fails_without_migration_record(tmp_path):
    database = tmp_path / "football.db"
    connection = sqlite3.connect(database)
    _create_base_dependencies(connection)
    connection.execute(
        "CREATE TABLE team_stat_snapshots (id INTEGER PRIMARY KEY)"
    )
    connection.commit()
    connection.close()

    with pytest.raises((RuntimeError, SQLAlchemyError)):
        apply_migrations(database, backup_dir=tmp_path / "backups")

    connection = sqlite3.connect(database)
    try:
        has_ledger = connection.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type = 'table' AND name = 'schema_migrations'"
        ).fetchone()[0]
        recorded = (
            connection.execute(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = ?",
                (BASE_MIGRATION_VERSION,),
            ).fetchone()[0]
            if has_ledger
            else 0
        )
    finally:
        connection.close()
    assert recorded == 0


def test_known_empty_eval_draft_is_archived_before_final_schema(tmp_path):
    database = tmp_path / "football.db"
    connection = sqlite3.connect(database)
    _create_base_dependencies(connection)
    connection.execute(
        """
        CREATE TABLE source_arbitration_eval_snapshots (
            id INTEGER PRIMARY KEY,
            snapshot_key TEXT NOT NULL,
            evaluation_group TEXT NOT NULL,
            decision_at DATETIME NOT NULL,
            frozen_input_json JSON NOT NULL,
            provenance_json JSON NOT NULL,
            lambda_json JSON,
            source_influenced BOOLEAN NOT NULL,
            is_pre_kickoff BOOLEAN NOT NULL,
            used_for_final_prediction BOOLEAN NOT NULL,
            production_allowed BOOLEAN NOT NULL
        )
        """
    )
    connection.execute(
        "CREATE INDEX ix_source_arb_eval_match "
        "ON source_arbitration_eval_snapshots (id)"
    )
    connection.commit()
    connection.close()

    result = apply_migrations(database, backup_dir=tmp_path / "backups")

    assert result["applied_versions"] == list(ALL_MIGRATION_VERSIONS)
    connection = sqlite3.connect(database)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        final_columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(source_arbitration_eval_snapshots)"
            )
        }
        details = json.loads(
            connection.execute(
                "SELECT details_json FROM schema_migrations WHERE version = ?",
                (BASE_MIGRATION_VERSION,),
            ).fetchone()[0]
        )
    finally:
        connection.close()

    archive = (
        "source_arbitration_eval_snapshots_pre_"
        f"{BASE_MIGRATION_VERSION}_draft"
    )
    assert archive in tables
    assert {"evaluation_group_id", "canonical_input_json", "lambda_home"} <= (
        final_columns
    )
    assert details["archived_empty_drafts"] == [
        {
            "table": "source_arbitration_eval_snapshots",
            "archive": archive,
        }
    ]


def test_already_current_migration_rejects_missing_append_only_trigger(tmp_path):
    database = tmp_path / "football.db"
    _initialize_base_database(database)
    apply_migrations(database, backup_dir=tmp_path / "backups")
    connection = sqlite3.connect(database)
    connection.execute("DROP TRIGGER trg_team_stat_snapshots_no_update")
    connection.commit()
    connection.close()

    with pytest.raises(RuntimeError, match="missing triggers"):
        apply_migrations(database, backup_dir=tmp_path / "backups")


def test_plan_rejects_noop_trigger_with_expected_name(tmp_path):
    database = tmp_path / "football.db"
    _initialize_base_database(database)
    apply_migrations(database, backup_dir=tmp_path / "backups")
    connection = sqlite3.connect(database)
    connection.execute("DROP TRIGGER trg_team_stat_snapshots_no_update")
    connection.execute(
        """
        CREATE TRIGGER trg_team_stat_snapshots_no_update
        BEFORE UPDATE ON team_stat_snapshots
        BEGIN
            SELECT 1;
        END
        """
    )
    connection.commit()
    connection.close()

    with pytest.raises(RuntimeError, match="invalid trigger definitions"):
        plan_migrations(database)


def test_v3_backfills_metric_count_and_replaces_per_tier_lease(tmp_path):
    database = tmp_path / "football.db"
    _initialize_base_database(database)
    apply_migrations(database, backup_dir=tmp_path / "backups")

    connection = sqlite3.connect(database)
    try:
        snapshot_id = _insert_minimal_snapshot(connection, metric_count=2)
        for metric_key, value in (("xg_for_pm", 1.2), ("xga_pm", 0.9)):
            connection.execute(
                """
                INSERT INTO team_stat_values (
                    snapshot_id, metric_key, value, unit,
                    validation_status, created_at
                ) VALUES (?, ?, ?, 'per_match', 'VALID', datetime('now'))
                """,
                (snapshot_id, metric_key, value),
            )
        connection.execute("DROP TRIGGER trg_team_stat_snapshots_no_update")
        connection.execute(
            "UPDATE team_stat_snapshots SET metric_count = 0 WHERE id = ?",
            (snapshot_id,),
        )
        connection.execute(
            """
            CREATE TRIGGER trg_team_stat_snapshots_no_update
            BEFORE UPDATE ON team_stat_snapshots
            BEGIN
                SELECT RAISE(ABORT, 'team_stat_snapshots is append-only');
            END
            """
        )
        connection.execute(
            "DELETE FROM schema_migrations WHERE version = ?",
            (MIGRATION_VERSION,),
        )
        connection.execute(
            "DROP INDEX ux_scrape_jobs_active_sofascore_provider"
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX ux_scrape_jobs_active_sofascore_tier
            ON scrape_jobs (job_type, scope_type, scope_key)
            WHERE job_type = 'TEAM_STATS'
              AND scope_type = 'all'
              AND scope_key LIKE 'sofascore-tier-%'
              AND status IN ('QUEUED', 'RUNNING')
            """
        )
        connection.commit()
    finally:
        connection.close()

    result = apply_migrations(database, backup_dir=tmp_path / "backups")

    assert result["applied_versions"] == [MIGRATION_VERSION]
    connection = sqlite3.connect(database)
    try:
        metric_count = connection.execute(
            "SELECT metric_count FROM team_stat_snapshots WHERE id = ?",
            (snapshot_id,),
        ).fetchone()[0]
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
    finally:
        connection.close()
    assert metric_count == 2
    assert "ux_scrape_jobs_active_sofascore_provider" in indexes
    assert "ux_scrape_jobs_active_sofascore_tier" not in indexes


def test_v3_preflight_preserves_trigger_when_provider_jobs_conflict(tmp_path):
    database = tmp_path / "football.db"
    _initialize_base_database(database)
    apply_migrations(database, backup_dir=tmp_path / "backups")

    connection = sqlite3.connect(database)
    try:
        snapshot_id = _insert_minimal_snapshot(connection)
        connection.execute(
            "DELETE FROM schema_migrations WHERE version = ?",
            (MIGRATION_VERSION,),
        )
        connection.execute(
            "DROP INDEX ux_scrape_jobs_active_sofascore_provider"
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX ux_scrape_jobs_active_sofascore_tier
            ON scrape_jobs (job_type, scope_type, scope_key)
            WHERE job_type = 'TEAM_STATS'
              AND scope_type = 'all'
              AND scope_key LIKE 'sofascore-tier-%'
              AND status IN ('QUEUED', 'RUNNING')
            """
        )
        connection.executemany(
            """
            INSERT INTO scrape_jobs (job_type, scope_type, scope_key, status)
            VALUES ('TEAM_STATS', 'all', ?, 'RUNNING')
            """,
            (("sofascore-tier-b",), ("sofascore-tier-c",)),
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="multiple active Sofascore provider jobs"):
        apply_migrations(database, backup_dir=tmp_path / "backups")

    connection = sqlite3.connect(database)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "UPDATE team_stat_snapshots SET quality_status = 'MUTATED' "
                "WHERE id = ?",
                (snapshot_id,),
            )
    finally:
        connection.close()


def test_failed_v3_post_audit_restores_append_only_trigger(tmp_path, monkeypatch):
    database = tmp_path / "football.db"
    _initialize_base_database(database)
    apply_migrations(database, backup_dir=tmp_path / "backups")

    connection = sqlite3.connect(database)
    try:
        snapshot_id = _insert_minimal_snapshot(connection)
        connection.execute(
            "DELETE FROM schema_migrations WHERE version = ?",
            (MIGRATION_VERSION,),
        )
        connection.commit()
    finally:
        connection.close()

    def _fail_post_audit(_connection):
        raise RuntimeError("synthetic post-audit failure")

    monkeypatch.setattr(migration_module, "_validate_schema", _fail_post_audit)
    with pytest.raises(RuntimeError, match="synthetic post-audit failure"):
        apply_migrations(database, backup_dir=tmp_path / "backups")

    connection = sqlite3.connect(database)
    try:
        trigger_count = connection.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type = 'trigger' "
            "AND name = 'trg_team_stat_snapshots_no_update'"
        ).fetchone()[0]
        assert trigger_count == 1
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "UPDATE team_stat_snapshots SET quality_status = 'MUTATED' "
                "WHERE id = ?",
                (snapshot_id,),
            )
    finally:
        connection.close()


def test_plan_rejects_weakened_provider_lease_predicate(tmp_path):
    database = tmp_path / "football.db"
    _initialize_base_database(database)
    apply_migrations(database, backup_dir=tmp_path / "backups")

    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "DROP INDEX ux_scrape_jobs_active_sofascore_provider"
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX ux_scrape_jobs_active_sofascore_provider
            ON scrape_jobs (job_type)
            WHERE job_type = 'TEAM_STATS'
              AND scope_key LIKE 'sofascore-tier-%'
              AND status IN ('QUEUED', 'RUNNING')
            """
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="invalid index definition"):
        plan_migrations(database)
