from __future__ import annotations

from datetime import datetime
import hashlib
import json

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core.prediction.uefa_phase_policy import (
    UEFA_PHASE_POLICY_VERSION,
    load_uefa_phase_artifact,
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


def _canary_evidence(db, artifact, run_id="run-canary"):
    """A forward evidence run that clears the CANARY tier.

    CANARY now requires evidence measured on production lambda, because the
    offline holdout that grants ``artifact.status == READY`` compares two
    constants on rows with no team identity and cannot rule out that a "phase
    effect" is really the phase containing different teams.
    """
    report = {"status": "CANARY_MONITORING", "eligible_for_canary": True}
    run = UefaPhaseEvidenceRun(
        run_id=run_id, cycle_key=f"cycle-{run_id}",
        policy_version=UEFA_PHASE_POLICY_VERSION,
        artifact_version=artifact["artifact_version"],
        artifact_checksum=artifact["computed_checksum"],
        status="CANARY_MONITORING", report_json=report,
        report_checksum=_hash(report),
        gate_json={"eligible_for_canary": True, "eligible_for_full": False},
        reason_codes_json=[],
        started_at=datetime(2026, 8, 1), finished_at=datetime(2026, 8, 20),
    )
    db.add(run); db.commit()
    return run


def test_canary_is_bounded_and_full_requires_valid_evidence(ready_uefa_artifact):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        rejected = plan_uefa_rollout_change(
            db, target_state="CANARY", canary_percent=11.0,
            evidence_run_id=None, operator_reason="too large", actor="test",
        )
        assert rejected["allowed"] is False
        assert "UEFA_PHASE_CANARY_PERCENT_INVALID" in rejected["reason_codes"]

        # The offline holdout alone no longer buys canary exposure.
        no_forward = plan_uefa_rollout_change(
            db, target_state="CANARY", canary_percent=10.0,
            evidence_run_id=None, operator_reason="approved Phase-4 holdout",
            actor="test",
        )
        assert no_forward["allowed"] is False
        assert "UEFA_PHASE_FORWARD_EVIDENCE_REQUIRED" in no_forward["reason_codes"]

        artifact = load_uefa_phase_artifact()
        _canary_evidence(db, artifact)
        canary = apply_uefa_rollout_change(
            db, target_state="CANARY", canary_percent=10.0,
            evidence_run_id="run-canary", operator_reason="forward evidence clear",
            actor="test",
        )
        retry = apply_uefa_rollout_change(
            db, target_state="CANARY", canary_percent=10.0,
            evidence_run_id="run-canary", operator_reason="forward evidence clear",
            actor="test",
        )
        assert retry.id == canary.id
        assert load_uefa_rollout_authority(db)["state"] == "CANARY"

        no_evidence = plan_uefa_rollout_change(
            db, target_state="FULL", canary_percent=0.0,
            evidence_run_id=None, operator_reason="promote", actor="test",
        )
        assert no_evidence["allowed"] is False
        assert "UEFA_PHASE_FULL_EVIDENCE_REQUIRED" in no_evidence["reason_codes"]

        report = {"status": "FULL_READY", "eligible_for_full": True}
        evidence = UefaPhaseEvidenceRun(
            run_id="run-ready", cycle_key="cycle-ready",
            policy_version=UEFA_PHASE_POLICY_VERSION,
            artifact_version=artifact["artifact_version"],
            artifact_checksum=artifact["computed_checksum"],
            status="FULL_READY", report_json=report,
            report_checksum=_hash(report),
            gate_json={"eligible_for_full": True, "eligible_for_canary": True},
            reason_codes_json=[],
            started_at=datetime(2026, 8, 1), finished_at=datetime(2026, 8, 20),
        )
        db.add(evidence); db.commit()
        full = apply_uefa_rollout_change(
            db, target_state="FULL", canary_percent=0.0,
            evidence_run_id="run-ready", operator_reason="gate passed", actor="test",
        )
        assert full.previous_state == "CANARY"
        assert load_uefa_rollout_authority(db)["state"] == "FULL"
    finally:
        db.close(); engine.dispose()
