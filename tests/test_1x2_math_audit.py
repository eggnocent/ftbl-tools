"""Mathematical contracts for the Python-authoritative 1X2 score engine."""
from __future__ import annotations

import math
from unittest.mock import patch

import pytest

from backend.core.math.ensemble import _compute_ensemble_markets
from backend.core.math.poisson import _dixon_coles_tau
from backend.core.prediction.lambda_computer import compute_legacy_lambda
from backend.core.prediction.seasonal_stats_blend import blend_lambda_inputs


FIXED_RHO = (-0.0257, 0.0886)


def _markets(home: float, away: float, *, cup: bool = False) -> dict:
    with patch("backend.core.math.dc_fit.load_dc_rho", return_value=FIXED_RHO):
        return _compute_ensemble_markets(home, away, is_cup=cup)


@pytest.mark.parametrize("bad", [-0.01, math.nan, math.inf, -math.inf, 120.0, True])
def test_expected_goals_unit_contract_rejects_invalid_or_misscaled_values(bad):
    with pytest.raises(ValueError):
        _compute_ensemble_markets(bad, 1.0)


@pytest.mark.parametrize("bad", [-0.01, math.nan, math.inf, True])
def test_goal_variance_unit_contract_rejects_invalid_values(bad):
    with pytest.raises(ValueError):
        _compute_ensemble_markets(1.0, 1.0, var_home=bad, var_away=2.0)


@pytest.mark.parametrize(
    ("home", "away"),
    [(0.0, 0.0), (1e-8, 1.2), (0.2, 0.2), (1.2, 1.2), (2.5, 0.5), (4.0, 4.0)],
)
def test_edge_cases_are_finite_non_negative_and_normalized(home, away):
    result = _markets(home, away, cup=(home == away == 4.0))
    exact = result["p1x2_exact"]
    audit = result["score_matrix_audit"]

    assert all(math.isfinite(value) and 0.0 <= value <= 1.0 for value in exact.values())
    assert sum(exact.values()) == pytest.approx(1.0, abs=1e-12)
    assert sum(result["p1x2"].values()) == pytest.approx(100.0, abs=1e-12)
    assert audit["normalized_mass"] == pytest.approx(1.0, abs=1e-12)
    assert audit["minimum_cell_before_normalization"] >= 0.0


def test_high_lambda_support_does_not_renormalize_a_large_truncated_tail():
    result = _markets(4.0, 4.0, cup=True)
    audit = result["score_matrix_audit"]

    assert audit["home_support_max_goal"] > 6
    assert audit["away_support_max_goal"] > 6
    assert audit["poisson_mass_before_dc"] > 1.0 - 1e-9


def test_dixon_coles_known_cells_and_extreme_rho_projection():
    assert _dixon_coles_tau(0, 0, 1.2, 0.8, 0.10) == pytest.approx(0.904)
    assert _dixon_coles_tau(1, 0, 1.2, 0.8, 0.10) == pytest.approx(1.08)
    assert _dixon_coles_tau(0, 1, 1.2, 0.8, 0.10) == pytest.approx(1.12)
    assert _dixon_coles_tau(1, 1, 1.2, 0.8, 0.10) == pytest.approx(0.90)

    # rho=0.0886 is invalid at lambda=4/4 because raw tau(0,0)<0.
    # The score boundary projects rho to the admissible interval.
    result = _markets(4.0, 4.0, cup=True)
    audit = result["score_matrix_audit"]
    assert audit["dc_rho_requested"] == pytest.approx(0.0886)
    assert audit["dc_rho_effective"] < 1.0 / 16.0
    assert audit["dc_rho_clipped"] is True
    assert _dixon_coles_tau(0, 0, 4.0, 4.0, 0.0886) >= 0.0


def test_home_and_away_win_probabilities_are_monotonic_in_own_lambda():
    home_probs = [_markets(value, 1.2)["p1x2_exact"]["home"] for value in (0.2, 0.5, 1.2, 2.5, 4.0)]
    away_probs = [_markets(1.2, value)["p1x2_exact"]["away"] for value in (0.2, 0.5, 1.2, 2.5, 4.0)]

    assert home_probs == sorted(home_probs)
    assert away_probs == sorted(away_probs)


def test_symmetric_lambdas_produce_symmetric_home_and_away_probabilities():
    for value in (0.2, 1.2, 4.0):
        result = _markets(value, value, cup=(value == 4.0))
        assert result["p1x2_exact"]["home"] == pytest.approx(
            result["p1x2_exact"]["away"], abs=1e-12
        )
        assert result["p1x2"]["home"] == result["p1x2"]["away"]


def test_lower_equal_lambdas_increase_draw_probability():
    assert _markets(0.2, 0.2)["p1x2_exact"]["draw"] > _markets(1.2, 1.2)["p1x2_exact"]["draw"]


def test_l5_is_applied_once_as_momentum_not_selected_as_base():
    home = {
        "xg_home_pm": 1.0,
        "xg_per_match": 1.0,
        "xg_home_last5": 1.2,
        "seasonal_blend": {"recent_xg": {"available": True}},
    }
    away = {
        "xg_away_pm": 1.0,
        "xg_per_match": 1.0,
        "xg_away_last5": 1.0,
        "seasonal_blend": {"recent_xg": {"available": True}},
    }

    lam_home, lam_away, meta = compute_legacy_lambda(
        home, away, "Test League", include_trace=True
    )

    assert meta["steps"][0]["source_home"] == "xg_home_pm"
    assert lam_home == pytest.approx(1.06)
    assert lam_away == pytest.approx(1.0)


def test_production_prediction_path_uses_the_same_once_only_l5_contract():
    from backend.services.llm_service import predict_match

    home = {
        "league": "Test League",
        "xg_home_pm": 1.0,
        "xg_per_match": 1.0,
        "xg_home_last5": 1.2,
        "seasonal_blend": {"recent_xg": {"available": True}},
    }
    away = {
        "league": "Test League",
        "xg_away_pm": 1.0,
        "xg_per_match": 1.0,
        "xg_away_last5": 1.0,
        "seasonal_blend": {"recent_xg": {"available": True}},
    }
    selector_result = {"1x2": {"prediction": "Home"}}
    selector_debug = {"turn1": "", "turn2": ""}

    with patch("backend.services.llm_service._react_predict", return_value=(selector_result, selector_debug)):
        result = predict_match(
            "Home", "Away", home, away, [],
            use_llm_turn1=False,
            match_league="Test League",
            prediction_id="math-audit-l5-once",
        )

    assert result["poisson_probs"]["lambda_home"] == pytest.approx(1.06)
    assert result["poisson_probs"]["lambda_away"] == pytest.approx(1.0)


def test_missing_prior_season_renormalizes_to_available_current_metric():
    result = blend_lambda_inputs(
        {"xg_per_match": 1.7},
        None,
        completed_matches=0,
        prior_source=None,
    )

    assert result["xg_per_match"] == pytest.approx(1.7)
    assert result["seasonal_blend"]["metrics"]["xg_per_match"] == "current_only"


@pytest.mark.parametrize(
    ("name", "home", "away", "cup", "expected"),
    [
        ("even", 1.2, 1.2, False, {"home": 35.8, "draw": 28.4, "away": 35.8}),
        ("strong_home", 2.5, 0.5, False, {"home": 80.9, "draw": 13.8, "away": 5.3}),
        ("strong_away", 0.5, 2.5, False, {"home": 5.3, "draw": 13.8, "away": 80.9}),
        ("low_scoring", 0.4, 0.4, False, {"home": 23.6, "draw": 52.8, "away": 23.6}),
        ("high_scoring", 2.2, 1.8, False, {"home": 47.3, "draw": 20.7, "away": 32.0}),
        ("cup_cross_league", 1.209, 0.99, True, {"home": 42.2, "draw": 26.6, "away": 31.2}),
    ],
)
def test_golden_1x2_fixtures_are_database_independent(name, home, away, cup, expected):
    result = _markets(home, away, cup=cup)
    assert result["lambda_home"] == round(home, 2)
    assert result["lambda_away"] == round(away, 2)
    assert result["p1x2"] == expected


def test_dixon_coles_effect_is_low_score_correction_not_large_unexplained_swing():
    with patch("backend.core.math.dc_fit.load_dc_rho", return_value=(0.0, 0.0)):
        poisson = _compute_ensemble_markets(0.4, 0.4)["p1x2_exact"]
    corrected = _markets(0.4, 0.4)["p1x2_exact"]

    deltas = {key: corrected[key] - poisson[key] for key in poisson}
    assert max(abs(value) for value in deltas.values()) < 0.02
    assert sum(deltas.values()) == pytest.approx(0.0, abs=1e-12)
