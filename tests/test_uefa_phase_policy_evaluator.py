from __future__ import annotations

from datetime import datetime, timedelta

from backend.core.prediction.uefa_phase_policy_evaluator import (
    evaluate_uefa_phase_evidence,
)


def _row(index: int) -> dict:
    competitions = ("UCL", "UEL", "UECL")
    phases = ("QUALIFYING", "LEAGUE", "KNOCKOUT")
    state = {
        "evidence_mode": "FORWARD_PIT",
        "resolution_status": "READY",
        "stage_code": {
            "QUALIFYING": "QUALIFYING",
            "LEAGUE": "LEAGUE_PHASE",
            "KNOCKOUT": "KNOCKOUT_PHASE",
        }[phases[index % 3]],
        "match_format": "TWO_LEG",
        "leg_number": 1 + index % 2,
        "venue_mode": "HOME",
    }
    control = {
        "poisson_nll": 1.0,
        "brier_1x2": 0.6,
        "goal_mae": 1.0,
        "log_loss_1x2": 1.0,
        "brier_btts": 0.25,
        "brier_over_2_5": 0.25,
    }
    phase = {key: value * 0.95 for key, value in control.items()}
    return {
        "decision_id": f"d-{index}",
        "competition_code": competitions[index % 3],
        "captured_at": datetime(2026, 8, 1) + timedelta(hours=index * 4),
        "is_pre_kickoff": True,
        "effective_arm": "PHASE" if index % 4 == 0 else "CONTROL",
        "evidence_eligible": True,
        "publication_integrity_status": "VALID",
        "match_state": state,
        "phase_family": phases[index % 3],
        "metrics": {"control": control, "phase": phase},
    }


def test_full_gate_requires_diverse_paired_and_real_canary_evidence():
    report = evaluate_uefa_phase_evidence(
        [_row(index) for index in range(180)],
        bootstrap_samples=200,
    )

    assert report["eligible_for_full"] is True
    assert report["status"] == "FULL_READY"
    assert report["settled_paired"] == 180
    assert report["settled_canary"] == 45
    assert report["competition_counts"] == {"UCL": 60, "UECL": 60, "UEL": 60}
    assert report["phase_family_counts"] == {
        "KNOCKOUT": 60, "LEAGUE": 60, "QUALIFYING": 60,
    }


def test_primary_regression_and_non_forward_rows_keep_full_gate_closed():
    rows = [_row(index) for index in range(180)]
    for row in rows:
        row["metrics"]["phase"]["poisson_nll"] = 1.2
    rows[0]["match_state"]["evidence_mode"] = "RECONSTRUCTED"

    report = evaluate_uefa_phase_evidence(rows, bootstrap_samples=200)

    assert report["eligible_for_full"] is False
    assert "UEFA_PHASE_PRIMARY_METRIC_CI_NOT_SAFE" in report["reason_codes"]
    assert report["rejected_rows"]["FORWARD_PIT_STATE_REQUIRED"] == 1
