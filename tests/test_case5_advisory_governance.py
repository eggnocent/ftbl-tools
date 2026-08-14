"""Case 5 keeps science honest while governance may approve a small canary."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from backend.core.eval.deepseek_case5 import (
    Case5GovernanceConfig,
    EvaluationThresholds,
    canonical_treatment,
    promotion_gate,
    scientific_report_hash,
)
from backend.services.deepseek_evaluation_service import (
    activate_kill_switch,
    approve_early_canary,
    approve_manual_full_override,
    manual_transition,
    resolve_policy_effect,
    revert_for_drift,
)


def _identity(**overrides):
    values = dict(
        provider="deepseek", model="deepseek-chat", model_fingerprint="fp-a",
        prompt_version="p1", schema_version="s1", policy_version="policy1",
        evidence_mode="context_only", odds_mode="blinded", thinking_mode=True,
        feature_snapshot_version="features1", market_policy_version="market1",
        created_at="2026-08-01T00:00:00Z",
    )
    values.update(overrides)
    return canonical_treatment(**values)


def _report(*, n=23, folds=0, exclusions=None, hard_blockers=None):
    exclusions = dict(exclusions or {})
    hard_blockers = list(hard_blockers or [])
    return {
        "report_version": "deepseek_case5_v1",
        "treatment": _identity(),
        "integrity": {
            "rows_seen": max(n + sum(exclusions.values()), 1),
            "eligible_rows": n,
            "excluded": exclusions,
            "integrity_violation_count": sum(exclusions.values()),
            "lookahead_violation_count": exclusions.get("LOOKAHEAD_VIOLATION", 0),
            "treatment_contamination": {
                "status": "TREATMENT_CONTAMINATION_DETECTED"
                if "TREATMENT_CONTAMINATION_DETECTED" in exclusions else "VALID",
                "fields": {},
            },
            "non_overridable_blockers": hard_blockers,
        },
        "predictive": {"n": n, "log_loss": .9, "brier": .2, "ece": .03},
        "economic": {
            "n_bets": n,
            "roi": .01,
            "roi_uncertainty": {"sample_count": n, "estimate": .01, "lower_ci": -.2, "upper_ci": .2},
            "clv": {"status": "UNAVAILABLE_NOT_FABRICATED"},
        },
        "operational": {
            "provider_failure_rate": 0.0, "schema_failure_rate": 0.0,
            "evidence_invalid_rate": 0.0, "p95_latency_ms": 1000,
        },
        "walk_forward": {"folds": [{"fold": index} for index in range(folds)]},
    }


class _Db:
    def __init__(self):
        self.added = []

    def add(self, value):
        self.added.append(value)


def _row(identity=None, *, state="SHADOW"):
    identity = identity or _identity()
    return SimpleNamespace(
        treatment_id=identity["treatment_id"], identity_json=identity, state=state,
        approved_treatment_id=None, kill_switch_active=False, kill_switch_reason=None,
        state_reason=None, scientific_evaluation_status=None,
        promotion_decision="NO_CHANGE", early_promotion_risk_label=None,
        governance_policy_version=None,
    )


def _ack(report, gate, **overrides):
    values = {
        "decision_type": "OPERATOR_EARLY_CANARY_APPROVED",
        "treatment_id": report["treatment"]["treatment_id"],
        "scientific_status": gate["scientific_evaluation_status"],
        "settled_n": report["predictive"]["n"],
        "recommended_minimum_n": 500,
        "risk_acknowledged": True,
        "acknowledged_items": ["SMALL_SAMPLE", "HIGH_UNCERTAINTY", "NO_PROVEN_INCREMENTAL_VALUE"],
        "approved_by": "operator@example.internal",
        "approved_at": datetime.now(timezone.utc).isoformat(),
        "notes_hash": "a" * 64,
        "scientific_report_hash": scientific_report_hash(report),
        "threshold_config_version": gate["threshold_config_version"],
    }
    values.update(overrides)
    return values


def _valid_compliance():
    return {"deepseek_policy_effect_allowed": True, "statuses": [], "real_money_execution": False}


def test_small_sample_science_stays_insufficient_but_override_is_allowed():
    gate = promotion_gate(_report(n=23), governance=Case5GovernanceConfig(sample_gate_mode="advisory"))
    assert gate["scientific_evaluation_status"] == "INSUFFICIENT_EVIDENCE"
    assert gate["decision"] == "INSUFFICIENT_EVIDENCE"  # compatibility alias remains scientific
    assert gate["governance_status"] == "OVERRIDE_ALLOWED"
    assert gate["operator_override_allowed"] is True
    assert gate["promotion_decision"] == "NO_CHANGE"


def test_scientific_hash_is_stable_after_governance_projection_is_attached():
    report = _report(n=23)
    gate = promotion_gate(report, governance=Case5GovernanceConfig(sample_gate_mode="advisory"))
    before = gate["scientific_report_hash"]
    report["promotion_gate"] = gate
    assert scientific_report_hash(report) == before


def test_small_sample_structured_operator_approval_records_early_canary_decision():
    report = _report(n=23)
    gate = promotion_gate(report, governance=Case5GovernanceConfig(sample_gate_mode="advisory"))
    row, db = _row(report["treatment"]), _Db()
    approve_early_canary(db, row, report=report, gate=gate, acknowledgement=_ack(report, gate),
                         compliance_result=_valid_compliance())
    assert row.state == "CANARY_APPROVED"
    assert row.promotion_decision == "OPERATOR_EARLY_CANARY_APPROVED"
    assert row.scientific_evaluation_status == "INSUFFICIENT_EVIDENCE"
    assert row.early_promotion_risk_label == "EARLY_PROMOTION_WITH_INSUFFICIENT_EVIDENCE"
    audit = db.added[-1]
    assert audit.scientific_evaluation_status == "INSUFFICIENT_EVIDENCE"
    assert audit.promotion_decision == "OPERATOR_EARLY_CANARY_APPROVED"
    assert audit.operator_override is True


def test_small_sample_without_complete_acknowledgement_does_not_transition():
    report = _report(n=23)
    gate = promotion_gate(report, governance=Case5GovernanceConfig(sample_gate_mode="advisory"))
    row = _row(report["treatment"])
    with pytest.raises(ValueError, match="OPERATOR_RISK_ACKNOWLEDGEMENT_INCOMPLETE"):
        approve_early_canary(_Db(), row, report=report, gate=gate,
                             acknowledgement=_ack(report, gate, acknowledged_items=["SMALL_SAMPLE"]),
                             compliance_result=_valid_compliance())
    assert row.state == "SHADOW"


def test_large_sample_pass_keeps_normal_canary_approval_path():
    report = _report(n=700, folds=3)
    gate = promotion_gate(report)
    assert gate["scientific_evaluation_status"] == "PASS"
    row = _row(report["treatment"], state="ELIGIBLE_FOR_REVIEW")
    manual_transition(_Db(), row, target_state="CANARY_APPROVED", actor="operator",
                      reason="scientific review", scientific_status="PASS",
                      compliance_result=_valid_compliance())
    assert row.state == "CANARY_APPROVED"
    assert row.promotion_decision == "CANARY_APPROVED"


@pytest.mark.parametrize(
    ("exclusions", "hard_blockers", "expected"),
    [
        ({"LOOKAHEAD_VIOLATION": 1}, [], "LOOKAHEAD_VIOLATION"),
        ({"TREATMENT_CONTAMINATION_DETECTED": 1}, [], "TREATMENT_CONTAMINATION_DETECTED"),
        ({}, ["ECONOMIC_INTEGRITY_VIOLATION"], "ECONOMIC_INTEGRITY_VIOLATION"),
    ],
)
def test_integrity_blockers_reject_operator_override(exclusions, hard_blockers, expected):
    report = _report(n=23, exclusions=exclusions, hard_blockers=hard_blockers)
    gate = promotion_gate(report, governance=Case5GovernanceConfig(sample_gate_mode="advisory"))
    assert expected in gate["non_overridable_blockers"]
    assert gate["operator_override_allowed"] is False
    with pytest.raises(ValueError, match="NON_OVERRIDABLE_GATE_BLOCKED"):
        approve_early_canary(_Db(), _row(report["treatment"]), report=report, gate=gate,
                             acknowledgement=_ack(report, gate), compliance_result=_valid_compliance())


def test_compliance_rejection_cannot_be_overridden():
    report = _report(n=23)
    gate = promotion_gate(report, governance=Case5GovernanceConfig(sample_gate_mode="advisory"))
    with pytest.raises(ValueError, match="COMPLIANCE_GATE_BLOCKED"):
        approve_early_canary(
            _Db(), _row(report["treatment"]), report=report, gate=gate,
            acknowledgement=_ack(report, gate),
            compliance_result={"deepseek_policy_effect_allowed": False,
                               "statuses": ["COMPLIANCE_SCOPE_NOT_APPROVED"]},
        )


def test_treatment_drift_revokes_early_approval_and_requires_revalidation():
    report = _report(n=23)
    gate = promotion_gate(report, governance=Case5GovernanceConfig(sample_gate_mode="advisory"))
    row = _row(report["treatment"])
    approve_early_canary(_Db(), row, report=report, gate=gate, acknowledgement=_ack(report, gate),
                         compliance_result=_valid_compliance())
    assert revert_for_drift(_Db(), row, _identity(prompt_version="p2"), reason="prompt drift")
    assert row.state == "REVALIDATION_REQUIRED"
    assert row.promotion_decision == "REVERTED"
    assert row.approved_treatment_id is None


def test_kill_switch_revokes_early_canary_and_falls_back_to_python():
    report = _report(n=23)
    gate = promotion_gate(report, governance=Case5GovernanceConfig(sample_gate_mode="advisory"))
    row = _row(report["treatment"])
    approve_early_canary(_Db(), row, report=report, gate=gate, acknowledgement=_ack(report, gate),
                         compliance_result=_valid_compliance())
    row.state = "CANARY"
    activate_kill_switch(_Db(), row, reason="operator stop")
    assert row.promotion_decision == "REVERTED"
    runtime = resolve_policy_effect(row, report["treatment"])
    assert runtime["policy_effect"] == "PYTHON_ONLY"
    assert runtime["risk_label"] == "EARLY_PROMOTION_WITH_INSUFFICIENT_EVIDENCE"


def test_insufficient_evidence_override_cannot_jump_directly_to_full():
    row = _row()
    with pytest.raises(ValueError, match="INVALID_MANUAL_TRANSITION"):
        manual_transition(_Db(), row, target_state="FULL", actor="operator", reason="skip canary",
                          scientific_status="INSUFFICIENT_EVIDENCE",
                          compliance_result=_valid_compliance())


def test_hard_mode_preserves_mandatory_scientific_sample_gate():
    gate = promotion_gate(_report(n=23), governance=Case5GovernanceConfig(sample_gate_mode="hard"))
    assert gate["scientific_evaluation_status"] == "INSUFFICIENT_EVIDENCE"
    assert gate["governance_status"] == "OVERRIDE_BLOCKED"
    assert gate["operator_override_allowed"] is False


def test_material_performance_failure_stays_scientific_fail_but_is_advisory_not_integrity():
    report = _report(n=700, folds=3)
    gate = promotion_gate(
        report,
        baseline_predictive={"log_loss": .1, "brier": .1, "ece": 0.0},
        governance=Case5GovernanceConfig(sample_gate_mode="advisory"),
    )
    assert gate["scientific_evaluation_status"] == "FAIL"
    assert "CALIBRATION_NON_INFERIORITY" in gate["advisory_findings"]
    assert gate["non_overridable_blockers"] == []
    assert gate["operator_override_allowed"] is True
    assert gate["non_inferiority_status"] == "MATERIALLY_DEGRADED"


def test_underpowered_non_inferiority_is_inconclusive_not_false_failure():
    report = _report(n=23, folds=0)
    gate = promotion_gate(
        report,
        baseline_predictive={"log_loss": .1, "brier": .1, "ece": 0.0},
        governance=Case5GovernanceConfig(sample_gate_mode="advisory"),
    )
    assert gate["scientific_evaluation_status"] == "INSUFFICIENT_EVIDENCE"
    assert gate["non_inferiority_status"] == "INCONCLUSIVE"
    assert "CALIBRATION_NON_INFERIORITY_INCONCLUSIVE" in gate["advisory_findings"]


def test_only_pre_registered_primary_segment_shortfall_enters_scientific_gate():
    report = _report(n=700, folds=3)
    report["multiple_testing"] = {
        "pre_registered_primary_segments": {"league_or_competition": ["Primary League"]},
    }
    report["segmentation"] = {
        "league_or_competition": {"Primary League": {"n": 23, "claimable": False}},
    }
    gate = promotion_gate(report, governance=Case5GovernanceConfig(sample_gate_mode="advisory"))
    assert gate["scientific_evaluation_status"] == "INSUFFICIENT_EVIDENCE"
    assert gate["operator_override_allowed"] is True
    assert gate["primary_segment_shortfalls"] == [{
        "group": "league_or_competition", "segment": "Primary League", "n": 23,
        "recommended_minimum": 100,
    }]


def test_full_approval_requires_canary_history_gate_snapshot_and_explicit_policy():
    report = _report(n=700, folds=3)
    gate = promotion_gate(report)
    row = _row(report["treatment"], state="CANARY")
    row.approved_treatment_id = row.treatment_id
    with pytest.raises(ValueError, match="FULL_GATE_SNAPSHOT_REQUIRED"):
        manual_transition(_Db(), row, target_state="FULL_APPROVED", actor="operator",
                          reason="full review", compliance_result=_valid_compliance())
    manual_transition(_Db(), row, target_state="FULL_APPROVED", actor="operator",
                      reason="full review", gate=gate, compliance_result=_valid_compliance())
    assert row.state == "FULL_APPROVED"
    assert row.promotion_decision == "FULL_APPROVED"


def test_manual_full_override_bypasses_only_forward_sample_gate_and_is_audited():
    report = _report(n=23, folds=0)
    gate = promotion_gate(report, governance=Case5GovernanceConfig(sample_gate_mode="advisory"))
    row = _row(report["treatment"], state="CANARY")
    row.approved_treatment_id = row.treatment_id
    acknowledgement = {
        "decision_type": "OPERATOR_MANUAL_FULL_OVERRIDE",
        "treatment_id": row.treatment_id,
        "scientific_status": "INSUFFICIENT_EVIDENCE",
        "risk_acknowledged": True,
        "acknowledged_items": [
            "FORWARD_EVIDENCE_BYPASSED", "HIGH_UNCERTAINTY",
            "NO_PROVEN_INCREMENTAL_VALUE",
        ],
        "approved_by": "operator@example.internal",
        "approved_at": datetime.now(timezone.utc).isoformat(),
        "notes_hash": "b" * 64,
        "scientific_report_hash": scientific_report_hash(report),
        "threshold_config_version": gate["threshold_config_version"],
    }

    approve_manual_full_override(
        _Db(), row, report=report, gate=gate, acknowledgement=acknowledgement,
        compliance_result=_valid_compliance(), reason="Explicit operator FULL override",
    )

    assert row.state == "FULL_APPROVED"
    assert row.promotion_decision == "OPERATOR_MANUAL_FULL_OVERRIDE"
    assert row.scientific_evaluation_status == "INSUFFICIENT_EVIDENCE"
    assert row.approved_treatment_id == row.treatment_id


def test_manual_full_override_still_rejects_hard_integrity_blocker():
    report = _report(n=23, hard_blockers=["TREATMENT_IDENTITY_MISMATCH"])
    gate = promotion_gate(report, governance=Case5GovernanceConfig(sample_gate_mode="advisory"))
    row = _row(report["treatment"], state="CANARY")
    with pytest.raises(ValueError, match="NON_OVERRIDABLE_GATE_BLOCKED:TREATMENT_IDENTITY_MISMATCH"):
        approve_manual_full_override(
            _Db(), row, report=report, gate=gate,
            acknowledgement={}, compliance_result=_valid_compliance(), reason="override",
        )


def test_operator_override_audit_is_persisted_separately_and_append_only():
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import DatabaseError
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from backend.models.database import Base, TreatmentPromotionDecision
    from backend.services.deepseek_evaluation_service import register_treatment

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    identity = _identity()
    treatment = register_treatment(db, identity)
    report = _report(n=23)
    report["treatment"] = identity
    gate = promotion_gate(report, governance=Case5GovernanceConfig(sample_gate_mode="advisory"))
    approve_early_canary(db, treatment, report=report, gate=gate,
                         acknowledgement=_ack(report, gate), compliance_result=_valid_compliance())
    db.commit()
    audit = db.query(TreatmentPromotionDecision).filter_by(event_type="OPERATOR_OVERRIDE").one()
    assert audit.scientific_evaluation_status == "INSUFFICIENT_EVIDENCE"
    assert audit.promotion_decision == "OPERATOR_EARLY_CANARY_APPROVED"
    assert audit.acknowledgement_json["risk_acknowledged"] is True
    with pytest.raises(DatabaseError, match="append-only"):
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM treatment_promotion_decisions WHERE id = :id"), {"id": audit.id})
    db.close()
