"""P1-B mathematical contracts for the legacy goals/xG OffEff adjustment."""
from __future__ import annotations

import math
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from backend.core.math.ensemble import _compute_ensemble_markets
from backend.core.prediction.lambda_computer import compute_legacy_lambda
from backend.core.prediction.offensive_efficiency import (
    OFFEFF_LOWER_CLAMP,
    OFFEFF_UPPER_CLAMP,
    evaluate_offensive_efficiency,
)


@pytest.mark.parametrize(
    ("xg", "goals", "expected_raw", "expected_factor", "expected_lambda"),
    [
        (1.00, 1.00, 1.00, 1.00, 1.000),
        (1.00, 1.20, 1.20, 1.20, 1.200),
        (1.50, 1.00, 1.00 / 1.50, 0.82, 1.230),
        (0.70, 1.20, 1.20 / 0.70, 1.22, 0.854),
    ],
)
def test_offeff_golden_ratio_and_lambda_examples(
    xg, goals, expected_raw, expected_factor, expected_lambda,
):
    result = evaluate_offensive_efficiency(goals, xg)
    assert result.raw_factor == pytest.approx(expected_raw)
    assert result.factor == pytest.approx(expected_factor)

    home = {"xg_per_match": xg, "xg_home_pm": xg, "avg_goals_for": goals}
    away = {"xg_per_match": 1.1, "xg_away_pm": 1.1, "avg_goals_for": 1.1}
    lambda_home, _, _ = compute_legacy_lambda(home, away, "Test League")
    assert lambda_home == pytest.approx(expected_lambda)


@pytest.mark.parametrize(
    ("ratio", "should_apply"),
    [
        (0.949, True),
        (0.950, False),
        (0.951, False),
        (1.049, False),
        (1.050, False),
        (1.051, True),
    ],
)
def test_offeff_activation_is_strictly_outside_five_percent(ratio, should_apply):
    result = evaluate_offensive_efficiency(ratio, 1.0)
    assert result.applied is should_apply


@pytest.mark.parametrize(
    ("goals", "xg", "reason"),
    [
        (None, 1.0, "OFFEFF_NONFINITE_OR_MISSING"),
        (1.0, None, "OFFEFF_NONFINITE_OR_MISSING"),
        (math.nan, 1.0, "OFFEFF_NONFINITE_OR_MISSING"),
        (1.0, math.inf, "OFFEFF_NONFINITE_OR_MISSING"),
        (1.0, 0.0, "OFFEFF_XG_DENOMINATOR_TOO_SMALL"),
        (1.0, 0.01, "OFFEFF_XG_DENOMINATOR_TOO_SMALL"),
    ],
)
def test_offeff_invalid_or_tiny_denominator_is_neutral(goals, xg, reason):
    result = evaluate_offensive_efficiency(goals, xg)
    assert result.factor == 1.0
    assert result.applied is False
    assert result.reason == reason


def test_offeff_coverage_mismatch_is_neutral():
    # Southampton replay: goals averaged over 19 score matches, xG over only
    # 11 xG matches.  The ratio compares two different samples and is invalid.
    result = evaluate_offensive_efficiency(2.2105, 1.6127, score_matches=19, xg_matches=11)
    assert result.factor == 1.0
    assert result.applied is False
    assert result.reason == "OFFEFF_COVERAGE_MISMATCH"


def test_offeff_coverage_comparable_still_applies():
    # Full xG coverage: the same 19 matches back both rates, so the adjustment
    # must still fire (a healthy control, not a false disable).
    result = evaluate_offensive_efficiency(1.5, 1.0, score_matches=19, xg_matches=19)
    assert result.applied is True
    assert result.factor == pytest.approx(1.22)


def test_offeff_coverage_unknown_preserves_legacy():
    # Without sample sizes the guard must not change the frozen behaviour.
    result = evaluate_offensive_efficiency(1.5, 1.0)
    assert result.applied is True
    assert result.factor == pytest.approx(1.22)


def test_lambda_computer_offeff_skipped_on_coverage_mismatch():
    from backend.core.prediction.lambda_computer import compute_legacy_lambda

    home = {"xg_per_match": 1.5, "avg_goals_for": 2.2105,
            "matches_played": 19, "_current_xg_matches": 11}
    away = {"xg_per_match": 1.1, "avg_goals_for": 1.1}
    _, _, meta = compute_legacy_lambda(home, away, "Test League")
    assert not any(step["name"].startswith("off_eff") for step in meta["steps"])
    assert "OFFEFF_COVERAGE_MISMATCH" in meta["warnings"]


def test_offeff_clamps_are_almost_reciprocal_in_log_space():
    assert OFFEFF_LOWER_CLAMP == pytest.approx(1.0 / OFFEFF_UPPER_CLAMP, abs=0.0004)


def test_offeff_is_not_applied_when_opponent_adjusted_lambda_exists():
    home = {"adj_lambda": 1.4, "xg_per_match": 1.0, "avg_goals_for": 2.0}
    away = {"adj_lambda": 1.1, "xg_per_match": 1.0, "avg_goals_for": 1.0}
    lambda_home, lambda_away, meta = compute_legacy_lambda(home, away, "Test League")
    assert (lambda_home, lambda_away) == pytest.approx((1.4, 1.1))
    assert not any(step["name"].startswith("off_eff") for step in meta["steps"])


def test_offeff_league_eff_scale_cancels_algebraically_when_both_xg_rates_scale():
    # λ_before = e * venue_xG and factor = goals / (e * overall_xG).
    # Therefore λ_after = venue_xG * goals / overall_xG: e cancels exactly.
    venue_xg, overall_xg, goals, league_eff = 1.40, 1.20, 1.50, 0.90
    unscaled = venue_xg * (goals / overall_xg)
    scaled = (league_eff * venue_xg) * (goals / (league_eff * overall_xg))
    assert scaled == pytest.approx(unscaled)


def test_offeff_sensitivity_is_large_relative_to_llm_caps_but_probability_is_normalized():
    baseline = _compute_ensemble_markets(1.40, 1.10)["p1x2_exact"]
    low = _compute_ensemble_markets(1.40 * OFFEFF_LOWER_CLAMP, 1.10)["p1x2_exact"]
    high = _compute_ensemble_markets(1.40 * OFFEFF_UPPER_CLAMP, 1.10)["p1x2_exact"]

    assert sum(baseline.values()) == pytest.approx(1.0, abs=1e-12)
    assert sum(low.values()) == pytest.approx(1.0, abs=1e-12)
    assert sum(high.values()) == pytest.approx(1.0, abs=1e-12)
    # Full OffEff cap moves P(Home) by ~7.0 percentage points each direction,
    # much larger than a 0.5–1.0 percentage-point bounded LLM probability move.
    assert high["home"] - low["home"] > 0.14


@pytest.mark.parametrize("goals,xg", [(math.nan, 1.0), (1.0, math.inf), (1.0, 0.01)])
def test_runtime_offeff_invalid_inputs_cannot_mutate_production_lambda(goals, xg):
    """The production lambda path shares the canonical finite-input guard."""
    from backend.services.llm_service import predict_match

    home = {
        "league": "Test League",
        "xg_home_pm": 1.4,
        "xg_per_match": xg,
        "avg_goals_for": goals,
    }
    away = {"league": "Test League", "xg_away_pm": 1.1, "xg_per_match": 1.1,
            "avg_goals_for": 1.1}
    result = predict_match(
        "Home", "Away", home, away, [], use_llm_turn1=False,
        match_league="Test League", prediction_id="offeff-runtime-invalid",
    )
    assert result["poisson_probs"]["lambda_home"] == pytest.approx(1.4)


def test_runtime_offeff_coverage_mismatch_cannot_mutate_production_lambda():
    """Production λ must not apply OffEff when goals and xG use different samples."""
    from backend.services.llm_service import predict_match

    home = {
        "league": "Test League",
        "xg_home_pm": 1.4,
        "xg_per_match": 1.6127,
        "avg_goals_for": 2.2105,
        "matches_played": 19,
        "_current_xg_matches": 11,
    }
    away = {"league": "Test League", "xg_away_pm": 1.1, "xg_per_match": 1.1,
            "avg_goals_for": 1.1}
    result = predict_match(
        "Home", "Away", home, away, [], use_llm_turn1=False,
        match_league="Test League", prediction_id="offeff-coverage-mismatch",
    )
    # Without the guard, factor 1.22 would lift this to 1.4 * 1.22 = 1.708.
    assert result["poisson_probs"]["lambda_home"] == pytest.approx(1.4)


def test_pit_adapter_passes_only_asof_goals_and_xg_into_offeff():
    from backend.core.prediction import pit_lambda_adapter as adapter

    match = MagicMock(
        id=99,
        home_team="Home",
        away_team="Away",
        league="Test League",
        match_date=datetime(2026, 8, 10, 12),
    )
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = match
    asof = {"available": True, "n_matches": 9, "goals_for_mean": 1.25, "goals_against_mean": 1.0}
    synthetic_xg = {"xg_available": True, "n_matches": 9, "xg_for_mean": 1.10,
                    "xg_against_mean": 0.90, "source": "MATCH_LEVEL_XG_PRIOR_ONLY"}
    captured = {}

    def _lambda(home, away, *_args, **_kwargs):
        captured["home"] = home
        captured["away"] = away
        return 1.1, 0.9, {"warnings": [], "steps": []}

    with patch("backend.tools.materialize_shadow_prediction_snapshot._enrich_stats_for_match", return_value=({}, {})), \
         patch("backend.core.prediction.pit_team_stats.build_team_stats_asof", return_value=asof), \
         patch("backend.core.prediction.pit_team_stats.build_team_variance_asof", return_value={"variance_available": False}), \
         patch("backend.core.prediction.pit_xg_adapter.build_synthetic_xg_asof", return_value=synthetic_xg), \
         patch("backend.core.prediction.lambda_computer.compute_legacy_lambda", side_effect=_lambda), \
         patch("backend.services.odds_service.get_odds_summary", return_value={}):
        out = adapter.compute_production_compatible_lambda_pit(db, 99, cutoff_at=match.match_date)

    assert out["available"] is True
    assert captured["home"]["avg_goals_for"] == 1.25
    assert captured["home"]["xg_per_match"] == 1.10
    assert captured["away"]["avg_goals_for"] == 1.25
    assert captured["away"]["xg_per_match"] == 1.10


def test_runtime_emits_frozen_pre_offeff_capture_without_changing_probability_math():
    from backend.services.llm_service import predict_match

    result = predict_match(
        "Home", "Away",
        {"league": "Test League", "xg_home_pm": 1.4, "xg_per_match": 1.0,
         "avg_goals_for": 1.2, "matches_played": 12,
         "_offeff_pit_capture": {"overall_xg_pm_pre_leagueeff": 1.0, "league_eff_factor": None}},
        {"league": "Test League", "xg_away_pm": 1.1, "xg_per_match": 1.1,
         "avg_goals_for": 1.1, "matches_played": 12,
         "_offeff_pit_capture": {"overall_xg_pm_pre_leagueeff": 1.1, "league_eff_factor": None}},
        [], use_llm_turn1=False, match_league="Test League",
        prediction_id="offeff-pit-capture", prediction_as_of="2025-01-01T00:00:00",
        kickoff_at=datetime(2025, 1, 1, 12),
    )
    capture = result["poisson_probs"]["offeff_pit_v1"]
    assert capture["pre_offeff_lambda_home"] == pytest.approx(1.4)
    assert capture["home"]["overall_goals_pm"] == pytest.approx(1.2)
    assert capture["home"]["current_clipped_factor"] == pytest.approx(1.2)
    assert capture["final_p1x2_exact"] == result["poisson_probs"]["p1x2_exact"]
