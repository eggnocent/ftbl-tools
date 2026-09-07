"""Executable contracts for the 1X2 result exposed by the market selector."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.services.market_service import _python_select_markets
from backend.services.odds_service import _parse_model_prob


def _poisson(p1x2: dict[str, float]) -> dict:
    return {
        "p1x2": p1x2,
        "p_btts": {"yes": 50.0},
        "ou_table": {"1.5": 70.0, "2.5": 45.0, "3.5": 22.0},
        "at_table": {},
        "ah_table": {},
        "eu_table": {},
        "lambda_home": 0.35,
        "lambda_away": 0.45,
        "expected_margin": -0.10,
        "top_scores": [{"score": "0-0", "prob_pct": 42.0}],
        "p_1_1_pct": 8.0,
    }


def _markets(p1x2: dict[str, float], **kwargs) -> dict:
    call = {
        "poisson_data": _poisson(p1x2),
        "market_odds": None,
        "h2h": [],
        "turn1_verdict": "",
        "home_team": "Home",
        "away_team": "Away",
        "match_league": "Premier League",
        "n_home_matches": 30,
        "n_away_matches": 30,
        # These are regression contracts for the explicitly requested legacy
        # hybrid counterfactual.  Production callers default to bounded
        # Python-authoritative selection.
        "one_x_two_policy_mode": "legacy",
        "legacy_diagnostic_authorized": True,
    }
    call.update(kwargs)
    return _python_select_markets(**call)


def _select(p1x2: dict[str, float], **kwargs) -> dict:
    return _markets(p1x2, **kwargs)["1x2"]


def test_draw_top_model_is_not_reclassified_as_away_scenario_d():
    """A draw-leading 1X2 model must never be treated as an Away model pick.

    The probabilities are a known ensemble output for lambda_home=0.35 and
    lambda_away=0.45.  A lean LLM draw must remain Draw even when the verdict
    text happens to be categorised as strong.
    """
    result = _select(
        {"home": 20.1, "draw": 52.7, "away": 27.3},
        turn1_1x2="Draw",
        turn1_1x2_conv="lean",
        turn1_verdict="strong tactical edge",
    )

    assert result["prediction"] == "Draw"
    assert "[SCENARIO_D]" not in result["reasoning"]


def test_draw_tie_uses_draw_tiebreak_for_fallback_and_reasoning():
    """A rounded Home/Draw tie must not report Home while returning Draw."""
    result = _select({"home": 44.4, "draw": 44.4, "away": 11.2})

    assert result["prediction"] == "Draw"
    assert "Poi=Draw [LLM_OFF]" in result["reasoning"]


def test_draw_tie_classifies_llm_draw_as_agreement():
    result = _select(
        {"home": 44.4, "draw": 44.4, "away": 11.2},
        turn1_1x2="Draw",
    )

    assert result["prediction"] == "Draw"
    assert "Poi=Draw [AGREE]" in result["reasoning"]


def test_draw_top_1x2_fix_keeps_handicap_side_policies_independent():
    """AH follows margin and EU follows the Home/Away side, not 1X2 Draw.

    ``expected_margin`` is -0.10, so the margin points at Away.  Under
    ``model_margin_direction_v1`` (2026-09-07) AH backs that side directly; the
    retired rule reversed to Home whenever ``|margin| < 0.50``.  The contract
    being asserted is unchanged -- neither handicap market inherits the 1X2
    ``Draw`` pick -- only the side the margin rule now produces.
    """
    kwargs = dict(
        turn1_1x2="Draw",
        turn1_1x2_conv="lean",
        turn1_verdict="strong tactical edge",
    )
    markets = _markets({"home": 20.1, "draw": 52.7, "away": 27.3}, **kwargs)

    assert markets["1x2"]["prediction"] == "Draw"
    assert markets["asian_handicap"]["side"] == "Away"
    assert markets["eu_handicap"]["side"] == "Away"

    # Both handicaps now track team strength, so agreement alone no longer
    # proves they are separate policies.  The retired arm still splits them,
    # and replaying it keeps that discriminative control alive: a refactor that
    # collapsed AH into the EU/1X2 side would go unnoticed without it.
    legacy = _markets(
        {"home": 20.1, "draw": 52.7, "away": 27.3},
        ah_direction_policy="legacy_underdog_diagnostic",
        **kwargs,
    )
    assert legacy["asian_handicap"]["side"] == "Home"
    assert legacy["eu_handicap"]["side"] == "Away"


def test_away_top_model_retains_lean_draw_scenario_d_policy():
    """The correction must not remove Scenario D when Away is truly the argmax."""
    result = _select(
        {"home": 20.0, "draw": 25.0, "away": 55.0},
        turn1_1x2="Draw",
        turn1_1x2_conv="lean",
        turn1_verdict="strong tactical edge",
    )

    assert result["prediction"] == "Away"
    assert "[SCENARIO_D]" in result["reasoning"]


def test_early_season_keeps_model_probability_but_caps_confidence():
    """P(Home) remains observable while early-season risk limits confidence."""
    result = _select(
        {"home": 90.0, "draw": 5.0, "away": 5.0},
        n_home_matches=3,
        n_away_matches=3,
    )

    assert result["model_probability"] == pytest.approx(0.90)
    assert result["confidence"] <= 0.60
    assert result["raw_confidence"] <= 0.60


@pytest.mark.parametrize(
    ("context", "cap"),
    [
        ({"n_home_matches": 3, "n_away_matches": 3}, 0.60),
        ({"match_league": "FIFA World Cup", "n_home_matches": 3, "n_away_matches": 3}, 0.57),
        ({"match_league": "Unknown Test League"}, 0.62),
        ({"cup_context": {"single_match": True}}, 0.55),
        ({"match_league": "Mexican Liga BBVA MX"}, 0.60),
    ],
    ids=["early-season", "nt-sparse", "data-poor", "cup", "unreliable-warning"],
)
def test_risk_caps_never_overwrite_the_1x2_model_probability(context, cap):
    result = _select({"home": 90.0, "draw": 5.0, "away": 5.0}, **context)

    assert result["model_probability"] == pytest.approx(0.90)
    assert result["confidence"] <= cap
    assert result["raw_confidence"] <= cap


def test_value_bet_parser_uses_model_probability_not_risk_confidence():
    result = _select(
        {"home": 90.0, "draw": 5.0, "away": 5.0},
        n_home_matches=3,
        n_away_matches=3,
    )
    prediction = SimpleNamespace(
        reasoning=result["reasoning"],
        prediction_value=result["prediction"],
        prediction_type="1x2",
    )

    assert result["confidence"] == pytest.approx(0.60)
    assert _parse_model_prob(prediction) == pytest.approx(0.90)


def test_llm_boost_is_not_reported_as_applied_when_cap_absorbs_it():
    """Telemetry must distinguish an intended boost from one visible at output."""
    result = _select(
        {"home": 60.0, "draw": 25.0, "away": 15.0},
        turn1_1x2="Home",
        turn1_1x2_conv="strong",
        turn1_verdict="home advantage",
    )

    boost = result["llm_boost"]
    assert result["confidence"] == pytest.approx(0.60)
    assert boost["llm_boost_applied"] is False
    assert boost["llm_boost_blocked_reason"] == "confidence_cap"
    assert boost["confidence_after_llm_pre_cap"] == pytest.approx(0.70)
    assert boost["confidence_final"] == result["confidence"]


def test_draw_value_candidate_is_recorded_without_changing_production_pick():
    """The Home/Away-only odds flip exposes a Draw candidate as shadow data."""
    result = _select(
        {"home": 40.0, "draw": 35.0, "away": 25.0},
        market_odds={
            "h2h": {
                "implied_home": 0.55,
                "implied_draw": 0.20,
                "implied_away": 0.25,
            }
        },
    )

    assert result["prediction"] == "Home"
    shadow = result["draw_value_flip_shadow"]
    assert shadow["candidate"] == "Draw"
    assert shadow["model_probability"] == pytest.approx(0.35)
    assert shadow["edge"] == pytest.approx(15.0)
    assert shadow["reason"] == "h2h_odds_flip_home_away_only"
