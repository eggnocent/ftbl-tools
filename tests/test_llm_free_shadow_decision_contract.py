"""
Tests for shadow_decision_contract.py (Phase 14).

LLM-free shadow decision contract. Uses mocked DB / enrichment / simulate so no
DB or network is needed.
"""
from __future__ import annotations

import json
import pytest
from unittest.mock import MagicMock, patch


def _enriched():
    home = {"adj_lambda": 0.985, "xg_per_match": 1.231, "xg_home_pm": 1.231,
            "avg_goals_for": 1.62, "avg_goals_against": 0.67, "avg_shots": 13.6,
            "dc_lambda": 0.617, "dc_blend_w": 0.75, "dc_source": "nt",
            "stats_source": "National Team"}
    away = {"adj_lambda": 1.33, "xg_per_match": 1.662, "xg_away_pm": 1.662,
            "avg_goals_for": 1.621, "avg_goals_against": 0.931, "avg_shots": 13.72,
            "dc_lambda": 1.681, "dc_blend_w": 0.75, "stats_source": "National Team"}
    return home, away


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


def _sim_result():
    return {
        "match_id": 15789, "fixture": "Uzbekistan vs Colombia", "league": "FIFA World Cup",
        "graph_shadow_v2": {"lambda": {"home": 0.688, "away": 1.622}},
        "prob_engine_detail": {"shadow_lambda": {
            "variance_context": {"var_home": 1.248, "var_away": 2.58, "n_matches": 21}}},
        "shadow_selector_v2": {
            "metadata": {"reliability_tier": "HIGH"},
            "markets": [{"market": "UNDER_2_5", "market_type": "TOTALS",
                         "raw_odds": 1.976, "quote_bound": True, "eligible": True,
                         "model_prob": 0.604, "implied_prob": 0.4879,
                         "devig_implied_prob": 0.4879, "edge": 0.116, "score": 0.0666}],
        },
    }


def _parity():
    return {"model_core_status": "ROBUST_WITHIN_PRODUCTION_COMPATIBLE_LAMBDA",
            "source_sensitivity": "LAMBDA_SOURCE_SENSITIVE",
            "production_candidate_allowed": False}


def _build(odds=None, markets=None, match_exists=True):
    from backend.core.prediction.shadow_decision_contract import build_llm_free_shadow_decision
    h, a = _enriched()
    mock_match = MagicMock()
    mock_match.home_team = "Uzbekistan"; mock_match.away_team = "Colombia"
    mock_match.league = "FIFA World Cup"
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = (
        mock_match if match_exists else None)

    sim = _sim_result()
    if markets is not None:
        sim["shadow_selector_v2"]["markets"] = markets

    with patch("backend.models.database.SessionLocal", return_value=mock_db), \
         patch("backend.tools.materialize_shadow_prediction_snapshot._enrich_stats_for_match",
               return_value=(h, a)), \
         patch("backend.core.prediction.lambda_computer.compute_legacy_lambda",
               return_value=(0.72, 1.59, {"lambda_source": "x", "warnings": []})), \
         patch("backend.tools.simulate_graph_shadow_markets.simulate_match",
               return_value=sim), \
         patch("backend.tools.build_shadow_watchlist._parity_for", return_value=_parity()), \
         patch("backend.services.odds_service.get_odds_summary",
               return_value=_odds() if odds is None else odds):
        return build_llm_free_shadow_decision(15789, db=mock_db)


# ── 1. JSON serializable ──────────────────────────────────────────────────────

def test_output_json_serializable():
    out = _build()
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["decision_contract"] == "llm_free_shadow_v1"


# ── 2. uses_llm=false ─────────────────────────────────────────────────────────

def test_uses_llm_false():
    out = _build()
    assert out["uses_llm"] is False
    assert out["best_shadow_bet"]["uses_llm"] is False


# ── 3. used_for_final_prediction=false ────────────────────────────────────────

def test_used_for_final_prediction_false():
    out = _build()
    assert out["used_for_final_prediction"] is False


# ── 4. production_allowed=false ───────────────────────────────────────────────

def test_production_allowed_false():
    out = _build()
    assert out["production_allowed"] is False
    assert out["best_shadow_bet"]["production_allowed"] is False


# ── 5. 1xBet only ─────────────────────────────────────────────────────────────

def test_bookmaker_1xbet():
    out = _build()
    assert out["bookmaker"] == "1xBet"


# ── 6-9. Guardrails (source inspection) ───────────────────────────────────────

def test_no_db_or_best_bet_writes():
    import inspect
    import backend.core.prediction.shadow_decision_contract as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src
    assert ".best_bet =" not in src


def test_no_production_market_selection():
    import inspect
    import backend.core.prediction.shadow_decision_contract as mod
    src = inspect.getsource(mod)
    # The docstring names _python_select_markets as a banned call; ensure it is
    # never actually invoked (call syntax with paren).
    assert "_python_select_markets(" not in src
    assert "market_service" not in src


def test_no_llm_call():
    import inspect
    import backend.core.prediction.shadow_decision_contract as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat"):
        assert banned not in src, f"banned LLM call: {banned!r}"


# ── 10. 15789 produces shadow candidate when data available ───────────────────

def test_15789_produces_candidate():
    out = _build()
    assert out["best_shadow_bet"]["market"] == "UNDER_2_5"
    assert out["model_core_status"]["model_core_status"] == "ROBUST_WITHIN_PRODUCTION_COMPATIBLE_LAMBDA"


# ── 11. Missing odds → NOT_EXECUTABLE, not crash ──────────────────────────────

def test_missing_odds_not_executable():
    out = _build(odds={})  # No odds
    assert out["best_shadow_bet"].get("status") == "NOT_EXECUTABLE"
    assert out["production_allowed"] is False


# ── 12. Promotion gate exists, eligible=false ─────────────────────────────────

def test_promotion_gate_blocked():
    out = _build()
    pg = out["promotion_gate"]
    assert pg["eligible"] is False
    assert pg["reason"]
    assert "blocking_flags" in pg


# ── Phase 15: PIT feature contract integration ────────────────────────────────

def test_contract_includes_pit_feature_contract():
    out = _build()
    pit = out["pit_feature_contract"]
    assert pit["overall_status"] in ("BLOCKED", "READY")
    assert "critical_features_pit_safe" in pit
    assert "blocking_reasons" in pit


def test_production_blocked_when_pit_blocked():
    out = _build()
    # team_stats/variance have no cutoff in the contract → PIT BLOCKED
    assert out["pit_feature_contract"]["overall_status"] == "BLOCKED"
    assert out["production_allowed"] is False
    pg = out["promotion_gate"]
    assert pg["reason"] == "PIT_SAFE_FEATURES_NOT_PROVEN"
    assert "PIT_SAFE_FEATURES_NOT_PROVEN" in pg["blocking_flags"]
    assert out["best_shadow_bet"]["production_blocker"] == "PIT_SAFE_FEATURES_NOT_PROVEN"


# ── Phase 16: use_pit_lambda path ─────────────────────────────────────────────

def _pit_meta(blocked=False):
    if blocked:
        return {"blocked": True, "reason": "CUTOFF_AT_MISSING",
                "lambda_home": None, "lambda_away": None}
    return {
        "blocked": False, "lambda_home": 0.835, "lambda_away": 1.703,
        "total_lambda": 2.538,
        "feature_cutoffs": {"team_stats": "2026-06-18T09:00:00"},
        "variance_home": {"available": True}, "variance_away": {"available": True},
        "warnings": ["SYNTHETIC_XG_CUTOFF_UNKNOWN"],
    }


def _build_pit(pit_blocked=False):
    from backend.core.prediction.shadow_decision_contract import build_llm_free_shadow_decision
    from datetime import datetime
    h, a = _enriched()
    mock_match = MagicMock()
    mock_match.home_team = "Uzbekistan"; mock_match.away_team = "Colombia"
    mock_match.league = "FIFA World Cup"
    mock_match.match_date = datetime(2026, 6, 18, 18, 0, 0)  # after odds fetched_at
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.models.database.SessionLocal", return_value=mock_db), \
         patch("backend.tools.materialize_shadow_prediction_snapshot._enrich_stats_for_match",
               return_value=(h, a)), \
         patch("backend.core.prediction.lambda_computer.compute_legacy_lambda",
               return_value=(0.72, 1.59, {"lambda_source": "x", "warnings": []})), \
         patch("backend.core.prediction.pit_lambda_adapter.compute_production_compatible_lambda_pit",
               return_value=_pit_meta(blocked=pit_blocked)), \
         patch("backend.tools.simulate_graph_shadow_markets.simulate_match",
               return_value=_sim_result()), \
         patch("backend.tools.build_shadow_watchlist._parity_for", return_value=_parity()), \
         patch("backend.services.odds_service.get_odds_summary", return_value=_odds()):
        return build_llm_free_shadow_decision(15789, use_pit_lambda=True, db=mock_db)


def test_use_pit_lambda_path_works():
    out = _build_pit(pit_blocked=False)
    assert out["best_shadow_bet"]["market"] == "UNDER_2_5"
    # PIT cutoffs present → feature contract READY, gate no longer PIT-blocked
    assert out["pit_feature_contract"]["overall_status"] == "READY"
    assert out["promotion_gate"]["reason"] != "PIT_SAFE_FEATURES_NOT_PROVEN"


def test_blocked_pit_lambda_blocks_candidate():
    out = _build_pit(pit_blocked=True)
    assert out["best_shadow_bet"].get("status") == "NOT_EXECUTABLE"
    assert out["promotion_gate"]["reason"] == "PIT_LAMBDA_BLOCKED"
    assert out["production_allowed"] is False


# ── Input validation ───────────────────────────────────────────────────────────

def test_invalid_prob_engine_raises():
    from backend.core.prediction.shadow_decision_contract import build_llm_free_shadow_decision
    with pytest.raises(ValueError, match="prob_engine"):
        build_llm_free_shadow_decision(15789, prob_engine="simple_poisson_v1")


def test_invalid_bookmaker_raises():
    from backend.core.prediction.shadow_decision_contract import build_llm_free_shadow_decision
    with pytest.raises(ValueError, match="1xBet"):
        build_llm_free_shadow_decision(15789, bookmaker="bet365")
