from __future__ import annotations

from datetime import datetime, timedelta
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
from backend.models.database import (
    UefaPhaseEvidenceRun,
    Base,
    UefaPhasePolicyDecisionRow,
    UefaPhasePolicyResult,
)
from backend.services.uefa_phase_evidence_service import (
    run_uefa_phase_evidence_cycle,
)
from backend.services.uefa_phase_policy_service import (
    apply_uefa_rollout_change,
    load_uefa_rollout_authority,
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


def test_primary_regression_on_thirty_canary_rows_appends_automatic_kill(ready_uefa_artifact):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        artifact = load_uefa_phase_artifact()
        _canary_evidence(db, artifact)
        apply_uefa_rollout_change(
            db, target_state="CANARY", canary_percent=10.0,
            evidence_run_id="run-canary", operator_reason="test canary",
            actor="test",
        )
        probabilities = {
            "p1x2": {"home": 0.45, "draw": 0.27, "away": 0.28},
            "btts_yes": 0.5,
            "over_2_5": 0.5,
        }
        for index in range(30):
            captured = datetime(2026, 8, 1) + timedelta(days=index)
            decision = UefaPhasePolicyDecisionRow(
                decision_id=f"decision-{index}", prediction_id=f"prediction-{index}",
                match_id=50_000 + index, competition_code=("UCL", "UEL", "UECL")[index % 3],
                season_key="2026-2027", kickoff_at=captured + timedelta(hours=4),
                captured_at=captured, is_pre_kickoff=True,
                policy_version="uefa_phase_policy_v1", policy_checksum="a" * 64,
                artifact_version=artifact["artifact_version"],
                artifact_checksum=artifact["computed_checksum"],
                status="ACTIVE", evidence_mode="FORWARD_PIT",
                phase_key="LEAGUE_PHASE", profile_key="ALL:LEAGUE_PHASE",
                match_state_json={
                    "evidence_mode": "FORWARD_PIT", "resolution_status": "READY",
                    "stage_code": "LEAGUE_PHASE", "match_format": "LEAGUE_SINGLE_MATCH",
                },
                policy_snapshot_json={}, pre_phase_lambda_json={"home": 1.4, "away": 1.2},
                published_lambda_json={"home": 1.5, "away": 1.1},
                published_probabilities_json=probabilities,
                market_effects_json={}, rollout_status="CANARY_APPLIED",
                effective_arm="PHASE", configured_authority_json={"state": "CANARY"},
                assignment_json={"assigned": True},
                control_lambda_json={"home": 1.4, "away": 1.2},
                candidate_lambda_json={"home": 1.5, "away": 1.1},
                control_probabilities_json=probabilities,
                candidate_probabilities_json=probabilities,
                publication_integrity_status="VALID", evidence_eligible=True,
                reason_codes_json=[], production_effect="PHASE_AND_MARKETS",
                used_for_final_prediction=True,
            )
            db.add(decision); db.flush()
            control_metrics = {
                "poisson_nll": 1.0, "brier_1x2": 0.6, "goal_mae": 1.0,
                "log_loss_1x2": 1.0, "brier_btts": 0.25,
                "brier_over_2_5": 0.25,
            }
            phase_metrics = {
                **control_metrics,
                "poisson_nll": 1.1,
                "brier_1x2": 0.66,
            }
            db.add(UefaPhasePolicyResult(
                result_id=f"result-{index}", decision_id=decision.id,
                match_id=decision.match_id, regulation_home_score=1,
                regulation_away_score=1, result_1x2="DRAW",
                metrics_json={
                    "control": control_metrics,
                    "phase": phase_metrics,
                    "published": phase_metrics,
                },
            ))
        db.commit()

        report = run_uefa_phase_evidence_cycle(
            db, apply=True, now=datetime(2026, 9, 1), bootstrap_samples=100,
        )

        assert report["automatic_kill"] is True
        assert load_uefa_rollout_authority(db)["state"] == "KILLED"
    finally:
        db.close(); engine.dispose()
