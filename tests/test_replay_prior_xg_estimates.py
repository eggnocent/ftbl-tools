from datetime import datetime, timedelta
from types import SimpleNamespace

from backend.tools.replay_prior_xg_estimates import (
    _legacy_goal_proxy,
    _poisson_markets,
    _season_is_prior,
    allocate_stratified_quota,
    evaluate_rows,
    select_stratified_cohort,
)


def _match(match_id: int, league: str, day: int):
    return SimpleNamespace(id=match_id, league=league, match_date=datetime(2026, 1, 1) + timedelta(days=day))


def _row(candidate_over: float, legacy_over: float) -> dict:
    return {
        "outcome": {"1x2": "home", "over_under": 1, "btts": 1},
        "legacy_goal_proxy": {"markets": {
            "1x2": {"home": 0.60, "draw": 0.25, "away": 0.15},
            "over_under": legacy_over, "btts": 0.55,
        }},
        "prior_xg_resolver": {"markets": {
            "1x2": {"home": 0.60, "draw": 0.25, "away": 0.15},
            "over_under": candidate_over, "btts": 0.55,
        }},
    }


def test_stratified_sampling_is_deterministic_and_respects_minimum_per_league():
    matches = [
        *[_match(index, "A", index) for index in range(12)],
        *[_match(100 + index, "B", index) for index in range(12)],
        *[_match(200 + index, "C", index) for index in range(12)],
    ]
    first, quota = select_stratified_cohort(matches, 18)
    second, _ = select_stratified_cohort(matches, 18)
    assert quota == {"A": 6, "B": 6, "C": 6}
    assert [item.id for item in first] == [item.id for item in second]


def test_small_sample_allocation_is_stable():
    assert allocate_stratified_quota({"B": 10, "A": 10, "C": 10}, 2) == {"A": 1, "B": 1, "C": 0}


def test_legacy_proxy_uses_goals_only_when_xg_is_missing():
    out = _legacy_goal_proxy({"avg_goals_for": 1.7, "avg_goals_against": 0.8})
    assert out["xg_per_match"] == 1.7
    assert out["xga_per_match"] == 0.8
    native = _legacy_goal_proxy({"xg_per_match": 1.3, "xga_per_match": 1.1, "avg_goals_for": 9.0, "avg_goals_against": 9.0})
    assert native["xg_per_match"] == 1.3
    assert native["xga_per_match"] == 1.1


def test_poisson_markets_are_normalized_probability_contract():
    markets = _poisson_markets(1.4, 1.1)
    assert round(sum(markets["1x2"].values()), 6) == 1.0
    assert 0 < markets["over_under"] < 1
    assert 0 < markets["btts"] < 1


def test_gate_reports_paired_regression_for_candidate():
    report = evaluate_rows([_row(0.01, 0.99) for _ in range(4)], requested_sample_size=4)
    assert report["gate"]["status"] == "REVIEW"
    assert "BRIER_REGRESSION_OVER_UNDER" in report["gate"]["failed_gates"]


def test_prior_season_must_end_before_real_kickoff_not_only_its_label():
    assert not _season_is_prior("2025", "2026", datetime(2025, 4, 5))
    assert _season_is_prior("2025", "2026", datetime(2026, 4, 5))
