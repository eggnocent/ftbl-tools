"""Publishing PHASE requires forward evidence, at BOTH tiers.

The defect these tests freeze: CANARY 10% needed only
``artifact.status == READY``.  That status comes from an offline holdout which
compares a phase-level constant with a competition-level constant on research
rows carrying no team identity -- so it cannot tell a structural phase effect
from the phase simply containing different teams.  Production lambda already
holds team strength, so such an effect would be applied twice.  The migration
made it worse by inserting the CANARY event directly, bypassing the gate.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.prediction.uefa_phase_policy import (
    UEFA_PHASE_POLICY_VERSION,
    load_uefa_phase_artifact,
)
from backend.core.prediction.uefa_phase_policy_evaluator import (
    MIN_PAIRED_SETTLED,
    evaluate_uefa_phase_evidence,
)
from backend.models.database import Base, UefaPhaseEvidenceRun
from backend.services.uefa_phase_policy_service import (
    apply_uefa_rollout_change,
    load_uefa_rollout_authority,
    plan_uefa_rollout_change,
)


def _hash(value: dict) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), default=str,
    ).encode()).hexdigest()


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _evidence(db, *, canary: bool, full: bool = False, run_id="run-1"):
    report = {"status": "CANARY_MONITORING", "eligible_for_canary": canary}
    artifact = load_uefa_phase_artifact()
    run = UefaPhaseEvidenceRun(
        run_id=run_id, cycle_key=f"cycle-{run_id}",
        policy_version=UEFA_PHASE_POLICY_VERSION,
        artifact_version=artifact["artifact_version"],
        artifact_checksum=artifact["computed_checksum"],
        status="CANARY_MONITORING", report_json=report,
        report_checksum=_hash(report),
        gate_json={"eligible_for_canary": canary, "eligible_for_full": full},
        reason_codes_json=[],
        started_at=datetime(2026, 8, 1), finished_at=datetime(2026, 8, 20),
    )
    db.add(run); db.commit()
    return run


def _plan(db, **kwargs):
    base = dict(
        target_state="CANARY", canary_percent=10.0, evidence_run_id=None,
        operator_reason="reason", actor="operator",
    )
    base.update(kwargs)
    return plan_uefa_rollout_change(db, **base)


# --- the contract ------------------------------------------------------------

def test_canary_without_forward_evidence_is_refused(ready_uefa_artifact):
    db = _db()
    try:
        plan = _plan(db)
        assert plan["allowed"] is False
        assert "UEFA_PHASE_FORWARD_EVIDENCE_REQUIRED" in plan["reason_codes"]
    finally:
        db.close()


def test_canary_with_a_failing_forward_gate_is_refused(ready_uefa_artifact):
    db = _db()
    try:
        _evidence(db, canary=False)
        plan = _plan(db, evidence_run_id="run-1")
        assert plan["allowed"] is False
        assert "UEFA_PHASE_FORWARD_EVIDENCE_GATE_FAILED" in plan["reason_codes"]
    finally:
        db.close()


def test_canary_with_a_passing_forward_gate_is_allowed(ready_uefa_artifact):
    """DISCRIMINATIVE: without this, a gate that refuses everything passes too."""
    db = _db()
    try:
        _evidence(db, canary=True)
        plan = _plan(db, evidence_run_id="run-1")
        assert plan["allowed"] is True, plan["reason_codes"]
        apply_uefa_rollout_change(
            db, target_state="CANARY", canary_percent=10.0,
            evidence_run_id="run-1", operator_reason="forward gate clear",
            actor="operator",
        )
        assert load_uefa_rollout_authority(db)["state"] == "CANARY"
    finally:
        db.close()


def test_rollback_is_never_gated_on_evidence(ready_uefa_artifact):
    """Demotion must always be available; gating it would trap a bad arm live."""
    db = _db()
    try:
        for target in ("SHADOW", "KILLED"):
            plan = _plan(db, target_state=target, canary_percent=0.0)
            assert plan["allowed"] is True, (target, plan["reason_codes"])
    finally:
        db.close()


def test_full_still_requires_its_own_stronger_gate(ready_uefa_artifact):
    db = _db()
    try:
        _evidence(db, canary=True, full=False)
        apply_uefa_rollout_change(
            db, target_state="CANARY", canary_percent=10.0,
            evidence_run_id="run-1", operator_reason="canary", actor="operator",
        )
        plan = _plan(db, target_state="FULL", canary_percent=0.0,
                     evidence_run_id="run-1")
        assert plan["allowed"] is False
        assert "UEFA_PHASE_FULL_EVIDENCE_GATE_FAILED" in plan["reason_codes"]
    finally:
        db.close()


# --- the two tiers ask different questions ----------------------------------

def _pairs(control_value, phase_value, count):
    metrics = ("poisson_nll", "brier_1x2", "log_loss_1x2", "brier_btts",
               "brier_over_2_5", "goal_mae")
    rows = []
    for index in range(count):
        jitter = (index % 5) * 0.001
        rows.append({
            "is_pre_kickoff": True,
            "evidence_eligible": True,
            "publication_integrity_status": "VALID",
            "effective_arm": "CONTROL",
            "competition_code": ("UCL", "UEL", "UECL")[index % 3],
            "captured_at": datetime(2026, 8, 1),
            "match_state": {
                "evidence_mode": "FORWARD_PIT", "resolution_status": "READY",
                "stage_code": "LEAGUE_PHASE", "match_format": "LEAGUE_SINGLE_MATCH",
            },
            "metrics": {
                "control": {m: control_value + jitter for m in metrics},
                "phase": {m: phase_value + jitter for m in metrics},
            },
        })
    return rows


def test_canary_tier_accepts_merely_non_harmful_while_full_does_not():
    """CANARY asks "is it harmful?"; FULL asks "does it help?"."""
    neutral = evaluate_uefa_phase_evidence(
        _pairs(1.0, 1.0, MIN_PAIRED_SETTLED), bootstrap_samples=200,
    )
    assert neutral["paired_primary_non_regressive"] is True
    assert neutral["eligible_for_canary"] is True
    assert neutral["eligible_for_full"] is False


def test_canary_tier_refuses_a_harmful_phase_arm():
    harmful = evaluate_uefa_phase_evidence(
        _pairs(1.0, 1.2, MIN_PAIRED_SETTLED), bootstrap_samples=200,
    )
    assert harmful["paired_primary_non_regressive"] is False
    assert harmful["eligible_for_canary"] is False


def test_canary_tier_needs_enough_paired_rows():
    """DISCRIMINATIVE: non-regressive on a handful of matches is not evidence."""
    thin = evaluate_uefa_phase_evidence(
        _pairs(1.0, 1.0, MIN_PAIRED_SETTLED - 1), bootstrap_samples=200,
    )
    assert thin["paired_primary_non_regressive"] is True
    assert thin["paired_sample_gate_passed"] is False
    assert thin["eligible_for_canary"] is False
