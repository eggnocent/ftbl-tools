"""Versioned additive migration for UEFA Phase-5 rollout governance."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any
from datetime import datetime, timezone

from sqlalchemy import create_engine, inspect, text

from backend.models.database import (
    SchemaMigration,
    UefaPhaseEvidenceRun,
    UefaPhasePolicyDecisionRow,
    UefaPhasePolicyResult,
    UefaPhaseRolloutEvent,
)
from backend.core.prediction.uefa_phase_policy import (
    UEFA_PHASE_POLICY_VERSION,
    load_uefa_phase_artifact,
)
from backend.tools.migrate_domestic_cup_match_state import (
    _prune_backups,
    _validate_backup,
)


MIGRATION_VERSION = "20260826_006"
MIGRATION_NAME = "uefa_phase_rollout_governance"
_MODELS = (
    UefaPhasePolicyDecisionRow,
    UefaPhasePolicyResult,
    UefaPhaseEvidenceRun,
    UefaPhaseRolloutEvent,
)
_ADDITIVE_DECISION_COLUMNS = {
    "rollout_status": "TEXT NOT NULL DEFAULT 'LEGACY_UNPAIRED'",
    "effective_arm": "TEXT NOT NULL DEFAULT 'CONTROL'",
    "configured_authority_json": "JSON NOT NULL DEFAULT '{}'",
    "assignment_json": "JSON NOT NULL DEFAULT '{}'",
    "control_lambda_json": "JSON NOT NULL DEFAULT '{}'",
    "candidate_lambda_json": "JSON NOT NULL DEFAULT '{}'",
    "control_probabilities_json": "JSON NOT NULL DEFAULT '{}'",
    "candidate_probabilities_json": "JSON NOT NULL DEFAULT '{}'",
    "publication_integrity_status": "TEXT NOT NULL DEFAULT 'LEGACY_UNPAIRED'",
    "evidence_eligible": "BOOLEAN NOT NULL DEFAULT 0",
}
_TRIGGERS = tuple(
    (f"trg_{model.__tablename__}_no_{action.casefold()}", model.__tablename__, action)
    for model in _MODELS for action in ("UPDATE", "DELETE")
)
_MANIFEST = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "tables": {
        model.__tablename__: {
            "columns": [column.name for column in model.__table__.columns],
            "indexes": sorted(index.name for index in model.__table__.indexes if index.name),
            "constraints": sorted(
                constraint.name for constraint in model.__table__.constraints if constraint.name
            ),
        } for model in _MODELS
    },
    "triggers": [name for name, _, _ in _TRIGGERS],
    "bootstrap_rollout": {"state": "CANARY", "canary_percent": 10.0},
}
MIGRATION_CHECKSUM = hashlib.sha256(
    json.dumps(_MANIFEST, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


def _tables(connection) -> set[str]:
    return set(inspect(connection).get_table_names())


def _triggers(connection) -> set[str]:
    return {str(row.name) for row in connection.execute(text(
        "SELECT name FROM sqlite_master WHERE type='trigger'"
    )).all()}


def _ledger(connection):
    if "schema_migrations" not in _tables(connection):
        return None
    row = connection.execute(text(
        "SELECT checksum FROM schema_migrations WHERE version=:version"
    ), {"version": MIGRATION_VERSION}).first()
    return str(row.checksum) if row else None


def _audit(connection) -> dict[str, Any]:
    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    missing_columns: dict[str, list[str]] = {}
    missing_indexes: dict[str, list[str]] = {}
    missing_constraints: dict[str, list[str]] = {}
    for model in _MODELS:
        table = model.__tablename__
        if table not in tables:
            continue
        actual_columns = {str(item["name"]) for item in inspector.get_columns(table)}
        actual_indexes = {
            str(item["name"]) for item in inspector.get_indexes(table) if item.get("name")
        }
        actual_constraints = {
            str(item["name"])
            for item in (
                inspector.get_check_constraints(table)
                + inspector.get_unique_constraints(table)
            )
            if item.get("name")
        }
        expected = _MANIFEST["tables"][table]
        missing_columns[table] = sorted(set(expected["columns"]) - actual_columns)
        missing_indexes[table] = sorted(set(expected["indexes"]) - actual_indexes)
        missing_constraints[table] = sorted(
            set(expected["constraints"]) - actual_constraints
        )
    return {
        "matches_table_present": "matches" in tables,
        "tables_present": {model.__tablename__: model.__tablename__ in tables for model in _MODELS},
        "missing_columns": missing_columns,
        "missing_indexes": missing_indexes,
        "missing_constraints": missing_constraints,
        "missing_triggers": sorted(set(_MANIFEST["triggers"]) - _triggers(connection)),
    }


def _schema_complete(audit: dict[str, Any]) -> bool:
    return bool(
        audit.get("matches_table_present")
        and all(dict(audit.get("tables_present") or {}).values())
        and not any(dict(audit.get("missing_columns") or {}).values())
        and not any(dict(audit.get("missing_indexes") or {}).values())
        and not any(dict(audit.get("missing_constraints") or {}).values())
        and not audit.get("missing_triggers")
    )


def plan_migration(database: str | Path) -> dict[str, Any]:
    path = Path(database).expanduser().resolve()
    if not path.exists():
        return {"database": str(path), "database_exists": False, "pending": True, "would_change": True}
    engine = create_engine(f"sqlite:///{path}")
    with engine.connect() as connection:
        ledger = _ledger(connection)
        if ledger and ledger != MIGRATION_CHECKSUM:
            raise RuntimeError(f"migration checksum mismatch for {MIGRATION_VERSION}")
        audit = _audit(connection)
        if ledger and not _schema_complete(audit):
            raise RuntimeError(f"current migration ledger has incomplete schema: {audit}")
        return {
            "database": str(path), "database_exists": True,
            "pending": ledger is None, "would_change": ledger is None,
            "migration_version": MIGRATION_VERSION,
            "migration_checksum": MIGRATION_CHECKSUM, "audit": audit,
        }


def _backup(path: Path, backup_dir: Path) -> tuple[Path, dict[str, Any]]:
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"{path.stem}.{MIGRATION_VERSION}.{int(time.time())}.bak"
    source, destination = sqlite3.connect(path), sqlite3.connect(target)
    try:
        source.backup(destination)
    finally:
        destination.close(); source.close()
    return target, _validate_backup(path, target)


def apply_migration(
    database: str | Path, *, backup_dir: str | Path | None = None,
    retain_backups: int = 2,
) -> dict[str, Any]:
    path = Path(database).expanduser().resolve()
    plan = plan_migration(path)
    if not path.exists() or not plan.get("audit", {}).get("matches_table_present"):
        raise RuntimeError("matches table missing; initialize the application schema first")
    if not plan["pending"]:
        return {**plan, "already_current": True, "applied": False, "backup": None}
    audit_before = dict(plan.get("audit") or {})
    missing_columns = dict(audit_before.get("missing_columns") or {})
    unsafe_missing_columns = {
        table: columns for table, columns in missing_columns.items()
        if columns and not (
            table == UefaPhasePolicyDecisionRow.__tablename__
            and set(columns).issubset(_ADDITIVE_DECISION_COLUMNS)
        )
    }
    if (
        unsafe_missing_columns
        or any(dict(audit_before.get("missing_constraints") or {}).values())
    ):
        # SQLite cannot safely retrofit arbitrary NOT NULL columns or named
        # constraints with CREATE TABLE ... checkfirst.  Refuse to bless a
        # development-era partial table; an operator must repair it explicitly.
        raise RuntimeError(f"UEFA phase schema incomplete: {audit_before}")
    destination = Path(backup_dir).expanduser().resolve() if backup_dir else path.parent / ".backups"
    backup, validation = _backup(path, destination)
    engine = create_engine(f"sqlite:///{path}")
    started = time.monotonic()
    with engine.begin() as connection:
        SchemaMigration.__table__.create(bind=connection, checkfirst=True)
        if UefaPhasePolicyDecisionRow.__tablename__ in _tables(connection):
            existing = {
                str(item["name"]) for item in inspect(connection).get_columns(
                    UefaPhasePolicyDecisionRow.__tablename__
                )
            }
            for column, typedef in _ADDITIVE_DECISION_COLUMNS.items():
                if column not in existing:
                    connection.execute(text(
                        f"ALTER TABLE {UefaPhasePolicyDecisionRow.__tablename__} "
                        f"ADD COLUMN {column} {typedef}"
                    ))
        for model in _MODELS:
            model.__table__.create(bind=connection, checkfirst=True)
            for index in model.__table__.indexes:
                index.create(bind=connection, checkfirst=True)
        for name, table, action in _TRIGGERS:
            connection.execute(text(f"""
                CREATE TRIGGER IF NOT EXISTS {name}
                BEFORE {action} ON {table}
                BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END
            """))
        audit = _audit(connection)
        if not _schema_complete(audit):
            raise RuntimeError(f"UEFA phase schema incomplete: {audit}")
        # A schema migration installs tables; it must not grant production
        # authority.  This previously seeded CANARY 10% on the strength of the
        # offline holdout alone -- a constant-vs-constant comparison on rows
        # with no team identity -- and did so by inserting the rollout event
        # directly, bypassing plan_uefa_rollout_change and its evidence gate.
        # Authority now starts SHADOW; publishing PHASE requires forward
        # evidence on production lambda through the audited CLI.
        artifact = load_uefa_phase_artifact()
        bootstrap_material = {
            "previous_state": "SHADOW",
            "target_state": "SHADOW",
            "canary_percent": 0.0,
            "policy_version": UEFA_PHASE_POLICY_VERSION,
            "artifact_version": artifact.get("artifact_version"),
            "artifact_checksum": artifact.get("computed_checksum"),
            "operator_reason": (
                "Phase-5 bootstrap: authority starts SHADOW; canary requires "
                "a forward evidence run"
            ),
            "actor": "uefa-phase5-migration",
            "automatic": False,
        }
        bootstrap_event_id = hashlib.sha256(json.dumps(
            bootstrap_material, sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        connection.execute(UefaPhaseRolloutEvent.__table__.insert().values(
            event_id=bootstrap_event_id,
            previous_state="SHADOW",
            target_state="SHADOW",
            canary_percent=0.0,
            evidence_run_id=None,
            evidence_checksum=None,
            policy_version=UEFA_PHASE_POLICY_VERSION,
            artifact_version=artifact.get("artifact_version"),
            artifact_checksum=artifact.get("computed_checksum"),
            operator_reason=bootstrap_material["operator_reason"],
            actor=bootstrap_material["actor"],
            automatic=False,
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        ))
        connection.execute(SchemaMigration.__table__.insert().values(
            version=MIGRATION_VERSION, name=MIGRATION_NAME,
            checksum=MIGRATION_CHECKSUM,
            execution_ms=int((time.monotonic() - started) * 1000),
            details_json={"manifest": _MANIFEST, "audit": audit, "backup_validation": validation},
        ))
    current = plan_migration(path)
    removed = _prune_backups(path, destination, retain_backups=retain_backups)
    return {
        **current, "already_current": False, "applied": True,
        "backup": str(backup), "backup_validation": validation,
        "removed_backups": removed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="football.db")
    parser.add_argument("--backup-dir", default=None)
    parser.add_argument("--retain-backups", type=int, default=2)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    result = apply_migration(
        args.db, backup_dir=args.backup_dir, retain_backups=args.retain_backups,
    ) if args.apply else plan_migration(args.db)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
