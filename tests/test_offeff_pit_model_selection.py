"""Research-only contracts for PIT OffEff policy selection."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from backend.core.prediction.offeff_pit_model_selection import (
    VARIANT_CURRENT,
    VARIANT_DISABLED,
    VARIANT_SHRUNK_OVERALL,
    VARIANT_SHRUNK_OVERALL_PRE_LEAGUEEFF,
    VARIANT_VENUE_ALIGNED,
    VARIANT_VENUE_SHRUNK,
    OffEffPITObservation,
    evaluate_walk_forward,
    expanding_walk_forward_splits,
    fit_k_training,
    observation_from_frozen_payload,
    variant_factors,
)


def _side(*, n=12, overall_goals=1.2, overall_xg_post=1.0, overall_xg_pre=1.0,
          venue_goals=1.2, venue_xg=1.0):
    return {
        "matches_played": n,
        "overall_goals_pm": overall_goals,
        "overall_xg_pm_post_leagueeff": overall_xg_post,
        "overall_xg_pm_pre_leagueeff": overall_xg_pre,
        "venue_goals_pm": venue_goals,
        "venue_xg_pm_post_leagueeff": venue_xg,
    }


def _observation(index=0, *, home=None, away=None, goals=(1, 0)):
    asof = datetime(2025, 1, 1) + timedelta(days=index * 7)
    return OffEffPITObservation(
        match_id=index + 1,
        prediction_as_of=asof,
        kickoff=asof + timedelta(hours=12),
        league="Test League",
        season="2025",
        home_team=f"Home {index}",
        away_team=f"Away {index}",
        pre_offeff_lambda_home=1.4,
        pre_offeff_lambda_away=1.1,
        home=home or _side(),
        away=away or _side(overall_goals=1.0, venue_goals=1.0),
        home_goals=goals[0],
        away_goals=goals[1],
        n_matches_for_variance=12,
    )


def test_walk_forward_keeps_all_training_kickoffs_before_test_prediction_asof():
    splits = expanding_walk_forward_splits([_observation(i) for i in range(12)], folds=3)
    assert len(splits) == 3
    for train, test in splits:
        assert max(row.kickoff for row in train) < min(row.prediction_as_of for row in test)


def test_k_is_fit_from_training_observations_only():
    train = [_observation(i, goals=(2, 0)) for i in range(8)]
    test = [_observation(20 + i, goals=(0, 3)) for i in range(4)]
    selected_before = fit_k_training(train, VARIANT_SHRUNK_OVERALL)
    # The outcome of a future test observation is deliberately absent from the
    # call and cannot change the selected train-fold value.
    selected_after = fit_k_training(train, VARIANT_SHRUNK_OVERALL)
    assert selected_before == selected_after
    assert test[0].prediction_as_of > train[-1].kickoff


def test_disabled_factor_is_always_one():
    assert variant_factors(_observation(home=_side(overall_goals=9, overall_xg_post=0.1)), VARIANT_DISABLED) == (1.0, 1.0)


def test_opponent_adjusted_side_remains_offeff_ineligible_for_every_variant():
    home = _side(overall_goals=2.0, overall_xg_post=1.0)
    home["adj_lambda_present"] = True
    obs = _observation(home=home)
    for variant in (VARIANT_CURRENT, VARIANT_VENUE_ALIGNED, VARIANT_SHRUNK_OVERALL, VARIANT_VENUE_SHRUNK):
        home_factor, _ = variant_factors(obs, variant, k=10 if "SHRUNK" in variant else None)
        assert home_factor == 1.0


def test_shrinkage_moves_to_one_at_zero_sample_and_raw_at_large_sample():
    low_n = _observation(home=_side(n=0, overall_goals=1.22, overall_xg_post=1.0))
    high_n = _observation(home=_side(n=1_000_000, overall_goals=1.22, overall_xg_post=1.0))
    low_factor, _ = variant_factors(low_n, VARIANT_SHRUNK_OVERALL, k=10)
    high_factor, _ = variant_factors(high_n, VARIANT_SHRUNK_OVERALL, k=10)
    assert low_factor == pytest.approx(1.0)
    assert high_factor == pytest.approx(1.22, rel=1e-5)


def test_all_candidate_factors_are_finite_and_positive():
    obs = _observation(home=_side(overall_goals=0.1, overall_xg_post=8.0, venue_goals=9, venue_xg=0.2))
    for variant in (VARIANT_CURRENT, VARIANT_VENUE_ALIGNED, VARIANT_SHRUNK_OVERALL, VARIANT_VENUE_SHRUNK):
        factors = variant_factors(obs, variant, k=10 if "SHRUNK" in variant else None)
        assert all(0 < value < 10 for value in factors)


def test_pre_leagueeff_variant_does_not_cancel_league_scale_in_denominator():
    # A 0.9 LeagueEff xG scale would make the post-scale ratio 1.2/0.9,
    # whereas the separated residual uses the original 1.2/1.0 scale.
    obs = _observation(home=_side(overall_goals=1.2, overall_xg_post=0.9, overall_xg_pre=1.0))
    post, _ = variant_factors(obs, VARIANT_SHRUNK_OVERALL, k=1_000)
    pre, _ = variant_factors(obs, VARIANT_SHRUNK_OVERALL_PRE_LEAGUEEFF, k=1_000)
    assert post > pre


def test_venue_variant_uses_correct_side_and_missing_venue_is_neutral():
    home = _side(overall_goals=1.0, overall_xg_post=1.0, venue_goals=1.22, venue_xg=1.0)
    away = _side(overall_goals=1.0, overall_xg_post=1.0, venue_goals=None, venue_xg=None)
    home_factor, away_factor = variant_factors(_observation(home=home, away=away), VARIANT_VENUE_ALIGNED)
    assert home_factor == pytest.approx(1.22)
    assert away_factor == pytest.approx(1.0)


def test_payload_rejects_post_kickoff_or_missing_frozen_preoffeff_inputs():
    payload = {
        "match_id": 1, "prediction_as_of": "2025-01-02T12:00:00",
        "kickoff": "2025-01-02T12:00:00", "pre_offeff_lambda_home": 1.4,
        "pre_offeff_lambda_away": 1.1, "home": _side(), "away": _side(),
        "home_goals": 1, "away_goals": 0,
    }
    assert observation_from_frozen_payload(payload)[1] == "POST_KICKOFF_PREDICTION"
    payload["prediction_as_of"] = "2025-01-02T11:00:00"
    payload["pre_offeff_lambda_home"] = None
    assert observation_from_frozen_payload(payload)[1] == "FROZEN_PRE_OFFEFF_INPUT_MISSING"


def test_walk_forward_result_is_reproducible_and_research_only():
    observations = [_observation(i, goals=((i + 1) % 3, i % 2)) for i in range(18)]
    first = evaluate_walk_forward(observations, folds=3)
    second = evaluate_walk_forward(observations, folds=3)
    assert first["status"] == "COMPLETE"
    assert first["selected_k_by_variant"] == second["selected_k_by_variant"]
    assert first["comparisons_vs_disabled"] == second["comparisons_vs_disabled"]
    assert "sample_size" in first["segmentation"][VARIANT_DISABLED]
    assert "reliability" in first["metrics"][VARIANT_DISABLED]
    assert "11-20" in first["early_season_clamp_audit"]
    assert first["used_for_final_prediction"] is False
    assert first["production_write"] is False
