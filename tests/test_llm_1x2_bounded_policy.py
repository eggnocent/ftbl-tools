"""Contracts for the bounded DeepSeek 1X2 rollout arm."""
from __future__ import annotations

from backend.core.prediction.llm_1x2_bounded_policy import (
    Bounded1X2Settings,
    active_arm,
    deterministic_canary_assignment,
    experimental_policy_weight,
    llm_signal,
    treatment_identity,
)
from backend.services.market_service import _python_select_markets
from backend.services.llm_service import _bounded_1x2_integrity


def _poisson() -> dict:
    return {
        "p1x2": {"home": 60.0, "draw": 25.0, "away": 15.0},
        "p_btts": {"yes": 50.0},
        "ou_table": {"1.5": 70.0, "2.5": 45.0, "3.5": 22.0},
        "at_table": {}, "ah_table": {}, "eu_table": {},
        "lambda_home": 1.8, "lambda_away": 1.1,
        "expected_margin": 0.7,
        "top_scores": [{"score": "1-0", "prob_pct": 20.0}],
        "p_1_1_pct": 8.0,
    }


def _select(*, llm_pick: str = "", n_matches: int = 30) -> dict:
    return _python_select_markets(
        poisson_data=_poisson(), market_odds=None, h2h=[],
        turn1_verdict="Home advantage", turn1_1x2=llm_pick,
        turn1_1x2_conv="strong", home_team="Home", away_team="Away",
        match_league="Premier League", n_home_matches=n_matches,
        n_away_matches=n_matches, one_x_two_policy_mode="bounded",
    )["1x2"]


def test_bounded_signal_never_changes_python_direction_or_probability():
    base = _select()
    agree = _select(llm_pick="Home")
    disagree = _select(llm_pick="Away")

    for result in (base, agree, disagree):
        assert result["prediction"] == "Home"
        assert result["model_probability"] == 0.60
        assert result["selection_authority"] == "python_deterministic"

    assert base["llm_signal"] == "unavailable"
    assert agree["llm_signal"] == "agree"
    assert disagree["llm_signal"] == "disagree"
    assert agree["confidence"] == base["confidence"] + 0.015
    assert disagree["confidence"] == base["confidence"] - 0.015


def test_bounded_delta_stays_bounded_after_early_season_cap_removal():
    """Cap early-season 0.60 DICABUT (permintaan operator, 2026-10-14) — n_matches=3
    tak lagi memaksa confidence ≤0.60; yang tersisa adalah bound delta LLM: 0.015.

    Versi lama (`..._cannot_bypass_early_season_cap`) menguji cap yang kini tak ada;
    menahannya berarti mengunci perilaku yang sengaja dihapus.
    """
    import pytest

    base = _select(n_matches=3)
    agree = _select(llm_pick="Home", n_matches=3)

    assert base["prediction"] == agree["prediction"] == "Home"
    assert agree["confidence"] > 0.60          # cap lama sudah tidak menggigit
    assert agree["confidence"] == pytest.approx(base["confidence"] + 0.015)
    assert agree["experimental_policy_weight_requested"] == 0.015


def test_shadow_contract_is_economically_identical_to_python_baseline():
    shared = {
        "poisson_data": _poisson(), "market_odds": None, "h2h": [],
        "turn1_verdict": "Home advantage", "turn1_1x2_conv": "strong",
        "home_team": "Home", "away_team": "Away", "match_league": "Premier League",
        "n_home_matches": 30, "n_away_matches": 30, "one_x_two_policy_mode": "bounded",
    }
    baseline = _python_select_markets(**shared, turn1_1x2="")
    llm_enabled = _python_select_markets(**shared, turn1_1x2="Away")
    assert _bounded_1x2_integrity(baseline, llm_enabled)["status"] == "VALID"


def test_bounded_policy_assignment_is_deterministic_and_shadow_stays_python_only():
    settings = Bounded1X2Settings(mode="canary", canary_percent=10.0, experimental_policy_weight=0.015, revalidated_treatment_id="known", rollout_salt="rollout-v1")
    assert deterministic_canary_assignment(12345, 10.0) == deterministic_canary_assignment(12345, 10.0)
    shadow = Bounded1X2Settings(mode="shadow", canary_percent=10.0, experimental_policy_weight=0.015, revalidated_treatment_id=None, rollout_salt="rollout-v1")
    assert active_arm(shadow, 12345, treatment_id="known") == ("python_base", False, "SHADOW_NO_POLICY_EFFECT")
    assert active_arm(Bounded1X2Settings(mode="full", canary_percent=10.0, experimental_policy_weight=0.015, revalidated_treatment_id="known", rollout_salt="rollout-v1"), 12345, treatment_id="known") == ("bounded", True, None)
    assert active_arm(Bounded1X2Settings(mode="full", canary_percent=10.0, experimental_policy_weight=0.015, revalidated_treatment_id="known", rollout_salt="rollout-v1"), 12345, treatment_id="changed")[2] == "TREATMENT_REVALIDATION_REQUIRED"


def test_raw_signal_is_distinct_from_the_experimental_policy_weight():
    assert llm_signal(llm_pick="Home", python_pick="Home", available=True) == "agree"
    assert llm_signal(llm_pick="Away", python_pick="Home", available=True) == "disagree"
    assert llm_signal(llm_pick="", python_pick="Home", available=False) == "unavailable"
    assert experimental_policy_weight("agree", .015) == .015
    assert experimental_policy_weight("disagree", .015) == -.015


def test_material_treatment_change_requires_revalidation():
    settings = Bounded1X2Settings(mode="full", canary_percent=10, experimental_policy_weight=.015, revalidated_treatment_id="old", rollout_salt="v1")
    changed = treatment_identity(provider="openai", requested_model="deepseek-v4-flash", response_model="deepseek-v4-flash", system_fingerprint="new", prompt_version="p2", schema_version="s1", feature_snapshot_version="f1", settings=settings)
    assert active_arm(settings, 1, treatment_id=changed["treatment_id"]) == ("python_base", False, "TREATMENT_REVALIDATION_REQUIRED")


def test_integrity_rejects_any_economic_mutation_but_allows_display_metadata():
    base = {"1x2": {"prediction": "Home", "model_probability": .6, "confidence": .62}, "best_bet": {"market": "btts"}, "btts": {"prediction": "Yes", "edge": 3}}
    allowed = {"1x2": {"prediction": "Home", "model_probability": .6, "confidence": .635, "llm_signal": "agree", "experimental_policy_weight_applied": .015}, "best_bet": {"market": "btts"}, "btts": {"prediction": "Yes", "edge": 3}}
    assert _bounded_1x2_integrity(base, allowed)["status"] == "VALID"
    mutated = {**allowed, "best_bet": {"market": "1x2"}}
    assert _bounded_1x2_integrity(base, mutated)["status"] == "BOUNDED_MUTATION_VIOLATION"
