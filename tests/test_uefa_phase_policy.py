from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.prediction.uefa_phase_policy import (
    UEFA_PHASE_POLICY_VERSION,
    apply_logit_delta,
    artifact_checksum,
    format_uefa_phase_prompt,
    load_uefa_phase_artifact,
    resolve_uefa_phase_policy,
)


NOW = datetime(2026, 8, 26, 12, 0)


def _artifact():
    payload = {
        "policy_version": UEFA_PHASE_POLICY_VERSION,
        "artifact_version": "uefa_phase_test_v1",
        "dataset_fingerprint": "test",
        "training_method": "fixture",
        "training_season": "2024-2025",
        "holdout_season": "2025-2026",
        "minimums": {},
        "validation_gates": {},
        "production_allowed": True,
        "status": "READY",
        "generic_profiles": {},
        "profiles": {
            "UCL:LEAGUE_PHASE": {
                "eligible": True,
                "venue_blend": 0.2,
                "lambda_factors": {"home": 1.0, "away": 1.0},
                "one_x_two_prior": {"home": 50, "draw": 20, "away": 30},
                "btts_logit_delta": 0.1,
                "btts_threshold": 52,
                "over_2_5_logit_delta": 0.2,
            },
            "UCL:FINAL_NEUTRAL": {
                "eligible": True,
                "venue_blend": 0.4,
                "lambda_factors": {"home": 0.95, "away": 0.95},
            },
        },
        "fallback_profiles": {
            "ALL:QUALIFYING_LEG1": {
                "eligible": True,
                "venue_blend": 0.35,
                "lambda_factors": {"home": 0.96, "away": 0.94},
            },
            "ALL:KNOCKOUT_LEG2_HOME_TRAILS": {
                "eligible": True,
                "venue_blend": 0.4,
                "lambda_factors": {"home": 1.08, "away": 1.02},
            },
        },
    }
    payload["artifact_checksum"] = artifact_checksum(payload)
    payload["computed_checksum"] = payload["artifact_checksum"]
    return payload


def _state(**overrides):
    value = {
        "competition_code": "UCL",
        "season_key": "2026-2027",
        "stage_code": "LEAGUE_PHASE",
        "round_code": "LEAGUE_PHASE",
        "match_format": "LEAGUE_SINGLE_MATCH",
        "leg_number": None,
        "resolution_status": "READY",
        "prediction_eligible": True,
        "evidence_mode": "FORWARD_PIT",
    }
    value.update(overrides)
    return value


def _resolve(state):
    return resolve_uefa_phase_policy(
        state,
        _artifact(),
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
    )


def test_league_phase_is_standalone_and_active():
    policy = _resolve(_state())
    assert policy.status == "ACTIVE"
    assert policy.phase_key == "LEAGUE_PHASE"
    # The fixture profile still carries venue_blend=0.2, but a league-phase
    # fixture is played at a real home ground.  Neutrality is structural, so the
    # artifact value is ignored rather than compressing the home-away gap a
    # second time on top of lambda_factors.
    assert policy.venue_blend == 0.0
    assert policy.phase_adjustment_applied is True
    assert "standalone" in format_uefa_phase_prompt(policy, "A", "B")


def test_qualifying_and_knockout_playoffs_never_share_profile():
    qualifying = _resolve(_state(
        stage_code="QUALIFYING",
        round_code="QUALIFYING_PLAY_OFFS",
        match_format="TWO_LEG",
        leg_number=1,
    ))
    knockout = _resolve(_state(
        stage_code="KNOCKOUT_PHASE",
        round_code="KNOCKOUT_PHASE_PLAY_OFFS",
        match_format="TWO_LEG",
        leg_number=2,
        aggregate_home_before=0,
        aggregate_away_before=1,
    ))
    assert qualifying.phase_key == "QUALIFYING_QUALIFYING_PLAY_OFFS_LEG1"
    assert qualifying.profile_key == "ALL:QUALIFYING_LEG1"
    assert knockout.phase_key == "KNOCKOUT_KNOCKOUT_PHASE_PLAY_OFFS_LEG2_HOME_TRAILS"
    assert knockout.profile_key == "ALL:KNOCKOUT_LEG2_HOME_TRAILS"


def test_final_is_always_fully_neutral():
    policy = _resolve(_state(
        stage_code="KNOCKOUT_PHASE",
        round_code="FINAL",
        match_format="SINGLE_LEG_FINAL",
    ))
    assert policy.phase_key == "FINAL_NEUTRAL"
    assert policy.venue_blend == 1.0


def test_reconstructed_conflict_and_post_kickoff_fail_to_generic():
    reconstructed = _resolve(_state(
        evidence_mode="RECONSTRUCTED",
        prediction_eligible=False,
    ))
    assert reconstructed.status == "GENERIC_FALLBACK"
    assert reconstructed.phase_key == "GENERIC_UEFA"
    assert reconstructed.phase_adjustment_applied is False

    post = resolve_uefa_phase_policy(
        _state(), _artifact(), kickoff_at=NOW, captured_at=NOW,
    )
    assert post.status == "GENERIC_FALLBACK"
    assert "UEFA_PHASE_PRE_KICKOFF_REQUIRED" in post.reason_codes

    missing_kickoff = resolve_uefa_phase_policy(
        _state(), _artifact(), kickoff_at=None, captured_at=NOW,
    )
    assert missing_kickoff.status == "GENERIC_FALLBACK"
    assert "UEFA_PHASE_KICKOFF_REQUIRED" in missing_kickoff.reason_codes


def test_logit_delta_is_bounded_and_monotonic():
    assert apply_logit_delta(50.0, 0.0) == 50.0
    assert apply_logit_delta(50.0, 0.2) > 50.0
    assert apply_logit_delta(50.0, -0.2) < 50.0


def test_artifact_status_is_checksum_bound(tmp_path):
    payload = _artifact()
    payload["status"] = "INSUFFICIENT_EVIDENCE"
    path = tmp_path / "tampered.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = load_uefa_phase_artifact(path)

    assert loaded["status"] == "INSUFFICIENT_EVIDENCE"
    assert loaded["production_allowed"] is False
    assert "UEFA_PHASE_ARTIFACT_CHECKSUM_MISMATCH" in loaded["reason_codes"]
