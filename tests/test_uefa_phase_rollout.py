from __future__ import annotations

from backend.core.prediction.uefa_phase_rollout import (
    assignment_bucket,
    configure_uefa_phase_rollout,
    paired_uefa_lambdas,
)


def _candidate() -> dict:
    return {
        "policy_version": "uefa_phase_policy_v1",
        "policy_checksum": "a" * 64,
        "artifact_version": "artifact-v1",
        "artifact_checksum": "b" * 64,
        "status": "ACTIVE",
        "evidence_mode": "FORWARD_PIT",
        "phase_adjustment_applied": True,
        "used_for_final_prediction": True,
        "phase_key": "FINAL_NEUTRAL",
        "lambda_factors": {"home": 1.1, "away": 0.9},
        "venue_blend": 1.0,
        "one_x_two_prior": {"home": 40, "draw": 30, "away": 30},
        "btts_logit_delta": 0.1,
        "btts_threshold": 50,
        "over_2_5_logit_delta": 0.1,
        "source_lambda_factors": {"home": 0.97, "away": 0.94},
        "prompt_facts": ["Single-match final at a neutral venue."],
        "reason_codes": [],
    }


def _control() -> dict:
    return {
        **_candidate(),
        "status": "GENERIC_FALLBACK",
        "phase_key": "GENERIC_UEFA",
        "phase_adjustment_applied": False,
        "lambda_factors": {"home": 1.0, "away": 1.0},
        "venue_blend": 0.0,
        "btts_logit_delta": 0.0,
        "over_2_5_logit_delta": 0.0,
    }


def _authority(state: str = "CANARY", percent: float = 10.0) -> dict:
    return {
        "state": state,
        "canary_percent": percent,
        "policy_version": "uefa_phase_policy_v1",
        "artifact_version": "artifact-v1",
        "artifact_checksum": "b" * 64,
    }


def test_canary_assignment_is_stable_and_never_exceeds_ten_percent():
    assigned_id = next(
        match_id for match_id in range(1, 10_000)
        if assignment_bucket("a" * 64, match_id) < 10.0
    )
    control_id = next(
        match_id for match_id in range(1, 10_000)
        if assignment_bucket("a" * 64, match_id) >= 10.0
    )

    assigned = configure_uefa_phase_rollout(
        match_id=assigned_id,
        candidate_policy=_candidate(),
        control_policy=_control(),
        rollout_authority=_authority(),
    )
    retry = configure_uefa_phase_rollout(
        match_id=assigned_id,
        candidate_policy=_candidate(),
        control_policy=_control(),
        rollout_authority=_authority(),
    )
    control = configure_uefa_phase_rollout(
        match_id=control_id,
        candidate_policy=_candidate(),
        control_policy=_control(),
        rollout_authority=_authority(),
    )

    assert assigned["effective_arm"] == "PHASE"
    assert assigned["rollout_status"] == "CANARY_APPLIED"
    assert retry["assignment"] == assigned["assignment"]
    assert control["effective_arm"] == "CONTROL"
    assert control["rollout_status"] == "CONTROL_APPLIED"


def test_authority_drift_and_killed_state_fail_closed_to_control():
    drifted = {**_authority(), "artifact_checksum": "c" * 64}
    drift = configure_uefa_phase_rollout(
        match_id=1,
        candidate_policy=_candidate(),
        control_policy=_control(),
        rollout_authority=drifted,
    )
    killed = configure_uefa_phase_rollout(
        match_id=1,
        candidate_policy=_candidate(),
        control_policy=_control(),
        rollout_authority=_authority("KILLED", 0.0),
    )

    assert drift["effective_arm"] == "CONTROL"
    assert "UEFA_PHASE_ROLLOUT_AUTHORITY_DRIFT" in drift["reason_codes"]
    assert killed["effective_arm"] == "CONTROL"
    assert "UEFA_PHASE_ROLLOUT_KILLED" in killed["reason_codes"]


def test_final_neutral_candidate_and_control_share_the_exact_baseline():
    policy = configure_uefa_phase_rollout(
        match_id=1,
        candidate_policy=_candidate(),
        control_policy=_control(),
        rollout_authority=_authority("FULL", 0.0),
    )
    pairs = paired_uefa_lambdas({"home": 1.8, "away": 1.0}, policy)

    assert pairs["control"] == {"home": 1.8, "away": 1.0}
    # Neutral blend first yields 1.4/1.4, then the frozen phase factors apply.
    assert pairs["phase"] == {"home": 1.54, "away": 1.26}
