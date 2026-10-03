"""Metrik ekonomi AH: EV settlement pada exact quote (unit return per stake)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import backend.services.market_service as ms

STRONG_TABLE = {
    "-1.50": 45.0, "-1.25": 55.0, "-1.00": 62.0, "-0.75": 68.0,
    "-0.50": 74.0, "-0.25": 80.0, "+0.00": 85.0, "+0.25": 89.0,
    "+0.50": 92.0, "+0.75": 95.0,
}
STRONG_MARGIN_DIST = {
    "-3": 0.01, "-2": 0.03, "-1": 0.10, "0": 0.18, "1": 0.24,
    "2": 0.24, "3": 0.14, "4": 0.06,
}
LADDER = [{"line": -0.50, "home": 1.95, "away": 1.90, "implied_home": 0.513, "implied_away": 0.487}]


def _ah(market_odds):
    poisson = {
        "p1x2": {"home": 70.0, "draw": 18.0, "away": 12.0},
        "p_btts": {"yes": 45.0},
        "ou_table": {"1.5": 85.0, "2.5": 62.0, "3.5": 30.0},
        "at_table": {}, "ah_table": STRONG_TABLE, "eu_table": {},
        "lambda_home": 2.4, "lambda_away": 0.6,
        "expected_margin": 1.40,
        "margin_distribution": STRONG_MARGIN_DIST,
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}],
        "p_1_1_pct": 10.0,
    }
    return ms._python_select_markets(
        poisson_data=poisson, market_odds=market_odds,
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship", n_home_matches=20, n_away_matches=20,
    )["asian_handicap"]


def test_settlement_ev_matches_granular_settlement_at_quote():
    from backend.core.prediction.ah_margin_surface import settlement_probabilities, _expected_profit

    r = _ah({"spreads_lines": LADDER})
    assert r["entry_odds"] is not None
    probs = settlement_probabilities(STRONG_MARGIN_DIST, r["side"], float(r["line"]))
    expected = round(_expected_profit(probs, float(r["entry_odds"])), 4)
    assert r["settlement_ev"] == expected
    assert r["settlement_ev_unit"] == "unit_return_per_stake"
    assert r["settlement_ev_metric"] == "exact_quote_granular_settlement_v1"


def test_settlement_ev_none_without_exact_quote():
    r = _ah(None)
    assert r["entry_odds"] is None
    assert r["settlement_ev"] is None
