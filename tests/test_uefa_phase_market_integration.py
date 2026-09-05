"""Integration contracts for the UEFA phase policy at the market seam."""
from __future__ import annotations

import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.math.ensemble import _compute_ensemble_markets
from backend.core.ou_probability import probability
from backend.core.prediction.uefa_phase_policy import apply_logit_delta
from backend.core.prediction.uefa_phase_rollout import configure_uefa_phase_rollout
from backend.services.llm_service import predict_match
from backend.services.market_service import _python_select_markets


def _policy(*, status: str = "ACTIVE") -> dict:
    active = status == "ACTIVE"
    return {
        "policy_version": "uefa_phase_policy_v1",
        "policy_checksum": "a" * 64,
        "status": status,
        "competition_code": "UCL",
        "phase_key": "KNOCKOUT_ROUND_OF_16_LEG1" if active else "GENERIC_UEFA",
        "profile_key": "ALL:KNOCKOUT_LEG1" if active else "UCL:GENERIC_UEFA",
        "phase_adjustment_applied": active,
        "used_for_final_prediction": True,
        "one_x_two_prior": {"home": 42.0, "draw": 18.0, "away": 40.0},
        "btts_logit_delta": 0.4 if active else 0.0,
        "btts_threshold": 50.0,
        "over_2_5_logit_delta": 0.35 if active else 0.0,
        "production_effect": "PHASE_AND_MARKETS" if active else "GENERIC_UEFA_ONLY",
    }


def _select(poisson: dict, policy: dict, *, cup_context: dict | None = None) -> dict:
    return _python_select_markets(
        poisson,
        None,
        [],
        "",
        "Home",
        "Away",
        cup_context=cup_context,
        uefa_phase_policy=policy,
        match_league="Champions League",
    )


def test_active_policy_adjusts_btts_and_totals_once_and_freezes_effects():
    poisson = _compute_ensemble_markets(1.2, 1.1)
    before_btts = float(poisson["p_btts"]["yes"])
    before_over = float(poisson["ou_table"]["2.5"])

    _select(poisson, _policy())

    effects = poisson["uefa_phase_market_effects"]
    assert effects["status"] == "ACTIVE"
    assert effects["one_x_two_prior"] == {
        "Home": 42.0,
        "Draw": 18.0,
        "Away": 40.0,
    }
    assert effects["btts_probability_delta_pp"] > 0
    assert effects["over_2_5_probability_delta_pp"] == 0.0
    assert effects["over_2_5_probability"] == probability(poisson["total_distribution"], "Over", 2.5) * 100
    assert poisson["p_btts_production"]["uefa_phase_effect"] == round(
        apply_logit_delta(before_btts, 0.4) - before_btts,
        4,
    )


def test_uefa_policy_is_the_only_phase_authority_when_legacy_context_is_present():
    policy = _policy()
    canonical = _compute_ensemble_markets(1.2, 1.1)
    accidental_legacy = copy.deepcopy(canonical)
    legacy_context = {
        "competition_type": "uefa",
        "tie_format": "TWO_LEG",
        "leg_number": 1,
        "single_match": False,
        "first_leg": None,
        "aggregate": None,
    }

    _select(canonical, policy)
    _select(accidental_legacy, policy, cup_context=legacy_context)

    assert accidental_legacy["p_btts_production"]["yes"] == canonical[
        "p_btts_production"
    ]["yes"]
    assert accidental_legacy["uefa_phase_market_effects"] == canonical[
        "uefa_phase_market_effects"
    ]


def test_generic_fallback_has_no_phase_probability_delta():
    poisson = _compute_ensemble_markets(1.2, 1.1)
    before_btts = float(poisson["p_btts"]["yes"])
    before_over = float(poisson["ou_table"]["2.5"])

    _select(poisson, _policy(status="GENERIC_FALLBACK"))

    effects = poisson["uefa_phase_market_effects"]
    assert effects["status"] == "GENERIC_FALLBACK"
    assert effects["btts_probability_delta_pp"] == 0.0
    assert effects["over_2_5_probability_delta_pp"] == 0.0
    assert effects["over_2_5_probability"] == probability(poisson["total_distribution"], "Over", 2.5) * 100
    assert poisson["p_btts_production"]["yes"] == before_btts


def test_predict_match_applies_frozen_phase_lambda_once():
    home = {
        "league": "Champions League",
        "stats_source": "Champions League",
        "xg_home_pm": 1.4,
        "xg_per_match": 1.4,
    }
    away = {
        "league": "Champions League",
        "stats_source": "Champions League",
        "xg_away_pm": 1.1,
        "xg_per_match": 1.1,
    }
    policy = _policy()
    policy["lambda_factors"] = {"home": 1.1, "away": 0.9}
    policy["confidence_caps"] = {
        "1x2": 0.55,
        "eu_handicap": 0.60,
        "over_under": 0.65,
        "btts": 0.65,
    }

    result = predict_match(
        "Home",
        "Away",
        home,
        away,
        [],
        use_llm_turn1=False,
        match_league="Champions League",
        prediction_id="uefa-phase-lambda-once",
        uefa_phase_policy=policy,
    )

    frozen = result["poisson_probs"]["uefa_phase_policy"]
    assert frozen["pre_phase_lambda"] == {"home": 1.4, "away": 1.1}
    assert frozen["published_lambda"] == {"home": 1.54, "away": 0.99}
    assert result["poisson_probs"]["lambda_home"] == 1.54
    assert result["poisson_probs"]["lambda_away"] == 0.99


def test_phase5_runtime_freezes_paired_probabilities_and_publishes_assigned_arm():
    candidate = {
        **_policy(),
        "artifact_version": "artifact-v1",
        "artifact_checksum": "b" * 64,
        "evidence_mode": "FORWARD_PIT",
        "lambda_factors": {"home": 1.1, "away": 0.9},
        "venue_blend": 0.0,
        "source_lambda_factors": {"home": 0.97, "away": 0.94},
        "prompt_facts": ["Round of 16; leg 1 of a two-leg tie."],
    }
    control = {
        **candidate,
        "status": "GENERIC_FALLBACK",
        "phase_key": "GENERIC_UEFA",
        "phase_adjustment_applied": False,
        "lambda_factors": {"home": 1.0, "away": 1.0},
        "venue_blend": 0.0,
        "btts_logit_delta": 0.0,
        "over_2_5_logit_delta": 0.0,
    }
    rollout = configure_uefa_phase_rollout(
        match_id=90001,
        candidate_policy=candidate,
        control_policy=control,
        rollout_authority={
            "state": "FULL", "canary_percent": 0,
            "policy_version": "uefa_phase_policy_v1",
            "artifact_version": "artifact-v1", "artifact_checksum": "b" * 64,
        },
    )
    result = predict_match(
        "Home", "Away",
        {"league": "Champions League", "stats_source": "Champions League", "xg_home_pm": 1.4},
        {"league": "Champions League", "stats_source": "Champions League", "xg_away_pm": 1.1},
        [], use_llm_turn1=False, match_league="Champions League",
        match_id=90001, prediction_id="uefa-phase5-paired",
        uefa_phase_policy=rollout,
    )

    poisson = result["poisson_probs"]
    frozen = poisson["uefa_phase_policy"]
    assert frozen["effective_arm"] == "PHASE"
    assert frozen["control_lambda"] == {"home": 1.4, "away": 1.1}
    assert frozen["candidate_lambda"] == {"home": 1.54, "away": 0.99}
    assert frozen["published_lambda"] == frozen["candidate_lambda"]
    assert frozen["published_probabilities"] == frozen["candidate_probabilities"]
    assert set(frozen["control_probabilities"]) == {"p1x2", "btts_yes", "over_2_5"}
    assert "_uefa_phase_raw_markets" not in poisson
