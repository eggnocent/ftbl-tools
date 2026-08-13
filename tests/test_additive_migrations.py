from __future__ import annotations

import pytest
from sqlalchemy import create_engine, inspect, text

from backend.models.database import AdditiveMigrationError, ensure_additive_column


def test_additive_column_handles_fresh_and_existing_schema():
    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        conn.execute(text("CREATE TABLE demo (id INTEGER)")); conn.commit()
        assert ensure_additive_column(conn, "demo", "label", "TEXT") == "ADDED"
        assert ensure_additive_column(conn, "demo", "label", "TEXT") == "ALREADY_EXISTS"


def test_additive_column_surfaces_unexpected_failure():
    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        with pytest.raises(AdditiveMigrationError, match="MIGRATION_FAILED"):
            ensure_additive_column(conn, "missing_table", "label", "TEXT")


def test_production_canary_observation_columns_upgrade_existing_table():
    from backend.models.database import ensure_production_canary_observation_schema

    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE llm_production_canary_snapshots (
                id INTEGER PRIMARY KEY,
                snapshot_id TEXT NOT NULL UNIQUE,
                match_id INTEGER NOT NULL,
                treatment_id TEXT NOT NULL,
                assignment_version TEXT NOT NULL
            )
        """))
        conn.commit()
        assert ensure_production_canary_observation_schema(conn) == "MIGRATED"
        assert ensure_production_canary_observation_schema(conn) == "ALREADY_CURRENT"
        columns = {column["name"] for column in inspect(conn).get_columns("llm_production_canary_snapshots")}
        assert {"observation_id", "assignment_id"}.issubset(columns)
        indexes = {index["name"] for index in inspect(conn).get_indexes("llm_production_canary_snapshots")}
        assert "ux_llm_production_canary_observation_id" in indexes
        assert "ix_llm_production_canary_assignment_id" in indexes
