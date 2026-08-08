import pytest


def _margin_distribution():
    return {-1: 0.20, 0: 0.30, 1: 0.35, 2: 0.15}


def _odds():
    return {
        "fetched_at": "2026-08-08T10:00:00",
        "spreads_lines": [
            {
                "line": -0.25,
                "home": 2.10,
                "away": 1.75,
                "implied_home": 0.46,
                "implied_away": 0.54,
            },
            {
                "line": -0.50,
                "home": 2.40,
                "away": 1.55,
                "implied_home": 0.40,
                "implied_away": 0.60,
            },
        ],
    }


def test_margin_surface_preserves_mass_and_granular_quarter_settlement():
    from backend.core.prediction.ah_margin_surface import (
        build_margin_surface,
        settlement_probabilities,
    )

    result = settlement_probabilities(_margin_distribution(), "Home", -0.25)
    assert result == {
        "win": pytest.approx(0.50),
        "half_win": pytest.approx(0.0),
        "push": pytest.approx(0.0),
        "half_loss": pytest.approx(0.30),
        "loss": pytest.approx(0.20),
    }

    surface = build_margin_surface(_margin_distribution(), lines=[-0.25, -0.50])
    assert sum(_margin_distribution().values()) == pytest.approx(1.0)
    assert set(surface) == {"Home -0.25", "Home -0.50", "Away +0.25", "Away +0.50"}


def test_price_aware_selector_uses_exact_quote_and_expected_profit():
    from backend.core.prediction.ah_margin_surface import select_price_aware_ah

    result = select_price_aware_ah(
        _margin_distribution(),
        _odds(),
        min_edge=0.0,
        min_expected_profit=0.0,
    )

    assert result["used_for_final_prediction"] is False
    assert result["production_write"] is False
    assert result["best_candidate"] is not None
    assert result["best_candidate"]["quote_bound"] is True
    assert result["best_candidate"]["raw_odds"] in {2.10, 1.75, 2.40, 1.55}
    assert all(candidate["quote_bound"] for candidate in result["candidates"])


def test_price_aware_selector_does_not_treat_interpolation_as_executable():
    from backend.core.prediction.ah_margin_surface import select_price_aware_ah

    result = select_price_aware_ah(
        _margin_distribution(),
        {
            "spreads": {"line": -0.25, "implied_home": 0.46, "implied_away": 0.54},
            "spreads_lines": [],
        },
        min_edge=0.0,
        min_expected_profit=-1.0,
    )

    assert result["best_candidate"] is None
    assert result["ineligible_reasons"] == {"RAW_ODDS_NOT_BOUND": 1}


def test_shadow_probability_engine_exposes_full_margin_surface():
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2

    result = build_shadow_probabilities_v2(
        1.35,
        0.85,
        match_context={"is_nt": False, "is_cup": False, "league": "Test League"},
    )

    assert result["margin_distribution"]
    assert sum(result["margin_distribution"].values()) == pytest.approx(1.0, abs=0.015)
    assert result["metadata"]["margin_surface"] == "full_score_matrix"
