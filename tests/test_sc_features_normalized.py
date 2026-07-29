import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.core.math.sc_features import cai_ah_underdog_boost, compute_sc_features


def test_dvi_normalizes_season_totals_by_matches_played():
    features = compute_sc_features(
        {
            "matches_played": 10,
            "sc_errors_leading_to_shot": 4,
            "sc_errors_leading_to_goal": 2,
            "sc_penalties_committed": 1,
        }
    )

    assert features["dvi"] == pytest.approx(1.2)


def test_cai_normalizes_fast_break_goal_total_only():
    features = compute_sc_features(
        {
            "matches_played": 20,
            "sc_fast_break_goals": 4,
            "sc_long_balls_pct": 25,
            "sc_ball_recovery_pm": 50,
        }
    )

    # (4 / 20) * 0.25 * (1 + 50 / 50)
    assert features["cai"] == pytest.approx(0.1)


def test_cai_accepts_already_normalized_long_ball_share():
    features = compute_sc_features(
        {
            "matches_played": 20,
            "sc_fast_break_goals": 4,
            "sc_long_balls_pct": 0.25,
            "sc_ball_recovery_pm": 50,
        }
    )

    assert features["cai"] == pytest.approx(0.1)


def test_dvi_and_cai_preserve_valid_zero_signals():
    features = compute_sc_features(
        {
            "matches_played": 12,
            "sc_errors_leading_to_shot": 0,
            "sc_errors_leading_to_goal": 0,
            "sc_penalties_committed": 0,
            "sc_fast_break_goals": 0,
            "sc_long_balls_pct": 0,
            "sc_ball_recovery_pm": 0,
        }
    )

    assert features["dvi"] == 0.0
    assert features["cai"] == 0.0


@pytest.mark.parametrize("matches_played", [None, 0, -2, "invalid"])
def test_total_based_features_require_positive_matches_played(matches_played):
    features = compute_sc_features(
        {
            "matches_played": matches_played,
            "sc_errors_leading_to_shot": 2,
            "sc_fast_break_goals": 2,
            "sc_long_balls_pct": 25,
            "sc_ball_recovery_pm": 40,
        }
    )

    assert features["dvi"] is None
    assert features["cai"] is None


def test_feature_output_contract_is_unchanged():
    assert set(compute_sc_features({})) == {"dvi", "spt", "cai", "ibq", "tci"}


# ── cai_ah_underdog_boost: rekalibrasi ke skala per-match ────────────────────
# Distribusi CAI per-match (n=1330, 2026-07): median 0.10, p75 0.16, p95 0.31.
# Threshold lama 0.5 (era season-total) = p99 skala baru → boost mati struktural.


def test_cai_boost_silent_below_p75_threshold():
    assert cai_ah_underdog_boost(None) == 0.0
    assert cai_ah_underdog_boost(0.10) == 0.0   # median — tim biasa, tak boleh fire
    assert cai_ah_underdog_boost(0.149) == 0.0


def test_cai_boost_fires_above_threshold_and_caps_at_p95():
    assert cai_ah_underdog_boost(0.20) == pytest.approx(0.0125)
    assert cai_ah_underdog_boost(0.31) == pytest.approx(0.04)   # p95 → cap
    assert cai_ah_underdog_boost(1.5) == 0.04                   # cap tak terlampaui


def test_cai_boost_monotonic_in_firing_range():
    values = [cai_ah_underdog_boost(c) for c in (0.15, 0.18, 0.22, 0.26, 0.31)]
    assert values == sorted(values)
    assert values[0] == 0.0 and values[-1] == pytest.approx(0.04)
