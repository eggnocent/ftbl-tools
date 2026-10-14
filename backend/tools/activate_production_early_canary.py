"""Explicit operator activation for one frozen production early-canary treatment.

Default is read-only validation.  ``--apply`` is intentionally separate and
still cannot activate FULL or create any execution capability.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

# Provider identity is resolved at import time, so load runtime configuration
# before importing the application modules below.
load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from backend.core.deepseek_compliance import startup_validation
from backend.core.llm_bounded_influence import validate_runtime_identity
from backend.core.production_early_canary import load_production_canary_config
from backend.models.database import (
    EvaluationTreatment,
    LLMProviderAttemptAudit,
    SessionLocal,
    init_db,
)
from backend.services.deepseek_evaluation_service import (
    approve_early_canary,
    manual_transition,
    register_treatment,
)
from backend.tools.evaluate_deepseek_treatments import evaluate


def _latest_runtime_identity(db, expected: dict) -> tuple[dict, dict | None]:
    extensions = expected.get("material_extensions") or {}
    requested = extensions.get("requested_model") or expected.get("model")
    # Find the newest response to the configured request, then validate its
    # *returned* model/fingerprint below.  Filtering on ``actual_model`` here
    # used to select an older matching response and could conceal a current
    # provider alias/model drift from the operator preflight.
    attempt = db.query(LLMProviderAttemptAudit).filter(
        LLMProviderAttemptAudit.status == "SUCCESS",
        LLMProviderAttemptAudit.requested_model == requested,
    ).order_by(LLMProviderAttemptAudit.started_at.desc()).first()
    if not attempt:
        return {}, None
    return {
        "provider": expected.get("provider"),
        "requested_model": attempt.requested_model or requested,
        "actual_model": attempt.actual_model,
        "model_fingerprint": attempt.model_fingerprint,
        "prompt_version": expected.get("prompt_version"),
        "schema_version": expected.get("schema_version"),
        "evidence_mode": expected.get("evidence_mode"),
        "odds_mode": expected.get("odds_mode"),
        "thinking_mode": expected.get("thinking_mode"),
        "feature_snapshot_version": expected.get("feature_snapshot_version"),
    }, {
        "attempt_id": attempt.attempt_id,
        "started_at": attempt.started_at.isoformat() if attempt.started_at else None,
        "requested_model": attempt.requested_model,
        "actual_model": attempt.actual_model,
        "model_fingerprint": attempt.model_fingerprint,
        "status": attempt.status,
    }


def validate(db) -> dict:
    config = load_production_canary_config()
    identity = config["treatment"]["identity"]
    compliance = startup_validation()
    runtime_identity, attempt = _latest_runtime_identity(db, identity)
    blockers: list[str] = []
    if not attempt:
        blockers.append("PROVIDER_RUNTIME_IDENTITY_UNVERIFIED")
    else:
        mismatch = validate_runtime_identity(identity, runtime_identity)
        if mismatch:
            blockers.append(mismatch)
        extensions = identity.get("material_extensions") or {}
        if str(runtime_identity.get("requested_model")) != str(extensions.get("requested_model")):
            blockers.append("REQUESTED_MODEL_MISMATCH")
    if not compliance.get("deepseek_policy_effect_allowed") or compliance.get("statuses"):
        blockers.extend(str(value) for value in compliance.get("statuses") or ["COMPLIANCE_SCOPE_NOT_APPROVED"])
    if compliance.get("deployment_scope") != (identity.get("material_extensions") or {}).get("deployment_scope"):
        blockers.append("TREATMENT_RUNTIME_IDENTITY_MISMATCH")
    if compliance.get("execution_capability_status") != "DISABLED" or compliance.get("real_money_execution"):
        blockers.append("EXECUTION_BOUNDARY_VIOLATION")

    treatment = db.query(EvaluationTreatment).filter_by(treatment_id=identity["treatment_id"]).one_or_none()
    if not treatment:
        # A matching live response proves only runtime compatibility.  It does
        # not authorize a fresh treatment identity to influence production.
        blockers.append("TREATMENT_UNREGISTERED")
    if treatment and treatment.kill_switch_active:
        blockers.append("KILL_SWITCH_ACTIVE")
    report = evaluate(identity["treatment_id"]) if treatment else None
    gate = (report or {}).get("promotion_gate") or {}
    blockers.extend(str(value) for value in gate.get("non_overridable_blockers") or [])
    return {
        "status": "PASS" if not blockers else "BLOCKED",
        "treatment_id": identity["treatment_id"],
        "treatment_identity": identity,
        "provider_runtime_attempt": attempt,
        "compliance": compliance,
        "scientific_report": report,
        "hard_blockers": sorted(set(blockers)),
        "full_activation": False,
        "real_money_execution": False,
    }


def apply(*, operator: str) -> dict:
    if not operator.strip():
        raise ValueError("OPERATOR_IDENTITY_REQUIRED")
    init_db()
    db = SessionLocal()
    try:
        config = load_production_canary_config()
        identity = config["treatment"]["identity"]
        treatment = register_treatment(db, identity)
        db.commit()
        check = validate(db)
        if check["hard_blockers"]:
            raise ValueError("NON_OVERRIDABLE_GATE_BLOCKED:" + ",".join(check["hard_blockers"]))
        report = check["scientific_report"]
        gate = report["promotion_gate"]
        if treatment.state == "CANARY":
            return {**check, "status": "ALREADY_ACTIVE", "state": treatment.state}
        if treatment.state != "SHADOW":
            raise ValueError(f"INVALID_ACTIVATION_START_STATE:{treatment.state}")
        scientific_status = str(gate["scientific_evaluation_status"])
        settled_n = int((report.get("predictive") or {}).get("n") or 0)
        recommended = int((gate.get("recommended_scientific_thresholds") or {}).get("min_settled_overall") or 0)
        report_hash = str(gate["scientific_report_hash"])
        acknowledgement = {
            "decision_type": "OPERATOR_EARLY_CANARY_APPROVED",
            "treatment_id": treatment.treatment_id,
            "scientific_status": scientific_status,
            "settled_n": settled_n,
            "recommended_minimum_n": recommended,
            "risk_acknowledged": True,
            "acknowledged_items": [
                "SMALL_SAMPLE", "HIGH_UNCERTAINTY", "NO_PROVEN_INCREMENTAL_VALUE",
            ],
            "approved_by": operator,
            "approved_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "notes_hash": hashlib.sha256(
                b"Operator-approved production early canary; no scientific PASS, FULL, or execution approval."
            ).hexdigest(),
            "threshold_config_version": str(gate["threshold_config_version"]),
            "scientific_report_hash": report_hash,
        }
        compliance = check["compliance"]
        approve_early_canary(
            db, treatment, report=report, gate=gate,
            acknowledgement=acknowledgement, compliance_result=compliance,
        )
        manual_transition(
            db, treatment, target_state="CANARY", actor=operator,
            reason="Explicit activation of approved 5% production early canary",
            scientific_status=scientific_status, compliance_result=compliance,
        )
        db.commit()
        return {
            **check, "status": "ACTIVATED", "state": treatment.state,
            "scientific_evaluation_status": treatment.scientific_evaluation_status,
            "promotion_decision": treatment.promotion_decision,
            "risk_label": treatment.early_promotion_risk_label,
            "approval": acknowledgement,
            "canary_assignment": treatment.canary_assignment_json,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Validate or activate the production early canary")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--operator")
    args = parser.parse_args()
    if args.apply:
        result = apply(operator=args.operator or "")
    else:
        init_db()
        db = SessionLocal()
        try:
            # Read-only validation does not auto-register an unknown treatment.
            result = validate(db)
        finally:
            db.close()
    print(json.dumps(result, indent=2, default=str))
