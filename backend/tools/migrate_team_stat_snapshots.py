"""Versioned SQLite migration for immutable team-stat arbitration snapshots.

The default command is a read-only plan. ``--apply`` creates an online SQLite
backup first, then executes and audits the migration in one transaction.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Connection, Engine

from backend.models.database import (
    SchemaMigration,
    SourceArbitrationEvalSnapshot,
    TeamStatSnapshot,
    TeamStatValue,
)

BASE_MIGRATION_VERSION = "20260729_001"
BASE_MIGRATION_NAME = "immutable_team_stat_source_arbitration_snapshots"
BASE_MIGRATION_CHECKSUM = (
    "e3c3a0c7605c1206fe2e325ecbee31864d865df5f922d850e239b71df7ac0f99"
)
SEAL_MIGRATION_VERSION = "20260729_002"
SEAL_MIGRATION_NAME = "seal_team_stat_snapshot_metrics_and_active_tier_jobs"
SEAL_MIGRATION_CHECKSUM = (
    "a0f0cf989a90ba053fce329153bcbc5fc7c7405924966346c1f6413d8c5fe0dc"
)
MIGRATION_VERSION = "20260729_003"
MIGRATION_NAME = "backfill_metric_count_and_provider_wide_sofascore_lease"
MIGRATION_TABLES = (
    SchemaMigration.__table__,
    TeamStatSnapshot.__table__,
    TeamStatValue.__table__,
    SourceArbitrationEvalSnapshot.__table__,
)
APPEND_ONLY_TABLES = (
    "team_stat_snapshots",
    "team_stat_values",
    "source_arbitration_eval_snapshots",
)
BASE_DEPENDENCY_COLUMNS = {
    "teams_canonical": {"id"},
    "scrape_jobs": {"id", "job_type", "scope_type", "scope_key", "status"},
}
SOFASCORE_PROVIDER_LEASE_INDEX = "ux_scrape_jobs_active_sofascore_provider"
OBSOLETE_SOFASCORE_TIER_LEASE_INDEX = "ux_scrape_jobs_active_sofascore_tier"
_SOFASCORE_PROVIDER_LEASE_FRAGMENTS = (
    "create unique index",
    "on scrape_jobs (job_type)",
    "job_type = 'team_stats'",
    "scope_type = 'all'",
    "scope_key like 'sofascore-tier-%'",
    "status in ('queued', 'running')",
)
_KNOWN_EMPTY_DRAFT_SCHEMAS = {
    "source_arbitration_eval_snapshots": {
        "snapshot_key",
        "evaluation_group",
        "decision_at",
        "frozen_input_json",
        "provenance_json",
        "lambda_json",
        "source_influenced",
        "is_pre_kickoff",
        "used_for_final_prediction",
        "production_allowed",
    },
}
REQUIRED_INDEXES = {
    index.name
    for table in MIGRATION_TABLES
    for index in table.indexes
    if index.name
}
REQUIRED_UNIQUE_CONSTRAINTS = {
    table.name: {
        constraint.name
        for constraint in table.constraints
        if constraint.__class__.__name__ == "UniqueConstraint" and constraint.name
    }
    for table in MIGRATION_TABLES
}
REQUIRED_CHECK_CONSTRAINTS = {
    table.name: {
        constraint.name
        for constraint in table.constraints
        if constraint.__class__.__name__ == "CheckConstraint" and constraint.name
    }
    for table in MIGRATION_TABLES
}
MIGRATION_MANIFEST = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "tables": {
        table.name: [column.name for column in table.columns]
        for table in MIGRATION_TABLES
    },
    "indexes": {
        table.name: sorted(index.name for index in table.indexes if index.name)
        for table in MIGRATION_TABLES
    },
    "unique_constraints": {
        table: sorted(names)
        for table, names in REQUIRED_UNIQUE_CONSTRAINTS.items()
    },
    "check_constraints": {
        table: sorted(names)
        for table, names in REQUIRED_CHECK_CONSTRAINTS.items()
    },
    "append_only": list(APPEND_ONLY_TABLES),
}
MIGRATION_CHECKSUM = (
    "5d5b02cca80cd42fc431c39d4f12b2e0204fa8f9074c68deed7776f1e2383bcd"
)
MIGRATION_CHECKSUMS = {
    BASE_MIGRATION_VERSION: BASE_MIGRATION_CHECKSUM,
    SEAL_MIGRATION_VERSION: SEAL_MIGRATION_CHECKSUM,
    MIGRATION_VERSION: MIGRATION_CHECKSUM,
}
MIGRATION_NAMES = {
    BASE_MIGRATION_VERSION: BASE_MIGRATION_NAME,
    SEAL_MIGRATION_VERSION: SEAL_MIGRATION_NAME,
    MIGRATION_VERSION: MIGRATION_NAME,
}
ALL_MIGRATION_VERSIONS = (
    BASE_MIGRATION_VERSION,
    SEAL_MIGRATION_VERSION,
    MIGRATION_VERSION,
)


@dataclass(frozen=True)
class MigrationPlan:
    database: str
    current_versions: tuple[str, ...]
    pending_versions: tuple[str, ...]
    audit: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "database": self.database,
            "current_versions": list(self.current_versions),
            "pending_versions": list(self.pending_versions),
            "would_change": bool(self.pending_versions),
            "audit": self.audit,
        }


def _database_url(path: str | Path) -> str:
    return f"sqlite:///{Path(path).expanduser().resolve()}"


def _table_names(connection: Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            text("SELECT name FROM sqlite_master WHERE type = 'table'")
        )
    }


def _index_names(connection: Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            text("SELECT name FROM sqlite_master WHERE type = 'index'")
        )
    }


def _trigger_names(connection: Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            text("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        )
    }


def _applied_versions(connection: Connection) -> dict[str, str]:
    if "schema_migrations" not in _table_names(connection):
        return {}
    return {
        str(row.version): str(row.checksum)
        for row in connection.execute(
            text("SELECT version, checksum FROM schema_migrations ORDER BY version")
        )
    }


def _legacy_duplicate_audit(connection: Connection) -> dict[str, int]:
    if "team_stats" not in _table_names(connection):
        return {"identity_groups": 0, "extra_rows": 0}
    row = connection.execute(
        text(
            """
            SELECT COUNT(*) AS identity_groups, COALESCE(SUM(row_count - 1), 0) AS extra_rows
            FROM (
                SELECT COUNT(*) AS row_count
                FROM team_stats
                GROUP BY team_name, league, COALESCE(season, '')
                HAVING COUNT(*) > 1
            )
            """
        )
    ).one()
    return {
        "identity_groups": int(row.identity_groups or 0),
        "extra_rows": int(row.extra_rows or 0),
    }


def _base_dependency_audit(connection: Connection) -> dict[str, Any]:
    tables = _table_names(connection)
    missing_tables = sorted(set(BASE_DEPENDENCY_COLUMNS) - tables)
    missing_columns: dict[str, list[str]] = {}
    for table, expected_columns in BASE_DEPENDENCY_COLUMNS.items():
        if table not in tables:
            continue
        actual_columns = {
            str(row[1])
            for row in connection.exec_driver_sql(f'PRAGMA table_info("{table}")')
        }
        missing = sorted(expected_columns - actual_columns)
        if missing:
            missing_columns[table] = missing
    return {
        "required_tables_present": sorted(set(BASE_DEPENDENCY_COLUMNS) & tables),
        "required_tables_missing": missing_tables,
        "missing_columns": missing_columns,
    }


def _validate_base_dependencies(connection: Connection) -> dict[str, Any]:
    audit = _base_dependency_audit(connection)
    if audit["required_tables_missing"]:
        raise RuntimeError(
            "team-stat migration base dependency tables missing: "
            + ", ".join(audit["required_tables_missing"])
            + "; initialize the application schema first"
        )
    if audit["missing_columns"]:
        raise RuntimeError(
            "team-stat migration base dependency columns missing: "
            f"{audit['missing_columns']}"
        )
    return audit


def audit_connection(connection: Connection) -> dict[str, Any]:
    connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    tables = _table_names(connection)
    quick_check = str(connection.execute(text("PRAGMA quick_check")).scalar() or "")
    fk_violations = list(connection.execute(text("PRAGMA foreign_key_check")))
    required_tables = set(MIGRATION_MANIFEST["tables"])
    result = {
        "quick_check": quick_check,
        "foreign_key_violation_count": len(fk_violations),
        "legacy_team_stats_duplicates": _legacy_duplicate_audit(connection),
        "required_tables_present": sorted(required_tables & tables),
        "required_tables_missing": sorted(required_tables - tables),
    }
    result["base_dependencies"] = _base_dependency_audit(connection)
    return result


def _validate_existing_migration(applied: dict[str, str]) -> None:
    if SEAL_MIGRATION_VERSION in applied and BASE_MIGRATION_VERSION not in applied:
        raise RuntimeError(
            f"migration {SEAL_MIGRATION_VERSION} exists without prerequisite "
            f"{BASE_MIGRATION_VERSION}"
        )
    if MIGRATION_VERSION in applied and SEAL_MIGRATION_VERSION not in applied:
        raise RuntimeError(
            f"migration {MIGRATION_VERSION} exists without prerequisite "
            f"{SEAL_MIGRATION_VERSION}"
        )
    for version, expected_checksum in MIGRATION_CHECKSUMS.items():
        checksum = applied.get(version)
        if checksum is not None and checksum != expected_checksum:
            raise RuntimeError(
                f"migration {version} checksum mismatch: "
                f"database={checksum}, code={expected_checksum}"
            )


def plan_migrations(
    database: str | Path = "football.db",
    *,
    engine: Engine | None = None,
) -> MigrationPlan:
    path = Path(database).expanduser()
    if engine is None and not path.exists():
        return MigrationPlan(
            database=str(path.resolve()),
            current_versions=(),
            pending_versions=ALL_MIGRATION_VERSIONS,
            audit={
                "database_exists": False,
                "quick_check": "not_run",
                "foreign_key_violation_count": 0,
                "legacy_team_stats_duplicates": {
                    "identity_groups": 0,
                    "extra_rows": 0,
                },
                "required_tables_present": [],
                "required_tables_missing": sorted(MIGRATION_MANIFEST["tables"]),
                "base_dependencies": {
                    "required_tables_present": [],
                    "required_tables_missing": sorted(BASE_DEPENDENCY_COLUMNS),
                    "missing_columns": {},
                },
            },
        )

    owns_engine = engine is None
    engine = engine or create_engine(_database_url(path))
    try:
        with engine.connect() as connection:
            applied = _applied_versions(connection)
            _validate_existing_migration(applied)
            audit = audit_connection(connection)
            pending_versions = tuple(
                version
                for version in ALL_MIGRATION_VERSIONS
                if version not in applied
            )
            if not pending_versions:
                audit["schema_validation"] = _validate_schema(connection)
        return MigrationPlan(
            database=str(path.resolve()),
            current_versions=tuple(sorted(applied)),
            pending_versions=pending_versions,
            audit=audit,
        )
    finally:
        if owns_engine:
            engine.dispose()


def backup_database(
    database: str | Path,
    *,
    backup_dir: str | Path | None = None,
) -> Path | None:
    """Create a consistent SQLite backup, including committed WAL contents."""

    source_path = Path(database).expanduser().resolve()
    if not source_path.exists():
        return None
    destination_dir = (
        Path(backup_dir).expanduser().resolve()
        if backup_dir is not None
        else source_path.parent / ".backups"
    )
    destination_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%S%fZ")
    destination = destination_dir / f"{source_path.name}.{stamp}.bak"
    source = sqlite3.connect(str(source_path))
    target = sqlite3.connect(str(destination))
    try:
        source.backup(target)
        target.commit()
    finally:
        target.close()
        source.close()
    return destination


def _install_append_only_triggers(connection: Connection) -> None:
    for table in APPEND_ONLY_TABLES:
        connection.exec_driver_sql(
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_{table}_no_update
            BEFORE UPDATE ON {table}
            BEGIN
                SELECT RAISE(ABORT, '{table} is append-only');
            END
            """
        )
        connection.exec_driver_sql(
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_{table}_no_delete
            BEFORE DELETE ON {table}
            BEGIN
                SELECT RAISE(ABORT, '{table} is append-only');
            END
            """
        )


def _apply_snapshot_seal_migration(connection: Connection) -> None:
    columns = {
        column[1]
        for column in connection.exec_driver_sql(
            "PRAGMA table_info(team_stat_snapshots)"
        )
    }
    if "metric_count" not in columns:
        connection.exec_driver_sql(
            "ALTER TABLE team_stat_snapshots "
            "ADD COLUMN metric_count INTEGER NOT NULL DEFAULT 0"
        )
    connection.exec_driver_sql(
        """
        CREATE TRIGGER IF NOT EXISTS trg_team_stat_snapshots_metric_count_guard
        BEFORE INSERT ON team_stat_snapshots
        WHEN NEW.metric_count < 0
        BEGIN
            SELECT RAISE(ABORT, 'team_stat_snapshots metric_count must be non-negative');
        END
        """
    )
    connection.exec_driver_sql(
        """
        CREATE TRIGGER IF NOT EXISTS trg_team_stat_values_no_late_insert
        BEFORE INSERT ON team_stat_values
        WHEN (
            SELECT COUNT(*)
            FROM team_stat_values
            WHERE snapshot_id = NEW.snapshot_id
        ) >= COALESCE((
            SELECT metric_count
            FROM team_stat_snapshots
            WHERE id = NEW.snapshot_id
        ), 0)
        BEGIN
            SELECT RAISE(ABORT, 'team_stat_values snapshot is sealed');
        END
        """
    )
    if "scrape_jobs" in _table_names(connection):
        connection.exec_driver_sql(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_scrape_jobs_active_sofascore_tier
            ON scrape_jobs (job_type, scope_type, scope_key)
            WHERE job_type = 'TEAM_STATS'
              AND scope_type = 'all'
              AND scope_key LIKE 'sofascore-tier-%'
              AND status IN ('QUEUED', 'RUNNING')
            """
        )


def _normalized_schema_sql(connection: Connection, object_type: str, name: str) -> str:
    return " ".join(
        str(
            connection.execute(
                text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type = :object_type AND name = :name"
                ),
                {"object_type": object_type, "name": name},
            ).scalar()
            or ""
        ).lower().split()
    )


def _provider_lease_index_error(connection: Connection) -> str | None:
    if SOFASCORE_PROVIDER_LEASE_INDEX not in _index_names(connection):
        return "missing"
    definition = _normalized_schema_sql(
        connection,
        "index",
        SOFASCORE_PROVIDER_LEASE_INDEX,
    )
    if any(
        fragment not in definition
        for fragment in _SOFASCORE_PROVIDER_LEASE_FRAGMENTS
    ):
        return "definition"
    columns = [
        str(row[2])
        for row in connection.exec_driver_sql(
            f'PRAGMA index_info("{SOFASCORE_PROVIDER_LEASE_INDEX}")'
        )
    ]
    if columns != ["job_type"]:
        return "columns"
    return None


def _preflight_sofascore_provider_lease(connection: Connection) -> None:
    active_jobs = connection.execute(
        text(
            """
            SELECT id, scope_key
            FROM scrape_jobs
            WHERE job_type = 'TEAM_STATS'
              AND scope_type = 'all'
              AND scope_key LIKE 'sofascore-tier-%'
              AND status IN ('QUEUED', 'RUNNING')
            ORDER BY id
            """
        )
    ).all()
    if len(active_jobs) > 1:
        rendered = ", ".join(
            f"{int(row.id)}:{row.scope_key}" for row in active_jobs
        )
        raise RuntimeError(
            "multiple active Sofascore provider jobs block migration; "
            f"reconcile them to terminal status first ({rendered})"
        )


def _install_provider_lease_index(connection: Connection) -> None:
    _preflight_sofascore_provider_lease(connection)
    indexes = _index_names(connection)
    if SOFASCORE_PROVIDER_LEASE_INDEX in indexes:
        error = _provider_lease_index_error(connection)
        if error is not None:
            raise RuntimeError(
                "existing Sofascore provider lease index is invalid "
                f"({error}): {SOFASCORE_PROVIDER_LEASE_INDEX}"
            )
    else:
        # Create the stronger provider-wide lease before removing the old
        # per-tier lease. If creation fails, the old protection remains intact.
        connection.exec_driver_sql(
            f"""
            CREATE UNIQUE INDEX {SOFASCORE_PROVIDER_LEASE_INDEX}
            ON scrape_jobs (job_type)
            WHERE job_type = 'TEAM_STATS'
              AND scope_type = 'all'
              AND scope_key LIKE 'sofascore-tier-%'
              AND status IN ('QUEUED', 'RUNNING')
            """
        )
    connection.exec_driver_sql(
        f"DROP INDEX IF EXISTS {OBSOLETE_SOFASCORE_TIER_LEASE_INDEX}"
    )


def _install_snapshot_update_trigger(connection: Connection) -> None:
    connection.exec_driver_sql(
        """
        CREATE TRIGGER IF NOT EXISTS trg_team_stat_snapshots_no_update
        BEFORE UPDATE ON team_stat_snapshots
        BEGIN
            SELECT RAISE(ABORT, 'team_stat_snapshots is append-only');
        END
        """
    )


def _apply_metric_count_backfill_migration(connection: Connection) -> None:
    _validate_base_dependencies(connection)
    _install_provider_lease_index(connection)

    connection.exec_driver_sql(
        "DROP TRIGGER IF EXISTS trg_team_stat_snapshots_no_update"
    )
    try:
        connection.exec_driver_sql(
            """
            UPDATE team_stat_snapshots
            SET metric_count = (
                SELECT COUNT(*)
                FROM team_stat_values
                WHERE team_stat_values.snapshot_id = team_stat_snapshots.id
            )
            """
        )
    finally:
        # This protects failures inside the backfill itself. apply_migrations()
        # also performs a post-rollback repair for later audit/ledger failures.
        _install_snapshot_update_trigger(connection)


def _archive_known_empty_drafts(connection: Connection) -> list[dict[str, str]]:
    """Preserve empty pre-release tables that block the final schema.

    Unknown or non-empty incompatible tables still fail closed. The known draft
    was created by an earlier application import before the versioned migration
    existed, so archiving it is safe and keeps an audit trail.
    """
    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    archived: list[dict[str, str]] = []
    for table_name, draft_signature in _KNOWN_EMPTY_DRAFT_SCHEMAS.items():
        if table_name not in tables:
            continue
        actual_columns = {
            column["name"] for column in inspector.get_columns(table_name)
        }
        expected_columns = set(MIGRATION_MANIFEST["tables"][table_name])
        if expected_columns <= actual_columns:
            continue
        if not draft_signature <= actual_columns:
            continue
        row_count = int(
            connection.execute(
                text(f'SELECT COUNT(*) FROM "{table_name}"')
            ).scalar()
            or 0
        )
        if row_count:
            raise RuntimeError(
                f"known draft table {table_name} is incompatible and non-empty"
            )
        archive_name = f"{table_name}_pre_{BASE_MIGRATION_VERSION}_draft"
        if archive_name in tables:
            raise RuntimeError(
                f"cannot archive {table_name}: {archive_name} already exists"
            )
        schema_objects = connection.execute(
            text(
                """
                SELECT type, name
                FROM sqlite_master
                WHERE tbl_name = :table_name
                  AND type IN ('index', 'trigger')
                  AND sql IS NOT NULL
                """
            ),
            {"table_name": table_name},
        ).all()
        for object_type, object_name in schema_objects:
            keyword = "INDEX" if object_type == "index" else "TRIGGER"
            safe_name = str(object_name).replace('"', '""')
            connection.exec_driver_sql(f'DROP {keyword} "{safe_name}"')
        connection.exec_driver_sql(
            f'ALTER TABLE "{table_name}" RENAME TO "{archive_name}"'
        )
        archived.append({"table": table_name, "archive": archive_name})
    return archived


def _validate_schema(connection: Connection) -> dict[str, Any]:
    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    base_dependencies = _validate_base_dependencies(connection)
    missing_tables = set(MIGRATION_MANIFEST["tables"]) - tables
    if missing_tables:
        raise RuntimeError(
            "migration post-audit missing tables: " + ", ".join(sorted(missing_tables))
        )

    missing_columns: dict[str, list[str]] = {}
    for table, expected_columns in MIGRATION_MANIFEST["tables"].items():
        actual = {column["name"] for column in inspector.get_columns(table)}
        missing = sorted(set(expected_columns) - actual)
        if missing:
            missing_columns[table] = missing
    if missing_columns:
        raise RuntimeError(f"migration post-audit missing columns: {missing_columns}")

    metric_count_mismatches = int(
        connection.execute(
            text(
                """
                SELECT COUNT(*)
                FROM team_stat_snapshots s
                WHERE s.metric_count != (
                    SELECT COUNT(*)
                    FROM team_stat_values v
                    WHERE v.snapshot_id = s.id
                )
                """
            )
        ).scalar()
        or 0
    )
    if metric_count_mismatches:
        raise RuntimeError(
            "migration post-audit metric_count mismatches: "
            f"{metric_count_mismatches}"
        )

    missing_indexes = REQUIRED_INDEXES - _index_names(connection)
    if missing_indexes:
        raise RuntimeError(
            "migration post-audit missing indexes: " + ", ".join(sorted(missing_indexes))
        )
    missing_unique_constraints: dict[str, list[str]] = {}
    missing_check_constraints: dict[str, list[str]] = {}
    for table in MIGRATION_MANIFEST["tables"]:
        actual_unique = {
            item.get("name")
            for item in inspector.get_unique_constraints(table)
            if item.get("name")
        }
        missing_unique = REQUIRED_UNIQUE_CONSTRAINTS[table] - actual_unique
        if missing_unique:
            missing_unique_constraints[table] = sorted(missing_unique)
        actual_checks = {
            item.get("name")
            for item in inspector.get_check_constraints(table)
            if item.get("name")
        }
        missing_checks = REQUIRED_CHECK_CONSTRAINTS[table] - actual_checks
        if missing_checks:
            missing_check_constraints[table] = sorted(missing_checks)
    if missing_unique_constraints:
        raise RuntimeError(
            "migration post-audit missing unique constraints: "
            f"{missing_unique_constraints}"
        )
    if missing_check_constraints:
        raise RuntimeError(
            "migration post-audit missing check constraints: "
            f"{missing_check_constraints}"
        )
    triggers = _trigger_names(connection)
    required_triggers = {
        f"trg_{table}_{operation}"
        for table in APPEND_ONLY_TABLES
        for operation in ("no_update", "no_delete")
    }
    required_triggers.add("trg_team_stat_values_no_late_insert")
    required_triggers.add("trg_team_stat_snapshots_metric_count_guard")
    missing_triggers = required_triggers - triggers
    if missing_triggers:
        raise RuntimeError(
            "migration post-audit missing triggers: "
            + ", ".join(sorted(missing_triggers))
        )
    trigger_sql = {
        str(row.name): " ".join(str(row.sql or "").lower().split())
        for row in connection.execute(
            text(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'trigger' AND name IN ("
                + ",".join(f"'{name}'" for name in sorted(required_triggers))
                + ")"
            )
        )
    }
    invalid_triggers: list[str] = []
    for table in APPEND_ONLY_TABLES:
        for operation in ("update", "delete"):
            name = f"trg_{table}_no_{operation}"
            definition = trigger_sql.get(name, "")
            required_fragments = (
                f"before {operation} on {table}",
                "raise(abort",
                f"{table} is append-only",
            )
            if any(fragment not in definition for fragment in required_fragments):
                invalid_triggers.append(name)
    seal_definition = trigger_sql.get(
        "trg_team_stat_values_no_late_insert",
        "",
    )
    if any(
        fragment not in seal_definition
        for fragment in (
            "before insert on team_stat_values",
            "select count(*)",
            "metric_count",
            "snapshot is sealed",
            "raise(abort",
        )
    ):
        invalid_triggers.append("trg_team_stat_values_no_late_insert")
    metric_guard_definition = trigger_sql.get(
        "trg_team_stat_snapshots_metric_count_guard",
        "",
    )
    if any(
        fragment not in metric_guard_definition
        for fragment in (
            "before insert on team_stat_snapshots",
            "new.metric_count < 0",
            "must be non-negative",
            "raise(abort",
        )
    ):
        invalid_triggers.append("trg_team_stat_snapshots_metric_count_guard")
    if invalid_triggers:
        raise RuntimeError(
            "migration post-audit invalid trigger definitions: "
            + ", ".join(sorted(invalid_triggers))
        )
    provider_lease_error = _provider_lease_index_error(connection)
    if provider_lease_error == "missing":
        raise RuntimeError(
            "migration post-audit missing indexes: "
            + SOFASCORE_PROVIDER_LEASE_INDEX
        )
    if provider_lease_error is not None:
        raise RuntimeError(
            "migration post-audit invalid index definition: "
            f"{SOFASCORE_PROVIDER_LEASE_INDEX} ({provider_lease_error})"
        )
    if OBSOLETE_SOFASCORE_TIER_LEASE_INDEX in _index_names(connection):
        raise RuntimeError(
            "migration post-audit obsolete index remains: "
            + OBSOLETE_SOFASCORE_TIER_LEASE_INDEX
        )
    return {
        "tables": sorted(MIGRATION_MANIFEST["tables"]),
        "indexes": sorted(REQUIRED_INDEXES),
        "unique_constraints": {
            table: sorted(names)
            for table, names in REQUIRED_UNIQUE_CONSTRAINTS.items()
            if names
        },
        "check_constraints": {
            table: sorted(names)
            for table, names in REQUIRED_CHECK_CONSTRAINTS.items()
            if names
        },
        "append_only_triggers": sorted(required_triggers),
        "metric_count_mismatches": metric_count_mismatches,
        "provider_lease_index": SOFASCORE_PROVIDER_LEASE_INDEX,
        "base_dependencies": base_dependencies,
    }


def apply_migrations(
    database: str | Path = "football.db",
    *,
    backup_dir: str | Path | None = None,
    engine: Engine | None = None,
) -> dict[str, Any]:
    """Apply pending migrations transactionally and fail on any audit error."""

    path = Path(database).expanduser()
    before = plan_migrations(path, engine=engine)
    dependency_audit = before.audit.get("base_dependencies") or {}
    missing_dependency_tables = dependency_audit.get("required_tables_missing") or []
    missing_dependency_columns = dependency_audit.get("missing_columns") or {}
    if missing_dependency_tables:
        raise RuntimeError(
            "team-stat migration base dependency tables missing: "
            + ", ".join(str(item) for item in missing_dependency_tables)
            + "; initialize the application schema first"
        )
    if missing_dependency_columns:
        raise RuntimeError(
            "team-stat migration base dependency columns missing: "
            f"{missing_dependency_columns}"
        )
    if not before.pending_versions:
        owns_current_engine = engine is None
        current_engine = engine or create_engine(_database_url(path))
        try:
            with current_engine.connect() as connection:
                connection.exec_driver_sql("PRAGMA foreign_keys=ON")
                schema_validation = _validate_schema(connection)
                post_audit = audit_connection(connection)
                post_audit["schema_validation"] = schema_validation
            return {
                "database": before.database,
                "backup": None,
                "applied_versions": [],
                "already_current": True,
                "pre_audit": before.audit,
                "post_audit": post_audit,
            }
        finally:
            if owns_current_engine:
                current_engine.dispose()
    if before.audit.get("quick_check") not in {"ok", "not_run"}:
        raise RuntimeError(
            f"database quick_check failed before migration: {before.audit['quick_check']}"
        )

    backup_path = None if engine is not None else backup_database(path, backup_dir=backup_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    owns_engine = engine is None
    engine = engine or create_engine(_database_url(path))
    started = time.monotonic()
    metric_backfill_started = False
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            _validate_base_dependencies(connection)
            pre_audit = audit_connection(connection)
            applied = _applied_versions(connection)
            _validate_existing_migration(applied)
            pending = [
                version
                for version in ALL_MIGRATION_VERSIONS
                if version not in applied
            ]
            archived_drafts: list[dict[str, str]] = []
            if BASE_MIGRATION_VERSION in pending:
                archived_drafts = _archive_known_empty_drafts(connection)
                for table in MIGRATION_TABLES:
                    table.create(bind=connection, checkfirst=True)
                    for index in table.indexes:
                        index.create(bind=connection, checkfirst=True)
                _install_append_only_triggers(connection)
            if SEAL_MIGRATION_VERSION in pending:
                _apply_snapshot_seal_migration(connection)
            if MIGRATION_VERSION in pending:
                metric_backfill_started = True
                _apply_metric_count_backfill_migration(connection)

            schema_details = _validate_schema(connection)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            for version in pending:
                details = {
                    "pre_audit": pre_audit,
                    "schema": schema_details,
                }
                if version == BASE_MIGRATION_VERSION:
                    details["archived_empty_drafts"] = archived_drafts
                connection.execute(
                    SchemaMigration.__table__.insert().values(
                        version=version,
                        name=MIGRATION_NAMES[version],
                        checksum=MIGRATION_CHECKSUMS[version],
                        execution_ms=elapsed_ms,
                        details_json=details,
                        applied_at=datetime.utcnow(),
                    )
                )
            post_audit = audit_connection(connection)
            if post_audit["quick_check"] != "ok":
                raise RuntimeError(
                    f"database quick_check failed after migration: "
                    f"{post_audit['quick_check']}"
                )
        return {
            "database": str(path.resolve()),
            "backup": str(backup_path) if backup_path else None,
            "applied_versions": pending,
            "already_current": False,
            "pre_audit": pre_audit,
            "post_audit": post_audit,
        }
    except Exception as exc:
        if metric_backfill_started:
            try:
                # SQLite DDL rollback can remove the trigger recreated inside
                # the failed transaction while retaining the earlier DROP.
                # Repair it in a fresh transaction before surfacing the error.
                with engine.begin() as recovery_connection:
                    if "team_stat_snapshots" in _table_names(recovery_connection):
                        _install_snapshot_update_trigger(recovery_connection)
            except Exception as recovery_error:
                exc.add_note(
                    "failed to restore team_stat_snapshots append-only trigger: "
                    f"{recovery_error}"
                )
        raise
    finally:
        if owns_engine:
            engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Plan or apply the immutable team-stat snapshot migration"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="read-only migration plan")
    mode.add_argument("--apply", action="store_true", help="backup and apply migration")
    parser.add_argument("--db", default="football.db", help="SQLite database path")
    parser.add_argument(
        "--backup-dir",
        default=None,
        help="backup destination (default: DB directory/.backups)",
    )
    args = parser.parse_args()

    result = (
        apply_migrations(args.db, backup_dir=args.backup_dir)
        if args.apply
        else plan_migrations(args.db).to_dict()
    )
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
