"""Explicit audited FULL override for an exact production DeepSeek treatment.

This is deliberately not an automatic promotion path.  It bypasses only the
forward-sample requirement after an operator acknowledges the risk. Runtime
identity, compliance, kill-switch, and PIT/integrity blockers remain mandatory.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from backend.models.database import EvaluationTreatment, SessionLocal, init_db
from backend.services.deepseek_evaluation_service import (
    approve_manual_full_override,
    manual_transition,
)
from backend.tools.activate_production_early_canary import validate


def apply(*, operator: str, reason: str) -> dict:
    if not operator.strip():
        raise ValueError("OPERATOR_IDENTITY_REQUIRED")
    if not reason.strip():
        raise ValueError("MANUAL_FULL_OVERRIDE_REASON_REQUIRED")
    init_db()
    db = SessionLocal()
    try:
        check = validate(db)
        if check["hard_blockers"]:
            raise ValueError("NON_OVERRIDABLE_GATE_BLOCKED:" + ",".join(check["hard_blockers"]))
        treatment_id = check["treatment_id"]
        treatment = db.query(EvaluationTreatment).filter_by(treatment_id=treatment_id).one_or_none()
        if treatment is None:
            raise ValueError("UNREGISTERED_TREATMENT")
        report = check["scientific_report"]
        gate = report["promotion_gate"]
        acknowledgement = {
            "decision_type": "OPERATOR_MANUAL_FULL_OVERRIDE",
            "treatment_id": treatment_id,
            "scientific_status": gate["scientific_evaluation_status"],
            "risk_acknowledged": True,
            "acknowledged_items": [
                "FORWARD_EVIDENCE_BYPASSED",
                "HIGH_UNCERTAINTY",
                "NO_PROVEN_INCREMENTAL_VALUE",
            ],
            "approved_by": operator,
            "approved_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "notes_hash": hashlib.sha256(reason.encode("utf-8")).hexdigest(),
            "scientific_report_hash": gate["scientific_report_hash"],
            "threshold_config_version": gate["threshold_config_version"],
        }
        approve_manual_full_override(
            db,
            treatment,
            report=report,
            gate=gate,
            acknowledgement=acknowledgement,
            compliance_result=check["compliance"],
            reason=reason,
        )
        manual_transition(
            db,
            treatment,
            target_state="FULL",
            actor=operator,
            reason=reason,
            scientific_status=treatment.scientific_evaluation_status,
            compliance_result=check["compliance"],
        )
        db.commit()
        return {
            "status": "FULL_ACTIVE_MANUAL_OVERRIDE",
            "treatment_id": treatment.treatment_id,
            "state": treatment.state,
            "promotion_decision": treatment.promotion_decision,
            "scientific_evaluation_status": treatment.scientific_evaluation_status,
            "risk_label": treatment.early_promotion_risk_label,
            "real_money_execution": False,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Explicit audited DeepSeek FULL override")
    parser.add_argument("--apply", action="store_true", help="perform the state transition")
    parser.add_argument("--operator", help="operator identity recorded in the append-only ledger")
    parser.add_argument("--reason", help="operator's reason; hashed into acknowledgement")
    parser.add_argument(
        "--acknowledge-forward-evidence-bypass",
        action="store_true",
        help="required with --apply; confirms that forward evidence remains insufficient",
    )
    args = parser.parse_args()
    if args.apply:
        if not args.acknowledge_forward_evidence_bypass:
            raise SystemExit("--acknowledge-forward-evidence-bypass is required with --apply")
        result = apply(operator=args.operator or "", reason=args.reason or "")
    else:
        init_db()
        db = SessionLocal()
        try:
            result = validate(db)
            result["manual_full_override"] = {
                "available": not bool(result["hard_blockers"]),
                "requires": [
                    "exact runtime fingerprint", "compliance", "inactive kill switch",
                    "operator acknowledgement", "explicit --apply",
                ],
            }
        finally:
            db.close()
    print(json.dumps(result, indent=2, default=str))
