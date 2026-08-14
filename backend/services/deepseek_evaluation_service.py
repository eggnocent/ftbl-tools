"""Persistence and manual-control boundary for the Case 5 treatment framework.

No method in this module changes a model score.  A caller can read
``resolve_policy_effect`` to fail closed to Python-only; changing rollout state
is deliberately an explicit, append-only, actor-attributed operation.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Mapping

from backend.core.eval.deepseek_case5 import (
    DEPLOYMENT_DECISIONS, SCIENTIFIC_EVALUATION_STATUSES, TREATMENT_STATES,
    Case5GovernanceConfig, canonical_treatment, policy_effect,
    scientific_report_hash, treatment_has_drift, treatment_material_identity,
)
from backend.core.deepseek_compliance import startup_validation
from backend.models.database import EvaluationTreatment, TreatmentPromotionDecision


_ALLOWED_MANUAL_TRANSITIONS = {
    "SHADOW": {"ELIGIBLE_FOR_REVIEW"},
    "ELIGIBLE_FOR_REVIEW": {"CANARY_APPROVED", "SHADOW"},
    "CANARY_APPROVED": {"CANARY", "SHADOW"},
    "CANARY": {"FULL_APPROVED", "SHADOW"},
    "FULL_APPROVED": {"FULL", "SHADOW"},
    "FULL": {"SHADOW"},
    "REVALIDATION_REQUIRED": {"SHADOW"},
}


def register_treatment(db, identity: Mapping[str, Any]) -> EvaluationTreatment:
    """Register an exact immutable treatment; a new identity always starts SHADOW."""
    treatment_material_identity(identity)
    expected = canonical_treatment(**treatment_material_identity(identity), created_at=identity.get("created_at"))
    if identity.get("treatment_id") and identity["treatment_id"] != expected["treatment_id"]:
        raise ValueError("TREATMENT_ID_DOES_NOT_MATCH_MATERIAL_IDENTITY")
    existing = db.query(EvaluationTreatment).filter_by(treatment_id=expected["treatment_id"]).one_or_none()
    if existing:
        if treatment_has_drift(existing.identity_json, expected):
            raise ValueError("TREATMENT_ID_COLLISION_WITH_MATERIAL_DRIFT")
        return existing
    row = EvaluationTreatment(treatment_id=expected["treatment_id"], identity_json=expected,
                              state="SHADOW", approved_treatment_id=None, kill_switch_active=False,
                              scientific_evaluation_status=None, promotion_decision="NO_CHANGE",
                              canary_assignment_json=None)
    db.add(row)
    db.flush()
    _append_event(db, row, event_type="REGISTRATION", decision="SHADOW", actor="system",
                  manual_approval=False, reason="New material identity; default remains SHADOW")
    return row


def _append_event(db, treatment: EvaluationTreatment, *, event_type: str, decision: str,
                  actor: str | None, manual_approval: bool, reason: str | None,
                  evaluation_window: Mapping[str, Any] | None = None, sample_count: int | None = None,
                  metrics_snapshot: Mapping[str, Any] | None = None, threshold_config_version: str | None = None,
                  governance_policy_version: str | None = None,
                  scientific_evaluation_status: str | None = None,
                  promotion_decision: str | None = None,
                  previous_state: str | None = None, new_state: str | None = None,
                  operator_override: bool = False,
                  hard_blocker_check: Mapping[str, Any] | None = None,
                  acknowledgement: Mapping[str, Any] | None = None,
                  metrics_snapshot_hash: str | None = None,
                  risk_label: str | None = None) -> None:
    db.add(TreatmentPromotionDecision(
        treatment_id=treatment.treatment_id, event_type=event_type, decision=decision,
        evaluation_window_json=dict(evaluation_window or {}), sample_count=sample_count,
        metrics_snapshot_json=dict(metrics_snapshot or {}), threshold_config_version=threshold_config_version,
        governance_policy_version=governance_policy_version,
        scientific_evaluation_status=scientific_evaluation_status,
        promotion_decision=promotion_decision, previous_state=previous_state,
        new_state=new_state, operator_override=operator_override,
        hard_blocker_check_json=dict(hard_blocker_check or {}),
        acknowledgement_json=dict(acknowledgement or {}),
        metrics_snapshot_hash=metrics_snapshot_hash, risk_label=risk_label,
        actor=actor, manual_approval=manual_approval, reason=reason,
    ))


def record_evaluation(db, treatment: EvaluationTreatment, *, gate: Mapping[str, Any], report: Mapping[str, Any],
                      actor: str = "evaluator") -> None:
    """Persist evidence only; it is intentionally incapable of promotion."""
    scientific_status = str(gate.get("scientific_evaluation_status") or gate["decision"])
    treatment.scientific_evaluation_status = scientific_status
    if getattr(treatment, "promotion_decision", None) is None:
        treatment.promotion_decision = "NO_CHANGE"
    _append_event(
        db, treatment, event_type="EVALUATION", decision=scientific_status, actor=actor,
        manual_approval=False, reason="Automated evaluation recorded; no state transition performed.",
        evaluation_window=report.get("evaluation_window") or {},
        sample_count=int(report.get("predictive", {}).get("n") or 0),
        metrics_snapshot={"predictive": report.get("predictive"), "economic": report.get("economic"),
                          "operational": report.get("operational"), "gate": dict(gate)},
        threshold_config_version=str(gate.get("threshold_config_version") or ""),
        governance_policy_version=str(gate.get("governance_policy_version") or ""),
        scientific_evaluation_status=scientific_status,
        promotion_decision="NO_CHANGE", previous_state=treatment.state, new_state=treatment.state,
        hard_blocker_check={"status": gate.get("governance_status"),
                            "blockers": gate.get("non_overridable_blockers") or []},
        metrics_snapshot_hash=scientific_report_hash(report),
    )


_HASH = re.compile(r"^[0-9a-fA-F]{64}$")
_INSUFFICIENT_EVIDENCE_RISK_LABEL = "EARLY_PROMOTION_WITH_INSUFFICIENT_EVIDENCE"
_ADVISORY_SCIENTIFIC_RISK_LABEL = "OPERATOR_CANARY_WITH_ADVISORY_SCIENTIFIC_RISK"
_FULL_OVERRIDE_RISK_LABEL = "OPERATOR_FULL_OVERRIDE_WITH_UNSETTLED_FORWARD_EVIDENCE"


def _compliance_allows(result: Mapping[str, Any] | None) -> bool:
    return bool(result and result.get("deepseek_policy_effect_allowed") is True
                and result.get("real_money_execution") is not True)


def _required_early_risks(gate: Mapping[str, Any]) -> set[str]:
    required: set[str] = set()
    insufficient = set(gate.get("insufficient_evidence") or [])
    if insufficient & {"INSUFFICIENT_SAMPLE", "INSUFFICIENT_ECONOMIC_SAMPLE",
                       "INSUFFICIENT_PRIMARY_SEGMENT_SAMPLE"}:
        required.add("SMALL_SAMPLE")
    if insufficient:
        required.update({"HIGH_UNCERTAINTY", "NO_PROVEN_INCREMENTAL_VALUE"})
    if gate.get("scientific_evaluation_status") == "FAIL":
        required.add("MATERIAL_PERFORMANCE_RISK")
    if gate.get("manual_review_flags"):
        required.add("OPERATIONAL_RELIABILITY_RISK")
    return required


def approve_early_canary(db, treatment: EvaluationTreatment, *, report: Mapping[str, Any],
                         gate: Mapping[str, Any], acknowledgement: Mapping[str, Any],
                         compliance_result: Mapping[str, Any] | None = None) -> EvaluationTreatment:
    """Approve only a bounded canary through a structured, append-only override.

    This operation never changes the scientific conclusion and never activates
    the canary.  A second explicit transition from ``CANARY_APPROVED`` to
    ``CANARY`` remains necessary.
    """
    if treatment.state != "SHADOW":
        raise ValueError(f"INVALID_MANUAL_TRANSITION:{treatment.state}->CANARY_APPROVED")
    if bool(getattr(treatment, "kill_switch_active", False)):
        raise ValueError("NON_OVERRIDABLE_GATE_BLOCKED:KILL_SWITCH_ACTIVE")
    report_hash = scientific_report_hash(report)
    if gate.get("scientific_report_hash") != report_hash:
        raise ValueError("NON_OVERRIDABLE_GATE_BLOCKED:CORRUPTED_EVALUATION_DATA")
    blockers = sorted(set(str(value) for value in gate.get("non_overridable_blockers") or []))
    if blockers or not gate.get("operator_override_allowed"):
        raise ValueError("NON_OVERRIDABLE_GATE_BLOCKED:" + ",".join(blockers or ["OVERRIDE_NOT_ALLOWED"]))
    compliance_result = compliance_result if compliance_result is not None else startup_validation()
    if not _compliance_allows(compliance_result):
        statuses = ",".join(str(value) for value in compliance_result.get("statuses", []))
        raise ValueError("COMPLIANCE_GATE_BLOCKED:" + (statuses or "UNKNOWN"))

    identity = report.get("treatment") or {}
    if identity.get("treatment_id") != treatment.treatment_id or treatment_has_drift(treatment.identity_json, identity):
        raise ValueError("TREATMENT_IDENTITY_MISMATCH")
    scientific_status = str(gate.get("scientific_evaluation_status") or gate.get("decision") or "")
    if scientific_status not in SCIENTIFIC_EVALUATION_STATUSES or scientific_status == "PASS":
        raise ValueError("EARLY_OVERRIDE_REQUIRES_NON_PASS_SCIENTIFIC_STATUS")

    ack = dict(acknowledgement)
    settled_n = int(report.get("predictive", {}).get("n") or 0)
    recommended = int((gate.get("recommended_scientific_thresholds") or {}).get("min_settled_overall") or 0)
    expected = {
        "decision_type": "OPERATOR_EARLY_CANARY_APPROVED",
        "treatment_id": treatment.treatment_id,
        "scientific_status": scientific_status,
        "settled_n": settled_n,
        "recommended_minimum_n": recommended,
        "threshold_config_version": str(gate.get("threshold_config_version") or ""),
        "scientific_report_hash": report_hash,
    }
    mismatched = [key for key, value in expected.items() if ack.get(key) != value]
    required_risks = _required_early_risks(gate)
    acknowledged = {str(value) for value in ack.get("acknowledged_items") or []}
    approved_at = str(ack.get("approved_at") or "")
    try:
        datetime.fromisoformat(approved_at.replace("Z", "+00:00"))
    except ValueError:
        mismatched.append("approved_at")
    if (ack.get("risk_acknowledged") is not True or not str(ack.get("approved_by") or "").strip()
            or not _HASH.fullmatch(str(ack.get("notes_hash") or ""))
            or not required_risks.issubset(acknowledged)):
        mismatched.append("risk_acknowledgement")
    if mismatched:
        raise ValueError("OPERATOR_RISK_ACKNOWLEDGEMENT_INCOMPLETE:" + ",".join(sorted(set(mismatched))))

    previous_state = treatment.state
    risk_label = (_INSUFFICIENT_EVIDENCE_RISK_LABEL
                  if scientific_status == "INSUFFICIENT_EVIDENCE"
                  else _ADVISORY_SCIENTIFIC_RISK_LABEL)
    treatment.state = "CANARY_APPROVED"
    treatment.approved_treatment_id = treatment.treatment_id
    treatment.state_reason = "Explicit operator early-canary approval; scientific status unchanged"
    treatment.scientific_evaluation_status = scientific_status
    treatment.promotion_decision = "OPERATOR_EARLY_CANARY_APPROVED"
    treatment.early_promotion_risk_label = risk_label
    treatment.governance_policy_version = str(gate.get("governance_policy_version") or "")
    treatment.canary_assignment_json = dict(gate.get("early_canary") or {})
    _append_event(
        db, treatment, event_type="OPERATOR_OVERRIDE",
        decision="OPERATOR_EARLY_CANARY_APPROVED", actor=str(ack["approved_by"]),
        manual_approval=True, reason="Structured early-canary risk acknowledgement",
        sample_count=settled_n,
        metrics_snapshot={"predictive": report.get("predictive"), "economic": report.get("economic"),
                          "operational": report.get("operational"), "gate": dict(gate)},
        threshold_config_version=str(gate.get("threshold_config_version") or ""),
        governance_policy_version=str(gate.get("governance_policy_version") or ""),
        scientific_evaluation_status=scientific_status,
        promotion_decision="OPERATOR_EARLY_CANARY_APPROVED",
        previous_state=previous_state, new_state=treatment.state,
        operator_override=True,
        hard_blocker_check={"status": "PASS", "blockers": []},
        acknowledgement=ack, metrics_snapshot_hash=expected["scientific_report_hash"],
        risk_label=risk_label,
    )
    return treatment


def approve_manual_full_override(
    db,
    treatment: EvaluationTreatment,
    *,
    report: Mapping[str, Any],
    gate: Mapping[str, Any],
    acknowledgement: Mapping[str, Any],
    compliance_result: Mapping[str, Any] | None = None,
    reason: str,
) -> EvaluationTreatment:
    """Approve FULL despite insufficient forward evidence, never hard blockers.

    This is intentionally narrower than deleting the scientific gate: the
    scientific conclusion remains immutable, while the operator's acceptance
    of that uncertainty is captured in the append-only promotion ledger.
    Runtime identity, compliance, kill-switch, and PIT/integrity blockers are
    still enforced independently when a prediction is made.
    """
    if treatment.state != "CANARY":
        raise ValueError(f"INVALID_MANUAL_TRANSITION:{treatment.state}->FULL_APPROVED")
    if not reason.strip():
        raise ValueError("MANUAL_FULL_OVERRIDE_REASON_REQUIRED")
    if bool(getattr(treatment, "kill_switch_active", False)):
        raise ValueError("NON_OVERRIDABLE_GATE_BLOCKED:KILL_SWITCH_ACTIVE")

    report_hash = scientific_report_hash(report)
    if gate.get("scientific_report_hash") != report_hash:
        raise ValueError("NON_OVERRIDABLE_GATE_BLOCKED:CORRUPTED_EVALUATION_DATA")
    blockers = sorted(set(str(value) for value in gate.get("non_overridable_blockers") or []))
    if blockers:
        raise ValueError("NON_OVERRIDABLE_GATE_BLOCKED:" + ",".join(blockers))

    compliance_result = compliance_result if compliance_result is not None else startup_validation()
    if not _compliance_allows(compliance_result):
        statuses = ",".join(str(value) for value in compliance_result.get("statuses", []))
        raise ValueError("COMPLIANCE_GATE_BLOCKED:" + (statuses or "UNKNOWN"))

    identity = report.get("treatment") or {}
    if identity.get("treatment_id") != treatment.treatment_id or treatment_has_drift(treatment.identity_json, identity):
        raise ValueError("TREATMENT_IDENTITY_MISMATCH")
    scientific_status = str(gate.get("scientific_evaluation_status") or gate.get("decision") or "")
    if scientific_status not in SCIENTIFIC_EVALUATION_STATUSES or scientific_status == "PASS":
        raise ValueError("MANUAL_FULL_OVERRIDE_REQUIRES_NON_PASS_SCIENTIFIC_STATUS")

    ack = dict(acknowledgement)
    expected = {
        "decision_type": "OPERATOR_MANUAL_FULL_OVERRIDE",
        "treatment_id": treatment.treatment_id,
        "scientific_status": scientific_status,
        "scientific_report_hash": report_hash,
        "threshold_config_version": str(gate.get("threshold_config_version") or ""),
    }
    mismatched = [key for key, value in expected.items() if ack.get(key) != value]
    try:
        datetime.fromisoformat(str(ack.get("approved_at") or "").replace("Z", "+00:00"))
    except ValueError:
        mismatched.append("approved_at")
    acknowledged = {str(value) for value in ack.get("acknowledged_items") or []}
    required_risks = {
        "FORWARD_EVIDENCE_BYPASSED",
        "HIGH_UNCERTAINTY",
        "NO_PROVEN_INCREMENTAL_VALUE",
    }
    if (
        ack.get("risk_acknowledged") is not True
        or not str(ack.get("approved_by") or "").strip()
        or not _HASH.fullmatch(str(ack.get("notes_hash") or ""))
        or not required_risks.issubset(acknowledged)
    ):
        mismatched.append("risk_acknowledgement")
    if mismatched:
        raise ValueError("OPERATOR_RISK_ACKNOWLEDGEMENT_INCOMPLETE:" + ",".join(sorted(set(mismatched))))

    previous_state = treatment.state
    treatment.state = "FULL_APPROVED"
    treatment.approved_treatment_id = treatment.treatment_id
    treatment.state_reason = reason
    treatment.scientific_evaluation_status = scientific_status
    treatment.promotion_decision = "OPERATOR_MANUAL_FULL_OVERRIDE"
    treatment.early_promotion_risk_label = _FULL_OVERRIDE_RISK_LABEL
    treatment.governance_policy_version = str(gate.get("governance_policy_version") or "")
    _append_event(
        db, treatment, event_type="OPERATOR_OVERRIDE",
        decision="OPERATOR_MANUAL_FULL_OVERRIDE", actor=str(ack["approved_by"]),
        manual_approval=True, reason=reason,
        sample_count=int(report.get("predictive", {}).get("n") or 0),
        metrics_snapshot={"predictive": report.get("predictive"), "economic": report.get("economic"),
                          "operational": report.get("operational"), "gate": dict(gate)},
        threshold_config_version=str(gate.get("threshold_config_version") or ""),
        governance_policy_version=str(gate.get("governance_policy_version") or ""),
        scientific_evaluation_status=scientific_status,
        promotion_decision="OPERATOR_MANUAL_FULL_OVERRIDE",
        previous_state=previous_state, new_state="FULL_APPROVED",
        operator_override=True,
        hard_blocker_check={"status": "PASS", "blockers": []},
        acknowledgement=ack, metrics_snapshot_hash=report_hash,
        risk_label=_FULL_OVERRIDE_RISK_LABEL,
    )
    return treatment


def manual_transition(db, treatment: EvaluationTreatment, *, target_state: str, actor: str,
                      reason: str, gate_decision: str | None = None,
                      scientific_status: str | None = None,
                      compliance_result: Mapping[str, Any] | None = None,
                      governance: Case5GovernanceConfig | None = None,
                      gate: Mapping[str, Any] | None = None) -> EvaluationTreatment:
    """Human-only state transition; PASS evidence does not transition by itself."""
    if not actor or not reason:
        raise ValueError("MANUAL_ACTOR_AND_REASON_REQUIRED")
    if target_state not in TREATMENT_STATES or target_state not in _ALLOWED_MANUAL_TRANSITIONS.get(treatment.state, set()):
        raise ValueError(f"INVALID_MANUAL_TRANSITION:{treatment.state}->{target_state}")
    if target_state == "FULL_APPROVED":
        if gate is None:
            raise ValueError("FULL_GATE_SNAPSHOT_REQUIRED")
        blockers = list(gate.get("non_overridable_blockers") or [])
        if blockers:
            raise ValueError("NON_OVERRIDABLE_GATE_BLOCKED:" + ",".join(str(value) for value in blockers))
        scientific_status = str(gate.get("scientific_evaluation_status") or gate.get("decision") or "")
    else:
        scientific_status = scientific_status or gate_decision
    governance = governance or Case5GovernanceConfig.from_env()
    if target_state == "CANARY_APPROVED" and scientific_status != "PASS":
        raise ValueError("PASS_EVIDENCE_REQUIRED_FOR_APPROVAL")
    if target_state == "FULL_APPROVED" and governance.full_requires_scientific_pass and scientific_status != "PASS":
        raise ValueError("PASS_EVIDENCE_REQUIRED_FOR_FULL_APPROVAL")
    if target_state in {"CANARY_APPROVED", "CANARY", "FULL_APPROVED", "FULL"}:
        if bool(getattr(treatment, "kill_switch_active", False)):
            raise ValueError("KILL_SWITCH_ACTIVE")
        compliance_result = compliance_result if compliance_result is not None else startup_validation()
        if not _compliance_allows(compliance_result):
            statuses = ",".join(str(value) for value in compliance_result.get("statuses", []))
            raise ValueError("COMPLIANCE_GATE_BLOCKED:" + (statuses or "UNKNOWN"))
    if target_state == "FULL_APPROVED" and treatment.state != "CANARY":
        raise ValueError("CANARY_HISTORY_REQUIRED_FOR_FULL_APPROVAL")
    previous_state = treatment.state
    treatment.state = target_state
    treatment.state_reason = reason
    # Approval binds to the exact treatment that was reviewed.  A later drift
    # cannot inherit the approval because its treatment_id changes.
    if target_state in {"CANARY_APPROVED", "FULL_APPROVED"}:
        treatment.approved_treatment_id = treatment.treatment_id
    current_decision = getattr(treatment, "promotion_decision", None) or "NO_CHANGE"
    if target_state == "CANARY_APPROVED":
        current_decision = "CANARY_APPROVED"
    elif target_state == "FULL_APPROVED":
        current_decision = "FULL_APPROVED"
    elif target_state == "SHADOW":
        current_decision = "REJECTED"
        treatment.approved_treatment_id = None
    if current_decision not in DEPLOYMENT_DECISIONS:
        raise ValueError("INVALID_PROMOTION_DECISION")
    treatment.promotion_decision = current_decision
    if scientific_status:
        treatment.scientific_evaluation_status = scientific_status
    treatment.governance_policy_version = governance.policy_version
    _append_event(db, treatment, event_type="TRANSITION", decision=target_state, actor=actor,
                  manual_approval=True, reason=reason,
                  scientific_evaluation_status=getattr(treatment, "scientific_evaluation_status", None),
                  promotion_decision=current_decision, previous_state=previous_state,
                  new_state=target_state, governance_policy_version=governance.policy_version,
                  threshold_config_version=str((gate or {}).get("threshold_config_version") or ""),
                  hard_blocker_check={"status": "PASS", "blockers": []} if gate is not None else None,
                  risk_label=getattr(treatment, "early_promotion_risk_label", None))
    return treatment


def activate_kill_switch(db, treatment: EvaluationTreatment, *, reason: str, actor: str = "operator") -> EvaluationTreatment:
    if not reason:
        raise ValueError("KILL_SWITCH_REASON_REQUIRED")
    treatment.kill_switch_active = True
    treatment.kill_switch_reason = reason
    previous_state = treatment.state
    treatment.state = "SHADOW"
    treatment.state_reason = "KILL_SWITCH:" + reason
    treatment.approved_treatment_id = None
    treatment.promotion_decision = "REVERTED"
    _append_event(db, treatment, event_type="KILL_SWITCH", decision="SHADOW", actor=actor,
                  manual_approval=True, reason=reason,
                  scientific_evaluation_status=getattr(treatment, "scientific_evaluation_status", None),
                  promotion_decision="REVERTED", previous_state=previous_state, new_state="SHADOW",
                  governance_policy_version=getattr(treatment, "governance_policy_version", None),
                  risk_label=getattr(treatment, "early_promotion_risk_label", None))
    return treatment


def revert_for_drift(db, treatment: EvaluationTreatment, observed_identity: Mapping[str, Any], *, reason: str) -> bool:
    """Automatic safety reversion.  It never creates/approves the new treatment."""
    if not treatment_has_drift(treatment.identity_json, observed_identity):
        return False
    previous_state = treatment.state
    treatment.state = "REVALIDATION_REQUIRED"
    treatment.approved_treatment_id = None
    treatment.state_reason = reason
    treatment.promotion_decision = "REVERTED"
    _append_event(db, treatment, event_type="REVERSION", decision="REVALIDATION_REQUIRED", actor="system",
                  manual_approval=False, reason=reason,
                  scientific_evaluation_status=getattr(treatment, "scientific_evaluation_status", None),
                  promotion_decision="REVERTED", previous_state=previous_state,
                  new_state="REVALIDATION_REQUIRED",
                  governance_policy_version=getattr(treatment, "governance_policy_version", None),
                  risk_label=getattr(treatment, "early_promotion_risk_label", None))
    return True


def resolve_policy_effect(treatment: EvaluationTreatment | None, observed_identity: Mapping[str, Any]) -> dict[str, Any]:
    """Runtime-safe resolver: unknown state and drift are Python-only by default."""
    observed_id = str(observed_identity.get("treatment_id") or "")
    if treatment is None:
        return {"policy_effect": "PYTHON_ONLY", "reason": "UNREGISTERED_TREATMENT", "treatment_id": observed_id}
    if treatment_has_drift(treatment.identity_json, observed_identity):
        return {"policy_effect": "PYTHON_ONLY", "reason": "TREATMENT_REVALIDATION_REQUIRED", "treatment_id": observed_id}
    result = policy_effect(state=treatment.state, kill_switch_active=bool(treatment.kill_switch_active),
                           treatment_id=observed_id, approved_treatment_id=treatment.approved_treatment_id)
    return {
        **result,
        "scientific_evaluation_status": getattr(treatment, "scientific_evaluation_status", None),
        "promotion_decision": getattr(treatment, "promotion_decision", None) or "NO_CHANGE",
        "risk_label": getattr(treatment, "early_promotion_risk_label", None),
        "canary_assignment": getattr(treatment, "canary_assignment_json", None),
    }
