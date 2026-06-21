"""
Tests for audit_dc_nt_lambda_attribution.py (Phase 12.5).

Uses mocked DB / enrichment / production lambda so no DB or network is needed.
"""
from __future__ import annotations

import json
import math
import pytest
from unittest.mock import MagicMock, patch


# ── Mock fixtures ──────────────────────────────────────────────────────────────

def _enriched():
    home = {"adj_lambda": 0.985, "xg_per_match": 1.231, "xg_home_pm": 1.231,
            "avg_goals_for": 1.62, "avg_goals_against": 0.67, "avg_shots": 13.6,
            "dc_lambda": 0.617, "dc_blend_w": 0.75, "dc_source": "nt",
            "stats_source": "National Team"}
    away = {"adj_lambda": 1.33, "xg_per_match": 1.662, "xg_away_pm": 1.662,
            "avg_goals_for": 1.621, "avg_goals_against": 0.931, "avg_shots": 13.72,
            "dc_lambda": 1.681, "dc_blend_w": 0.75, "stats_source": "National Team"}
    return home, away


def _meta():
    return {
        "lambda_source": "legacy_prediction_pipeline",
        "warnings": ["NT_MARKET_ANCHOR_SKIPPED"],
        "steps": [
            {"name": "raw_lambda_selection", "home": 0.985, "away": 1.33,
             "source_home": "adj_lambda", "source_away": "adj_lambda"},
            {"name": "nt_shrinkage", "home_before": 0.985, "home_after": 1.022,
             "away_before": 1.33, "away_after": 1.332, "shrink_h": 0.1, "shrink_a": 0.1},
            {"name": "l5_def_momentum", "home_before": 1.022, "home_after": 1.031,
             "away_before": 1.332, "away_after": 1.316, "home_mult": 1.0, "away_mult": 1.0,
             "cap": 0.02},
            {"name": "dc_ratings_blend", "dc_w": 0.75, "dc_lambda_home": 0.617,
             "dc_lambda_away": 1.681, "home_before": 1.031, "home_after": 0.72,
             "away_before": 1.316, "away_after": 1.59},
        ],
        "lambda_home_final": 0.72, "lambda_away_final": 1.59,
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


def _sim_result():
    return {
        "match_id": 15789, "fixture": "Uzbekistan vs Colombia", "league": "FIFA World Cup",
        "graph_shadow_v2": {"lambda": {"home": 0.688, "away": 1.622}},
        "prob_engine_detail": {"shadow_lambda": {
            "variance_context": {"var_home": 1.248, "var_away": 2.58, "n_matches": 21}}},
        "shadow_selector_v2": {
            "metadata": {"reliability_tier": "HIGH"},
            "markets": [{"market": "UNDER_2_5", "market_type": "TOTALS",
                         "raw_odds": 1.976, "quote_bound": True,
                         "model_prob": 0.604, "implied_prob": 0.4879,
                         "devig_implied_prob": 0.4879, "edge": 0.116,
                         "effective_min_edge": 0.05}],
        },
    }


def _run(enriched=None, market="UNDER_2_5"):
    from backend.tools import audit_dc_nt_lambda_attribution as mod
    h, a = enriched or _enriched()

    mock_match = MagicMock()
    mock_match.home_team = "Uzbekistan"; mock_match.away_team = "Colombia"
    mock_match.league = "FIFA World Cup"
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.models.database.SessionLocal", return_value=mock_db), \
         patch("backend.tools.materialize_shadow_prediction_snapshot._enrich_stats_for_match",
               return_value=(h, a)), \
         patch("backend.core.prediction.lambda_computer.compute_legacy_lambda",
               return_value=(0.72, 1.59, _meta())), \
         patch("backend.tools.simulate_graph_shadow_markets.simulate_match",
               return_value=_sim_result()), \
         patch("backend.services.odds_service.get_odds_summary", return_value=_odds()):
        return mod.run(match_id=15789, market=market,
                       prob_engine="shadow_v2", selector="shadow_v2")


# ── 1. JSON serializable ──────────────────────────────────────────────────────

def test_output_json_serializable():
    out = _run()
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["tool"] == "audit_dc_nt_lambda_attribution"
    assert parsed["bookmaker"] == "1xBet"


# ── 2. Lambda stages appear ───────────────────────────────────────────────────

def test_lambda_stages_present():
    out = _run()
    stages = [s["stage"] for s in out["lambda_trace"]]
    for expected in ("raw_goals_lambda", "synthetic_xg_lambda", "raw_lambda_selection",
                     "nt_shrinkage", "dc_nt_opponent_adjustment",
                     "final_production_compatible_lambda", "shadow_v2_adjusted_lambda"):
        assert expected in stages, f"missing stage {expected}"


# ── 3. No fake λ when data absent ─────────────────────────────────────────────

def test_no_fake_lambda_when_absent():
    home = {"adj_lambda": 0.985, "dc_lambda": 0.617, "dc_blend_w": 0.75,
            "dc_source": "nt", "stats_source": "National Team"}
    away = {"adj_lambda": 1.33, "dc_lambda": 1.681, "dc_blend_w": 0.75,
            "stats_source": "National Team"}
    out = _run(enriched=(home, away))
    lb = out["lambda_budget"]
    assert lb["synthetic_xg_total_lambda"] is None
    assert lb["goals_only_total_lambda"] is None
    stages = [s["stage"] for s in out["lambda_trace"]]
    assert "raw_goals_lambda" not in stages       # no goals data → no stage
    assert "synthetic_xg_lambda" not in stages    # no xg data → no stage


# ── 4. Break-even λ budget calculated (real Poisson) ──────────────────────────

def test_breakeven_lambda_budget():
    out = _run()
    lb = out["lambda_budget"]
    assert lb["required_under_prob"] == pytest.approx(0.5379, abs=1e-3)
    be = lb["poisson_equivalent_total_lambda_threshold"]
    # Poisson Under-2.5 at the breakeven λ must equal the required prob
    under = math.exp(-be) * (1 + be + be ** 2 / 2)
    assert under == pytest.approx(0.5379, abs=2e-3)
    # production below threshold; synthetic + goals above
    assert lb["production_total_lambda"] < be
    assert lb["synthetic_xg_total_lambda"] > be
    assert lb["goals_only_total_lambda"] > be


# ── 5 & 6. Synthetic-xG / goals-only failing modes flagged ────────────────────

def test_source_sensitive_flags_present():
    out = _run()
    g = out["model_core_promotion_gate"]
    assert g["reason"] == "LAMBDA_SOURCE_SENSITIVE"
    assert "EDGE_DEPENDS_ON_OPPONENT_ADJUSTED_LAMBDA" in g["blocking_flags"]


# ── 7. Source sensitivity classification deterministic ────────────────────────

def test_classification_deterministic():
    a = _run()["model_core_promotion_gate"]["reason"]
    b = _run()["model_core_promotion_gate"]["reason"]
    assert a == b


# ── 8. Gate blocks source-sensitive candidate ─────────────────────────────────

def test_gate_blocks_source_sensitive():
    g = _run()["model_core_promotion_gate"]
    assert g["eligible_for_production_candidate"] is False
    for f in ("NO_FORWARD_SAMPLE_YET", "CALIBRATION_NOT_VALIDATED",
              "LLM_STILL_IN_PRODUCTION_DECISION_PATH"):
        assert f in g["blocking_flags"]


# ── 9. Sensitivity grid includes DC/NT scenarios ──────────────────────────────

def test_sensitivity_grid_has_dc_nt_scenarios():
    out = _run()
    names = {s["scenario"] for s in out["dc_nt_sensitivity"]["scenarios"]}
    assert "dc_nt_weight_0" in names
    assert "dc_nt_weight_100" in names
    assert "opponent_adjustment_off" in names
    assert "dc_blend_off" in names
    assert any(n.startswith("synthetic_xg_blend_") for n in names)
    summ = out["dc_nt_sensitivity"]["summary"]
    assert summ["classification"] in ("DC_NT_SENSITIVE", "DC_NT_STABLE")


# ── 10-13. Guardrails (source inspection) ─────────────────────────────────────

def test_no_db_or_best_bet_or_market_service_writes():
    import inspect
    import backend.tools.audit_dc_nt_lambda_attribution as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src
    assert ".best_bet =" not in src
    assert "_python_select_markets" not in src


def test_no_llm_call():
    import inspect
    import backend.tools.audit_dc_nt_lambda_attribution as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat"):
        assert banned not in src, f"banned LLM call: {banned!r}"


# ── 14. Only 1xBet ─────────────────────────────────────────────────────────────

def test_bookmaker_is_1xbet():
    out = _run()
    assert out["bookmaker"] == "1xBet"
    assert out["quote"]["bookmaker"] == "1xBet"


# ── Input validation ───────────────────────────────────────────────────────────

def test_invalid_prob_engine_raises():
    from backend.tools.audit_dc_nt_lambda_attribution import run
    with pytest.raises(ValueError, match="prob_engine"):
        run(match_id=15789, prob_engine="simple_poisson_v1", selector="shadow_v2")


def test_invalid_selector_raises():
    from backend.tools.audit_dc_nt_lambda_attribution import run
    with pytest.raises(ValueError, match="selector"):
        run(match_id=15789, prob_engine="shadow_v2", selector="none")


# ── Attribution: edge-creating stage identified ───────────────────────────────

def test_edge_creating_stage_identified():
    out = _run()
    a = out["attribution_summary"]
    # Edge flips to passing at the opponent-adjusted raw lambda selection
    assert a["edge_creating_stage"] in ("raw_lambda_selection", "nt_shrinkage",
                                        "dc_nt_opponent_adjustment")
    # production below breakeven
    assert a["production_total_lambda"] < a["breakeven_total_lambda"]
