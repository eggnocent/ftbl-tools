"""Versioned migration for Phase-4 domestic-cup policy evidence and rollout."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from sqlalchemy import create_engine, inspect, text

from backend.models.database import (
    DomesticCupEvidenceRun,
    DomesticCupPolicyDecisionRow,
    DomesticCupPolicyResult,
    DomesticCupRolloutEvent,
    SchemaMigration,
)
from backend.tools.migrate_domestic_cup_match_state import (
    _prune_backups,
    _validate_backup,
)


MIGRATION_VERSION = "20260826_003"
MIGRATION_NAME = "domestic_cup_policy_rollout"
# Migration 003 is an immutable historical schema artifact.  Its manifest and
# seed identities must not drift when the runtime policy advances to v2.
SCHEMA_POLICY_VERSION = "domestic_cup_policy_v1"
SCHEMA_POLICY_CHECKSUM = (
    "2ef8f0be740541231f1fbb5ea9494b25807381895667d0c0de97e132fbecf322"
)
_MODELS = (
    DomesticCupPolicyDecisionRow,
    DomesticCupPolicyResult,
    DomesticCupEvidenceRun,
    DomesticCupRolloutEvent,
)
_COMPONENTS = ("strength", "match_state", "joint")
_TRIGGERS = tuple(
    (
        f"trg_{model.__tablename__}_no_{action.casefold()}",
        model.__tablename__,
        action,
    )
    for model in _MODELS
    for action in ("UPDATE", "DELETE")
)
_MANIFEST = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "policy_version": SCHEMA_POLICY_VERSION,
    "policy_checksum": SCHEMA_POLICY_CHECKSUM,
    "tables": {
        model.__tablename__: (
            {
                "columns": [
                    "id", "decision_id", "prediction_id", "match_id",
                    "competition_key", "season_key", "kickoff_at", "captured_at",
                    "is_pre_kickoff", "policy_version", "policy_checksum",
                    "status", "effective_arm", "input_scope_json",
                    "match_state_json", "configured_authority_json",
                    "assignment_json", "candidate_lambdas_json",
                    "candidate_probabilities_json", "legacy_published_lambda_json",
                    "published_lambda_json", "published_probabilities_json",
                    "applied_components_json", "artifact_versions_json",
                    "reason_codes_json", "production_effect",
                    "used_for_final_prediction", "created_at",
                ],
                "indexes": [
                    "ix_domestic_cup_policy_decision_comp_season",
                    "ix_domestic_cup_policy_decisions_captured_at",
                    "ix_domestic_cup_policy_decisions_competition_key",
                    "ix_domestic_cup_policy_decisions_decision_id",
                    "ix_domestic_cup_policy_decisions_effective_arm",
                    "ix_domestic_cup_policy_decisions_match_id",
                    "ix_domestic_cup_policy_decisions_prediction_id",
                    "ix_domestic_cup_policy_decisions_season_key",
                    "ix_domestic_cup_policy_decisions_status",
                ],
                "constraints": [
                    "ck_domestic_cup_policy_decision_arm",
                    "ck_domestic_cup_policy_decision_effect",
                ],
            }
            if model is DomesticCupPolicyDecisionRow else
            {
                "columns": [column.name for column in model.__table__.columns],
                "indexes": sorted(
                    index.name for index in model.__table__.indexes if index.name
                ),
                "constraints": sorted(
                    constraint.name for constraint in model.__table__.constraints
                    if constraint.name
                ),
            }
        )
        for model in _MODELS
    },
    "triggers": [name for name, _, _ in _TRIGGERS],
    "seed_components": list(_COMPONENTS),
}
MIGRATION_CHECKSUM = hashlib.sha256(
    json.dumps(_MANIFEST, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


def _tables(connection) -> set[str]:
    return set(inspect(connection).get_table_names())


def _triggers(connection) -> set[str]:
    return {
        str(row.name)
        for row in connection.execute(text(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        )).all()
    }


def _seed_event_id(component: str) -> str:
    return hashlib.sha256(
        f"{SCHEMA_POLICY_VERSION}:seed:{component}".encode()
    ).hexdigest()


def _backup_database(path: Path, backup_dir: Path) -> tuple[Path, dict[str, Any]]:
    """Create a policy-version-labelled online SQLite backup."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"{path.stem}.{MIGRATION_VERSION}.{int(time.time())}.bak"
    source = sqlite3.connect(path)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    return target, _validate_backup(path, target)


def _seeded_components(connection) -> set[str]:
    if "domestic_cup_rollout_events" not in _tables(connection):
        return set()
    return {
        str(row.component)
        for row in connection.execute(text(
            "SELECT component FROM domestic_cup_rollout_events "
            "WHERE event_id IN (:strength, :match_state, :joint)"
        ), {
            "strength": _seed_event_id("strength"),
            "match_state": _seed_event_id("match_state"),
            "joint": _seed_event_id("joint"),
        }).all()
    }


def _audit(connection) -> dict[str, Any]:
    tables = _tables(connection)
    missing_columns: dict[str, list[str]] = {}
    for table, spec in _MANIFEST["tables"].items():
        actual = (
            {column["name"] for column in inspect(connection).get_columns(table)}
            if table in tables else set()
        )
        missing_columns[table] = sorted(set(spec["columns"]) - actual)
    return {
        "matches_table_present": "matches" in tables,
        "tables_present": {
            table: table in tables for table in _MANIFEST["tables"]
        },
        "missing_columns": missing_columns,
        "missing_triggers": sorted(set(_MANIFEST["triggers"]) - _triggers(connection)),
        "missing_seed_components": sorted(
            set(_COMPONENTS) - _seeded_components(connection)
        ),
    }


def _ledger_row(connection) -> tuple[str, str] | None:
    if "schema_migrations" not in _tables(connection):
        return None
    row = connection.execute(text(
        "SELECT name, checksum FROM schema_migrations WHERE version = :version"
    ), {"version": MIGRATION_VERSION}).first()
    return (str(row.name), str(row.checksum)) if row else None


def plan_migration(database: str | Path) -> dict[str, Any]:
    path = Path(database).expanduser().resolve()
    if not path.exists():
        return {
            "database": str(path),
            "database_exists": False,
            "pending": True,
            "would_change": True,
        }
    engine = create_engine(f"sqlite:///{path}")
    with engine.connect() as connection:
        audit = _audit(connection)
        ledger = _ledger_row(connection)
        if ledger and ledger[1] != MIGRATION_CHECKSUM:
            raise RuntimeError(
                f"migration checksum mismatch for {MIGRATION_VERSION}: "
                f"{ledger[1]} != {MIGRATION_CHECKSUM}"
            )
        for table, missing in audit["missing_columns"].items():
            if audit["tables_present"][table] and missing:
                raise RuntimeError(
                    f"incompatible {table} table; missing columns: {', '.join(missing)}"
                )
        if ledger and (
            audit["missing_triggers"] or audit["missing_seed_components"]
        ):
            raise RuntimeError(f"current migration ledger has incomplete schema: {audit}")
        pending = ledger is None
        return {
            "database": str(path),
            "database_exists": True,
            "pending": pending,
            "would_change": pending,
            "migration_version": MIGRATION_VERSION,
            "migration_checksum": MIGRATION_CHECKSUM,
            "audit": audit,
        }


def _create_append_only_triggers(connection) -> None:
    for name, table, action in _TRIGGERS:
        connection.execute(text(f"""
            CREATE TRIGGER IF NOT EXISTS {name}
            BEFORE {action} ON {table}
            BEGIN
                SELECT RAISE(ABORT, '{table} is append-only');
            END
        """))


def _seed_shadow_authority(connection) -> None:
    for component in _COMPONENTS:
        connection.execute(DomesticCupRolloutEvent.__table__.insert().prefix_with(
            "OR IGNORE"
        ).values(
            event_id=_seed_event_id(component),
            component=component,
            previous_state=None,
            target_state="SHADOW",
            canary_percent=0.0,
            evidence_run_id=None,
            evidence_checksum=None,
            policy_checksum=SCHEMA_POLICY_CHECKSUM,
            artifact_versions_json={},
            operator_reason="Phase 4 safe default: insufficient forward evidence",
            actor="migration",
            automatic=False,
            created_at=datetime.utcnow(),
        ))


def apply_migration(
    database: str | Path,
    *,
    backup_dir: str | Path | None = None,
    retain_backups: int = 2,
) -> dict[str, Any]:
    path = Path(database).expanduser().resolve()
    plan = plan_migration(path)
    if not path.exists() or not plan.get("audit", {}).get("matches_table_present"):
        raise RuntimeError("matches table missing; initialize the application schema first")
    if not plan["pending"]:
        return {
            **plan,
            "already_current": True,
            "backup": None,
            "backup_validation": None,
            "removed_backups": [],
            "applied": False,
        }
    destination = (
        Path(backup_dir).expanduser().resolve()
        if backup_dir else path.parent / ".backups"
    )
    backup, backup_validation = _backup_database(path, destination)
    engine = create_engine(f"sqlite:///{path}")
    started = time.monotonic()
    with engine.begin() as connection:
        SchemaMigration.__table__.create(bind=connection, checkfirst=True)
        for model in _MODELS:
            model.__table__.create(bind=connection, checkfirst=True)
        _create_append_only_triggers(connection)
        _seed_shadow_authority(connection)
        audit = _audit(connection)
        if (
            any(audit["missing_columns"].values())
            or audit["missing_triggers"]
            or audit["missing_seed_components"]
        ):
            raise RuntimeError(f"domestic-cup policy schema incomplete: {audit}")
        connection.execute(SchemaMigration.__table__.insert().values(
            version=MIGRATION_VERSION,
            name=MIGRATION_NAME,
            checksum=MIGRATION_CHECKSUM,
            execution_ms=int((time.monotonic() - started) * 1000),
            details_json={
                "manifest": _MANIFEST,
                "audit": audit,
                "backup_validation": backup_validation,
            },
        ))
    current = plan_migration(path)
    if current["pending"]:
        raise RuntimeError(f"post-migration validation failed: {current}")
    removed = _prune_backups(
        path, destination, retain_backups=retain_backups,
    )
    return {
        **current,
        "already_current": False,
        "backup": str(backup),
        "backup_validation": backup_validation,
        "removed_backups": removed,
        "retained_backup_count": retain_backups,
        "applied": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="football.db")
    parser.add_argument("--backup-dir", default=None)
    parser.add_argument("--retain-backups", type=int, default=2)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    result = (
        apply_migration(
            args.db,
            backup_dir=args.backup_dir,
            retain_backups=args.retain_backups,
        )
        if args.apply else plan_migration(args.db)
    )
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
