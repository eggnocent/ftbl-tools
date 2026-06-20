"""
Tests for build_shadow_watchlist.py + selector tier logic (Phase 10).

13 tests covering tier assignment, watchlist guardrails, warning banner,
and shadow-only invariants.
"""
from __future__ import annotations

import json
import pytest
from unittest.mock import MagicMock, patch


# ── Tier logic (shadow_market_selector_v2._shadow_tier) ───────────────────────

def _cand(reason="ELIGIBLE", eligible=True, quote_bound=True):
    return {"market": "UNDER_2_5", "market_type": "TOTALS",
            "reason": reason, "eligible": eligible, "quote_bound": quote_bound}


def test_robust_eligible_becomes_robust_watchlist():
    from backend.core.prediction.shadow_market_selector_v2 import _shadow_tier
    rb = {"available": True, "classification": "ROBUST", "warnings": [
        "VARIANCE_SAMPLE_SMALL_N_LT_30", "VARIANCE_SOURCE_NOT_POINT_IN_TIME"]}
    assert _shadow_tier(_cand(), rb) == "ROBUST_WATCHLIST"


def test_sensitive_eligible_becomes_sensitive_watchlist():
    from backend.core.prediction.shadow_market_selector_v2 import _shadow_tier
    rb = {"available": True, "classification": "SENSITIVE", "warnings": []}
    assert _shadow_tier(_cand(), rb) == "SENSITIVE_WATCHLIST"


def test_fragile_market_becomes_fragile_rejected():
    from backend.core.prediction.shadow_market_selector_v2 import _shadow_tier
    rb = {"available": True, "classification": "FRAGILE", "warnings": []}
    assert _shadow_tier(_cand(), rb) == "FRAGILE_REJECTED"


def test_raw_odds_missing_becomes_not_executable():
    from backend.core.prediction.shadow_market_selector_v2 import _shadow_tier
    cand = _cand(reason="RAW_ODDS_NOT_BOUND", eligible=False, quote_bound=False)
    assert _shadow_tier(cand, {"available": False}) == "NOT_EXECUTABLE"


def test_no_edge_becomes_no_edge():
    from backend.core.prediction.shadow_market_selector_v2 import _shadow_tier
    cand = _cand(reason="EDGE_BELOW_THRESHOLD", eligible=False, quote_bound=True)
    assert _shadow_tier(cand, {"available": False}) == "NO_EDGE"


def test_robust_with_quote_failure_warning_demoted():
    """A ROBUST classification with a raw-odds failure warning → NOT_EXECUTABLE."""
    from backend.core.prediction.shadow_market_selector_v2 import _shadow_tier
    rb = {"available": True, "classification": "ROBUST",
          "warnings": ["RAW_ODDS_NOT_BOUND_SOMEWHERE"]}
    assert _shadow_tier(_cand(), rb) == "NOT_EXECUTABLE"


# ── Selector integration: robustness metadata attached ────────────────────────

def _shadow_probs():
    return {
        "engine": "shadow_probability_engine_v2",
        "markets": {
            "1x2": {"home": 0.18, "draw": 0.23, "away": 0.59},
            "totals": {"over_1_5": 0.62, "under_1_5": 0.38,
                       "over_2_5": 0.40, "under_2_5": 0.60,
                       "over_3_5": 0.22, "under_3_5": 0.78},
            "btts": {"yes": 0.33, "no": 0.67},
            "ah_proxy": {"home_-0_5": 0.18, "away_+0_5": 0.82,
                         "home_0": 0.29, "away_0": 0.71},
        },
    }


def _odds():
    return {
        "h2h": {"implied_home": 0.0957, "implied_draw": 0.1963, "implied_away": 0.7081,
                "home": 10.0, "draw": 4.975, "away": 1.399},
        "totals_lines": [
            {"line": 1.5, "over": 1.31, "under": 3.45, "implied_over": 0.7636, "implied_under": 0.2364},
            {"line": 2.5, "over": 1.886, "under": 1.976, "implied_over": 0.5121, "implied_under": 0.4879},
            {"line": 3.5, "over": 3.03, "under": 1.32, "implied_over": 0.2851, "implied_under": 0.7149},
        ],
        "spreads_lines": [], "btts": {"home_odds": 1.553, "away_odds": 2.32,
                                      "implied_yes": 0.4189, "implied_no": 0.5811},
        "fetched_at": "2026-06-18T01:01:32",
    }


def test_selector_attaches_robustness_when_index_given():
    from backend.core.prediction.shadow_market_selector_v2 import select_shadow_markets_v2
    rob_index = {"UNDER_2_5": {"classification": "ROBUST", "pass_rate": 1.0,
                               "min_edge": 0.0941, "median_edge": 0.1161,
                               "warnings": ["VARIANCE_SAMPLE_SMALL_N_LT_30"]}}
    res = select_shadow_markets_v2(
        shadow_probs=_shadow_probs(), odds_summary=_odds(),
        match_context={"is_nt": True, "league": "FIFA World Cup"},
        reliability_context={"team_stats_tier": "HIGH", "player_coverage": 0.0},
        robustness_index=rob_index,
    )
    under = next(m for m in res["markets"] if m["market"] == "UNDER_2_5")
    assert under["robustness"]["available"] is True
    assert under["robustness"]["classification"] == "ROBUST"
    assert under["shadow_tier"] == "ROBUST_WATCHLIST"


def test_selector_robustness_unavailable_default():
    from backend.core.prediction.shadow_market_selector_v2 import select_shadow_markets_v2
    res = select_shadow_markets_v2(
        shadow_probs=_shadow_probs(), odds_summary=_odds(),
        match_context={"is_nt": True, "league": "FIFA World Cup"},
        reliability_context={"team_stats_tier": "HIGH", "player_coverage": 0.0},
    )
    under = next(m for m in res["markets"] if m["market"] == "UNDER_2_5")
    assert under["robustness"]["available"] is False
    assert under["robustness"]["reason"] == "ROBUSTNESS_AUDIT_NOT_RUN"


# ── Warning banner ─────────────────────────────────────────────────────────────

def test_warning_banner_present_in_selector():
    from backend.core.prediction.shadow_market_selector_v2 import select_shadow_markets_v2
    res = select_shadow_markets_v2(
        shadow_probs=_shadow_probs(), odds_summary=_odds(),
        match_context={"is_nt": True, "league": "FIFA World Cup"},
        reliability_context={"team_stats_tier": "HIGH", "player_coverage": 0.0},
    )
    banner = res["warning_banner"]
    assert "SHADOW_ONLY" in banner
    assert "NOT_PRODUCTION" in banner
    assert "DO_NOT_PLACE_BET_AUTOMATICALLY" in banner


# ── Guardrails: source inspection ──────────────────────────────────────────────

def test_no_prediction_writes_in_source():
    import inspect
    import backend.tools.build_shadow_watchlist as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src
    assert "session.add(" not in src


def test_no_match_best_bet_update_in_source():
    import inspect
    import backend.tools.build_shadow_watchlist as mod
    src = inspect.getsource(mod)
    # No assignment to best_bet (docstring may mention it descriptively).
    assert ".best_bet =" not in src
    assert ".best_bet=" not in src


def test_no_llm_call():
    import inspect
    import backend.tools.build_shadow_watchlist as mod
    src = inspect.getsource(mod)
    for banned in ("openai", "chat_completion", "llm_service", "ollama"):
        assert banned not in src, f"Banned LLM ref: {banned!r}"


def test_no_market_service_call():
    import inspect
    import backend.tools.build_shadow_watchlist as mod
    src = inspect.getsource(mod)
    assert "_python_select_markets" not in src
    assert "market_service" not in src


# ── Input validation ───────────────────────────────────────────────────────────

def test_invalid_prob_engine_raises():
    from backend.tools.build_shadow_watchlist import run
    with pytest.raises(ValueError, match="prob_engine"):
        run(match_ids=[15789], prob_engine="simple_poisson_v1", selector="shadow_v2")


def test_invalid_selector_raises():
    from backend.tools.build_shadow_watchlist import run
    with pytest.raises(ValueError, match="selector"):
        run(match_ids=[15789], prob_engine="shadow_v2", selector="none")


# ── End-to-end with mocked simulate + robustness ──────────────────────────────

def _mock_sim_eligible():
    return {
        "match_id": 15789, "fixture": "Uzbekistan vs Colombia", "league": "FIFA World Cup",
        "odds_available": True,
        "shadow_selector_v2": {
            "metadata": {"reliability_tier": "HIGH"},
            "eligible_count": 1,
            "markets": [
                {"market": "UNDER_2_5", "market_type": "TOTALS", "eligible": True,
                 "reason": "ELIGIBLE", "quote_bound": True, "raw_odds": 1.976,
                 "model_prob": 0.604, "implied_prob": 0.4879, "devig_implied_prob": 0.4879,
                 "edge": 0.1161, "score": 0.066618},
                {"market": "OVER_2_5", "market_type": "TOTALS", "eligible": False,
                 "reason": "NEGATIVE_EDGE", "quote_bound": True, "raw_odds": 1.886,
                 "model_prob": 0.396, "implied_prob": 0.5121, "edge": -0.1161},
            ],
        },
    }


def _mock_sim_no_odds():
    return {
        "match_id": 15786, "fixture": "Portugal vs Congo DR", "league": "FIFA World Cup",
        "odds_available": False,
        "shadow_selector_v2": {
            "metadata": {"reliability_tier": "HIGH"},
            "eligible_count": 0,
            "markets": [
                {"market": "UNDER_2_5", "market_type": "TOTALS", "eligible": False,
                 "reason": "ODDS_NOT_AVAILABLE", "quote_bound": False,
                 "model_prob": 0.60, "implied_prob": None, "edge": None},
            ],
        },
    }


def test_watchlist_end_to_end_json_serializable():
    from backend.tools import build_shadow_watchlist as mod

    def _fake_sim(db, match_id, **kw):
        return _mock_sim_eligible() if match_id == 15789 else _mock_sim_no_odds()

    def _fake_rob(match_id, market, **kw):
        return {"robustness": {"classification": "ROBUST", "pass_rate": 1.0,
                               "min_edge": 0.0941, "median_edge": 0.1161},
                "variance_audit": {"warnings": ["VARIANCE_SAMPLE_SMALL_N_LT_30",
                                                "VARIANCE_SOURCE_NOT_POINT_IN_TIME"]}}

    mock_db = MagicMock()
    with patch("backend.models.database.SessionLocal", return_value=mock_db), \
         patch("backend.tools.simulate_graph_shadow_markets.simulate_match", side_effect=_fake_sim), \
         patch("backend.tools.audit_totals_edge_robustness.run", side_effect=_fake_rob):
        out = mod.run(match_ids=[15789, 15786],
                      prob_engine="shadow_v2", selector="shadow_v2",
                      include_robustness=True)

    raw = json.dumps(out, default=str)
    parsed = json.loads(raw)

    # Summary
    assert parsed["summary"]["robust_watchlist"] == 1
    assert parsed["bookmaker"] == "1xBet"
    assert parsed["used_for_final_prediction"] is False
    assert parsed["production_write"] is False

    # Watchlist candidate
    wl = parsed["watchlist"]
    assert len(wl) == 1
    cand = wl[0]
    assert cand["match_id"] == 15789
    assert cand["market"] == "UNDER_2_5"
    assert cand["tier"] == "ROBUST_WATCHLIST"
    assert cand["raw_odds"] == 1.976
    assert cand["used_for_final_prediction"] is False
    assert cand["production_allowed"] is False
    assert cand["bookmaker"] == "1xBet"
    assert "shadow_uncalibrated" in cand["confidence_label"]
    assert "SHADOW_ONLY" in cand["warning_banner"]
    assert "NOT_PRODUCTION" in cand["warning_banner"]

    # No DB writes
    mock_db.add.assert_not_called()
    mock_db.commit.assert_not_called()


def test_watchlist_no_odds_match_not_executable():
    from backend.tools import build_shadow_watchlist as mod

    mock_db = MagicMock()
    with patch("backend.models.database.SessionLocal", return_value=mock_db), \
         patch("backend.tools.simulate_graph_shadow_markets.simulate_match",
               return_value=_mock_sim_no_odds()):
        out = mod.run(match_ids=[15786], prob_engine="shadow_v2", selector="shadow_v2",
                      include_robustness=True)
    assert out["per_match"][0]["headline_tier"] == "NOT_EXECUTABLE"
    assert out["summary"]["not_executable"] == 1
    assert len(out["watchlist"]) == 0
