"""BTTS gates are abstentions, never inverse predictions.

The former cascade turned a blocked ``Yes`` candidate into a ``No`` pick.  That
made the selector publish a direction whose own reported probability was below
50%.  A structural concern may make an opportunity ineligible, but it must not
invent evidence for the opposite event.
"""

from __future__ import annotations

import pytest

from backend.services.market_service import _python_select_markets


def _poisson(*, p_yes: float, home_win: float = 45.0, away_win: float = 27.0,
             lam_home: float = 1.4, lam_away: float = 1.2) -> dict:
    return {
        "p1x2": {"home": home_win, "draw": 100.0 - home_win - away_win, "away": away_win},
        "p_btts": {"yes": p_yes},
        "ou_table": {"1.5": 85.0, "2.5": 62.0, "3.5": 30.0},
        "at_table": {}, "ah_table": {}, "eu_table": {},
        "lambda_home": lam_home, "lambda_away": lam_away,
        "expected_margin": lam_home - lam_away,
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}],
        "p_1_1_pct": 10.0,
    }


def _select(poisson_data: dict, **kwargs) -> dict:
    defaults = {
        "market_odds": None,
        "h2h": [],
        "turn1_verdict": "",
        "home_team": "Home",
        "away_team": "Away",
        "match_league": "Premier League",
        "n_home_matches": 20,
        "n_away_matches": 20,
    }
    defaults.update(kwargs)
    return _python_select_markets(poisson_data=poisson_data, **defaults)["btts"]


@pytest.mark.parametrize(
    ("case", "poisson_data", "kwargs", "reason"),
    [
        (
            "xga_low",
            _poisson(p_yes=51.5),
            {"home_xga_pm": 0.99, "away_xga_pm": 1.24},
            "xga_low",
        ),
        (
            "form_blend",
            _poisson(p_yes=59.0),
            {
                "match_league": "Championship",
                "home_xga_pm": 0.0,
                "away_xga_pm": 0.0,
                "home_btts_rate": 0.40,
                "away_btts_rate": 0.40,
            },
            "form_blend",
        ),
        (
            "lopsided",
            _poisson(p_yes=55.0, home_win=80.0, away_win=8.0, lam_home=1.9, lam_away=0.7),
            {"home_xga_pm": 1.30, "away_xga_pm": 1.30},
            "lopsided",
        ),
    ],
)
def test_yes_blocked_by_a_structural_gate_is_explicit_no_bet(
    case: str, poisson_data: dict, kwargs: dict, reason: str,
):
    result = _select(poisson_data, **kwargs)

    assert result["prediction"] == "Yes", case
    assert result["model_pct"] > 50.0, case
    assert result["gated"] is True, case
    assert result["gate_reason"] == reason, case
    assert "[GATED:" in result["reasoning"], case


def test_a_genuine_no_direction_is_not_marked_no_bet_without_a_structural_gate():
    result = _select(
        _poisson(p_yes=44.0),
        home_xga_pm=1.0,
        away_xga_pm=1.0,
    )

    assert result["prediction"] == "No"
    assert result["model_pct"] == 56.0
    assert result["gated"] is False


def test_cross_market_conflict_abstains_without_flipping_yes_to_no():
    poisson_data = _poisson(p_yes=52.0)
    poisson_data["p_1_1_pct"] = 5.0
    # Selektor memakai kebijakan canonical (total_distribution), bukan `ou_table`
    # mentah. Distribusi ini memberi P(Over 2.5)=P(Over 3.5)=44% → line scan
    # memilih Under 2.5 (model 56%), persis skenario konflik BTTS Yes + Under 2.5.
    poisson_data["total_distribution"] = {
        "0": 0.20, "1": 0.18, "2": 0.18, "3": 0.00, "4": 0.14,
        "5": 0.10, "6": 0.07, "7": 0.05, "8": 0.04, "9": 0.02, "10": 0.02,
    }

    result = _select(
        poisson_data,
        home_xga_pm=1.4,
        away_xga_pm=1.4,
    )

    assert result["prediction"] == "Yes"
    assert result["model_pct"] == 52.0
    assert result["gated"] is True
    assert result["gate_reason"] == "cross_market"
    assert "cross→NoBet" in result["reasoning"]


def test_contra_market_conflict_abstains_without_flipping_no_to_yes():
    result = _select(
        _poisson(p_yes=40.0),
        match_league="FIFA World Cup",
        home_xga_pm=0.0,
        away_xga_pm=0.0,
        market_odds={"btts": {"implied_yes": 0.60, "implied_no": 0.40}},
    )

    assert result["prediction"] == "No"
    assert result["model_pct"] == 60.0
    assert result["gated"] is True
    assert result["gate_reason"] == "contra_market"


def test_no_bet_is_excluded_from_best_bet_selection():
    result = _python_select_markets(
        poisson_data=_poisson(
            p_yes=55.0, home_win=80.0, away_win=8.0, lam_home=1.9, lam_away=0.7,
        ),
        market_odds=None,
        h2h=[],
        turn1_verdict="",
        home_team="Home",
        away_team="Away",
        match_league="Premier League",
        home_xga_pm=1.3,
        away_xga_pm=1.3,
        n_home_matches=20,
        n_away_matches=20,
    )

    assert result["btts"]["gated"] is True
    assert result["best_bet"] is None or result["best_bet"]["market"] != "btts"
