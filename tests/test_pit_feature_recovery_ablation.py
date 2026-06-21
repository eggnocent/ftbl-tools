"""Tests for replay_pit_feature_recovery_ablation.py (Phase 22)."""
from __future__ import annotations

import json
import inspect
from datetime import datetime
from unittest.mock import MagicMock, patch

_KICKOFF = datetime(2026, 6, 1, 18, 0, 0)


def _mk_match(mid, hs, as_):
    m = MagicMock()
    m.id = mid; m.home_team = f"H{mid}"; m.away_team = f"A{mid}"
    m.home_score = hs; m.away_score = as_; m.match_date = _KICKOFF
    m.league = "FIFA World Cup Qualification"
    return m


def _run(**kwargs):
    from backend.tools import replay_pit_feature_recovery_ablation as mod
    matches = [_mk_match(100 + i, 1, 0) for i in range(3)]
    pit_res = {"available": True, "blocked": False,
               "lambda_home": 0.84, "lambda_away": 1.70,
               "total_lambda": 2.54, "dc_applied": True,
               "synthetic_xg_status": "SAFE_UNAVAILABLE",
               "feature_cutoffs": {}, "trace": [], "warnings": []}
    xg_unavail = {"xg_available": False}
    feat_res = {
        "match_id": 100,
        "home_team": "H100", "away_team": "A100",
        "kickoff_at": _KICKOFF.isoformat(), "league": "WCQ",
        "is_neutral": False, "safe_count": 2, "safe_unavailable_count": 10,
        "unsafe_count": 0,
        "features": {
            "home_rolling_form_goals_pit": {"status": "SAFE", "value": 1.2,
                                            "sample_size": 5, "cutoff_at": _KICKOFF.isoformat(),
                                            "target_match_excluded": True, "reason": None},
            "away_rolling_form_goals_pit": {"status": "SAFE", "value": 0.9,
                                            "sample_size": 5, "cutoff_at": _KICKOFF.isoformat(),
                                            "target_match_excluded": True, "reason": None},
            "home_rolling_form_conceded_pit": {"status": "SAFE", "value": 0.8,
                                               "sample_size": 5, "cutoff_at": _KICKOFF.isoformat(),
                                               "target_match_excluded": True, "reason": None},
            "away_rolling_form_conceded_pit": {"status": "SAFE", "value": 1.1,
                                               "sample_size": 5, "cutoff_at": _KICKOFF.isoformat(),
                                               "target_match_excluded": True, "reason": None},
            "home_side_home_away_split_pit": {"status": "SAFE_UNAVAILABLE", "value": None,
                                              "reason": "NEUTRAL_VENUE_SPLIT_NOT_APPLICABLE",
                                              "cutoff_at": _KICKOFF.isoformat(),
                                              "target_match_excluded": True, "sample_size": 0},
            "away_side_home_away_split_pit": {"status": "SAFE_UNAVAILABLE", "value": None,
                                              "reason": "NEUTRAL_VENUE_SPLIT_NOT_APPLICABLE",
                                              "cutoff_at": _KICKOFF.isoformat(),
                                              "target_match_excluded": True, "sample_size": 0},
            "neutral_venue_adjustment_pit": {"status": "SAFE", "value": False,
                                             "cutoff_at": _KICKOFF.isoformat(),
                                             "target_match_excluded": True, "reason": None,
                                             "sample_size": None},
            "competition_scope_prior_pit": {"status": "SAFE", "value": 0.9,
                                            "cutoff_at": _KICKOFF.isoformat(),
                                            "target_match_excluded": True, "reason": None,
                                            "sample_size": None},
            "home_fifa_rank_prior_pit": {"status": "SAFE_UNAVAILABLE", "value": None,
                                         "reason": "NO_RANKING_SNAPSHOT_BEFORE_KICKOFF",
                                         "cutoff_at": _KICKOFF.isoformat(),
                                         "target_match_excluded": True, "sample_size": None},
            "away_fifa_rank_prior_pit": {"status": "SAFE_UNAVAILABLE", "value": None,
                                         "reason": "NO_RANKING_SNAPSHOT_BEFORE_KICKOFF",
                                         "cutoff_at": _KICKOFF.isoformat(),
                                         "target_match_excluded": True, "sample_size": None},
            "home_fifa_points_prior_pit": {"status": "SAFE_UNAVAILABLE", "value": None,
                                           "reason": "NO_RANKING_SNAPSHOT_BEFORE_KICKOFF",
                                           "cutoff_at": _KICKOFF.isoformat(),
                                           "target_match_excluded": True, "sample_size": None},
            "away_fifa_points_prior_pit": {"status": "SAFE_UNAVAILABLE", "value": None,
                                           "reason": "NO_RANKING_SNAPSHOT_BEFORE_KICKOFF",
                                           "cutoff_at": _KICKOFF.isoformat(),
                                           "target_match_excluded": True, "sample_size": None},
            "pit_xg_available_boost": {"status": "SAFE_UNAVAILABLE", "value": False,
                                       "reason": "MATCH_LEVEL_XG_NOT_AVAILABLE",
                                       "cutoff_at": _KICKOFF.isoformat(),
                                       "target_match_excluded": True, "sample_size": None},
        },
    }
    with patch("backend.models.database.SessionLocal", return_value=MagicMock()), \
         patch("backend.tools.replay_pit_safe_model_core._ended_matches", return_value=matches), \
         patch("backend.tools.replay_pit_safe_model_core._production_pit_lambda",
               return_value=pit_res), \
         patch("backend.tools.replay_pit_safe_model_core._synthetic_xg_asof",
               return_value=xg_unavail), \
         patch("backend.core.prediction.pit_feature_recovery.compute_all_features",
               return_value=feat_res), \
         patch("backend.tools.replay_pit_safe_model_core._aware",
               side_effect=lambda v: v):
        return mod.run(min_ended_matches=3, **kwargs)


# ── 8. All ablation modes present ─────────────────────────────────────────────

def test_all_ablation_modes_present():
    out = _run()
    expected = {
        "shadow_v2_pit_base",
        "shadow_v2_pit_plus_rolling_form",
        "shadow_v2_pit_plus_home_away",
        "shadow_v2_pit_plus_neutral_adj",
        "shadow_v2_pit_plus_fifa_prior",
        "shadow_v2_pit_plus_comp_prior",
        "shadow_v2_pit_all_safe_features",
    }
    assert expected.issubset(set(out["metrics_by_mode"].keys()))


# ── 9. Delta vs base calculated ───────────────────────────────────────────────

def test_delta_vs_base_calculated():
    out = _run()
    d = out["delta_vs_base"]
    # base delta must be zero
    assert all(abs(v) < 1e-9 for v in d["shadow_v2_pit_base"].values())
    # at least one other mode has a non-trivial delta key
    non_base = {k: v for k, v in d.items() if k != "shadow_v2_pit_base"}
    assert len(non_base) >= 6
    for mode, deltas in non_base.items():
        assert "brier_under_2_5" in deltas, f"missing brier delta in {mode}"


# ── 10. Feature verdict exists ────────────────────────────────────────────────

def test_feature_verdict_exists():
    out = _run()
    v = out["feature_recovery_verdict"]
    assert "recommended_features" in v
    assert "rejected_features" in v
    assert "candidate_features" in v
    assert "unstable_features" in v
    assert "reason" in v


# ── 11. production_candidate_update_allowed=False ─────────────────────────────

def test_production_candidate_update_false():
    out = _run()
    assert out["production_candidate_update_allowed"] is False
    assert out["feature_recovery_verdict"]["production_candidate_update_allowed"] is False


# ── 3. Output JSON serializable ───────────────────────────────────────────────

def test_json_serializable():
    out = _run()
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["tool"] == "replay_pit_feature_recovery_ablation"


# ── Feature leaderboard entry has required keys ────────────────────────────────

def test_feature_leaderboard_keys():
    out = _run()
    assert len(out["feature_leaderboard"]) >= 1
    r = out["feature_leaderboard"][0]
    for k in ("feature", "pit_status", "sample_coverage", "improves_metrics",
              "hurts_metrics", "recommendation"):
        assert k in r


# ── 12-16. Guardrails ─────────────────────────────────────────────────────────

def test_guardrails():
    import backend.tools.replay_pit_feature_recovery_ablation as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src and "db.commit(" not in src
    assert ".best_bet =" not in src
    assert "_python_select_markets(" not in src
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat",
                   "LogisticRegression", "LightGBM", "XGBoost", "CatBoost",
                   "IsotonicRegression", "calibration.fit", "platt_coefficients"):
        assert banned not in src, f"banned: {banned}"


def test_guardrails_feature_registry():
    import backend.core.prediction.pit_feature_recovery as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src and "db.commit(" not in src
    assert ".best_bet =" not in src
    for banned in ("LightGBM", "XGBoost", "CatBoost", "LogisticRegression",
                   "chat_completion(", "calibration"):
        assert banned not in src


# ── SAFE_UNAVAILABLE feature has ~0 delta ─────────────────────────────────────

def test_safe_unavailable_feature_delta_near_zero():
    """Features with 0% coverage should produce near-zero delta (no effect)."""
    out = _run()
    # fifa_prior: 0% coverage → no lambda change → delta≈0
    d_fifa = out["delta_vs_base"].get("shadow_v2_pit_plus_fifa_prior", {})
    if d_fifa:
        assert abs(d_fifa.get("brier_under_2_5", 0.0)) < 0.01, \
            "SAFE_UNAVAILABLE FIFA feature should have near-zero brier delta"


# ── 1xBet only ────────────────────────────────────────────────────────────────

def test_1xbet_only():
    import pytest
    with pytest.raises(ValueError, match="1xBet"):
        _run(odds_bookmaker="Bet365")
