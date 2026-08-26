from __future__ import annotations

from datetime import datetime, timedelta
import math
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.tools.evaluate_domestic_cup_match_state_shadow import evaluate_rows


START = datetime(2024, 1, 1, 12, 0)


def _dataset(size: int = 160):
    rng = np.random.default_rng(42)
    rows = []
    for index in range(size):
        tie_state = (
            "SINGLE_LEG" if index % 4 in {0, 1}
            else "TWO_LEG_SECOND_LEVEL"
        )
        venue_mode = "HOME" if index % 4 in {0, 2} else "NEUTRAL"
        home_level = 1 + (index % 3)
        away_level = 1 + ((index + 1) % 3)
        state_home = 0.12 if tie_state == "TWO_LEG_SECOND_LEVEL" else 0.0
        state_away = -0.08 if tie_state == "TWO_LEG_SECOND_LEVEL" else 0.0
        neutral_home = -0.14 if venue_mode == "NEUTRAL" else 0.0
        neutral_away = 0.06 if venue_mode == "NEUTRAL" else 0.0
        home_mean = math.exp(
            0.15 + 0.22 + 0.07 * (away_level - home_level)
            + state_home + neutral_home
        )
        away_mean = math.exp(
            0.15 + 0.07 * (home_level - away_level)
            + state_away + neutral_away
        )
        rows.append({
            "match_id": index + 1,
            "match_date": START + timedelta(days=index),
            "competition_key": "FA Cup" if index % 2 else "Copa do Brasil",
            "season_key": "2024",
            "home_score": int(rng.poisson(home_mean)),
            "away_score": int(rng.poisson(away_mean)),
            "home_level": home_level,
            "away_level": away_level,
            "division_gap": abs(home_level - away_level),
            "tie_state": tie_state,
            "venue_mode": venue_mode,
            "evidence_mode": "RECONSTRUCTED",
            "result_period_status": "REGULATION_90",
        })
    return rows


def test_evidence_gate_stops_small_historical_sample():
    report = evaluate_rows(_dataset(99), evaluation_as_of=START + timedelta(days=200))
    assert report["status"] == "INSUFFICIENT_EVIDENCE"
    assert report["matches"] == 99
    assert "MATCH_STATE_HISTORICAL_SAMPLE_GATE_FAILED" in report["reason_codes"]


def test_grouped_chronological_glm_emits_research_only_gated_artifact():
    report = evaluate_rows(_dataset(), evaluation_as_of=START + timedelta(days=200))

    assert report["status"] == "RESEARCH_ONLY"
    assert report["leakage_guard"]["valid"] is True
    artifact = report["artifact"]
    assert artifact["production_allowed"] is False
    assert artifact["state_log_effects"]["SINGLE_LEG"] == {
        "home": 0.0, "away": 0.0,
    }
    assert "TWO_LEG_SECOND_LEVEL" in artifact["state_log_effects"]
    assert "NEUTRAL" in artifact["neutral_log_effects"]
    assert set(report["holdout"]["delta"]) == {
        "poisson_nll", "goal_mae", "brier_1x2", "log_loss_1x2",
        "brier_btts", "brier_over25",
    }
