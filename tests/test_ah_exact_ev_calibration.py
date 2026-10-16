"""Exact AH payoff, frozen shadow diagnostics, and chronological fit boundary."""

from __future__ import annotations

import pytest

from backend.core.prediction.ah_ev_calibration import (
    build_exact_ev_diagnostic,
    exact_settlement_ev,
    quarter_ev_from_three_way,
)
from backend.core.prediction.ah_margin_surface import settlement_probabilities
from backend.tools.calibrate_ah_exact_ev import build_report


def test_quarter_three_way_ev_matches_granular_settlement_for_both_sides():
    margins = {"1": 0.30, "0": 0.25, "-1": 0.45}
    three_way = {"home": 0.30, "draw": 0.25, "away": 0.45}
    for side in ("Home", "Away"):
        for line in (-0.25, 0.25):
            granular = settlement_probabilities(margins, side, line)
            assert quarter_ev_from_three_way(side, line, 3.0, three_way) == pytest.approx(
                exact_settlement_ev(granular, 3.0)
            )


def test_shadow_calibration_uses_same_selected_quote_and_never_changes_decision():
    result = {"poisson_probs": {"margin_distribution": {"1": 0.30, "0": 0.25, "-1": 0.45}}}
    market = {"h2h": {"implied_home": 0.25, "implied_draw": 0.25, "implied_away": 0.50}}

    diagnostic = build_exact_ev_diagnostic(
        result=result, market_odds=market, side="Home", line=-0.25, entry_odds=3.0
    )

    assert diagnostic["status"] == "AVAILABLE"
    assert diagnostic["decision_use"] == "SHADOW_ONLY"
    assert diagnostic["model_ev"] == pytest.approx(0.025)
    assert diagnostic["market_anchor_ev"] == pytest.approx(-0.125)
    assert diagnostic["calibrated_ev"] == pytest.approx(-0.125)
    assert diagnostic["entry_odds"] == 3.0
    assert result == {"poisson_probs": {"margin_distribution": {"1": 0.30, "0": 0.25, "-1": 0.45}}}


def test_weight_fit_does_not_learn_from_later_holdout():
    def row(date: str, actual: int) -> dict:
        return {
            "match_date": date, "entry_odds": 2.0, "is_gated": False,
            "model": {"home": 0.8, "draw": 0.1, "away": 0.1},
            "market": {"home": 0.1, "draw": 0.1, "away": 0.8},
            "actual": actual, "profit_units": 1.0 if actual == 0 else -1.0,
            "model_ev": 0.7, "market_ev": -0.7,
            "physical_quote_verified": True, "effective_cover_difference": 0.0,
        }

    rows = [row("2026-08-20", 2) for _ in range(4)] + [row("2026-09-20", 0) for _ in range(4)]
    report = build_report(rows, {})

    assert report["fitted_model_weight"] == 0.0
    assert report["groups"]["train"]["raw_model"]["n"] == 4
    assert report["groups"]["holdout"]["raw_model"]["n"] == 4
    assert (report["groups"]["holdout"]["raw_model"]["log_loss"]
            < report["groups"]["holdout"]["fitted_blend"]["log_loss"])
