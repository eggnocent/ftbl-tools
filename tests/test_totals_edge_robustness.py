"""
Tests for audit_totals_edge_robustness.py (Phase 9.7).

13 tests validating scenario coverage, variance transforms, classification,
warnings, and shadow-only guardrails.
"""
from __future__ import annotations

import json
import pytest
from unittest.mock import MagicMock, patch


# ── Helpers to build scenario rows ─────────────────────────────────────────────

def _row(name, edge, prob=0.60, passes=True, req=0.05, nb=True, dc_rho=0.11):
    return {
        "scenario": name, "lambda_home": 0.688, "lambda_away": 1.622,
        "var_home": 1.248, "var_away": 2.58, "nb_active": nb, "dc_rho": dc_rho,
        "under_2_5_prob": prob, "model_prob": prob,
        "implied_prob": round(prob - edge, 4), "edge": edge,
        "passes_threshold": passes, "final_required_edge": req,
        "quote_bound": True, "reason": "ELIGIBLE" if passes else "EDGE_BELOW_THRESHOLD",
    }


def _all_pass_rows():
    """12 scenarios all passing with strong edge (ROBUST profile)."""
    from backend.tools.audit_totals_edge_robustness import _SCENARIOS
    edges = {
        "A_simple_poisson": 0.094, "B_nb_poisson_blend_current": 0.116,
        "C_nb_variance_shrink_25": 0.112, "D_nb_variance_shrink_50": 0.108,
        "E_nb_variance_shrink_75": 0.103, "F_nb_variance_cap_2x_mean": 0.116,
        "G_nb_variance_cap_3x_mean": 0.116, "H_dc_off": 0.117,
        "I_dc_on": 0.116, "J_fifa_signal_off": 0.122,
        "K_lambda_trace_v1": 0.116, "L_lambda_trace_v2": 0.116,
    }
    return [_row(s, edges[s]) for s in _SCENARIOS]


def _base_variance():
    return {
        "var_home": 1.248, "var_away": 2.58,
        "home_mean": 0.688, "away_mean": 1.622,
        "n_matches": 21, "source": "TeamStats.var_goals_overall_or_home_away",
        "venue": "overall",
    }


# ── 1. Variance transforms ────────────────────────────────────────────────────

def test_shrink_var_halves_overdispersion():
    from backend.tools.audit_totals_edge_robustness import _shrink_var
    # var=2.58, mean=1.622, excess=0.958; shrink 50% → mean + 0.5*excess = 2.101
    assert _shrink_var(2.58, 1.622, 0.50) == 2.101
    # shrink 100% → mean
    assert _shrink_var(2.58, 1.622, 1.0) == 1.622
    # None stays None
    assert _shrink_var(None, 1.622, 0.5) is None


def test_cap_var_limits_to_multiple():
    from backend.tools.audit_totals_edge_robustness import _cap_var
    # var 2.58 vs 2x mean 3.244 → no cap
    assert _cap_var(2.58, 1.622, 2.0) == 2.58
    # var 5.0 vs 2x mean 3.244 → capped to 3.244
    assert _cap_var(5.0, 1.622, 2.0) == 3.244
    assert _cap_var(None, 1.622, 2.0) is None


# ── 2. All required scenarios present ──────────────────────────────────────────

def test_all_required_scenarios_present():
    from backend.tools.audit_totals_edge_robustness import _SCENARIOS
    required = {
        "A_simple_poisson", "B_nb_poisson_blend_current",
        "C_nb_variance_shrink_25", "D_nb_variance_shrink_50", "E_nb_variance_shrink_75",
        "F_nb_variance_cap_2x_mean", "G_nb_variance_cap_3x_mean",
        "H_dc_off", "I_dc_on", "J_fifa_signal_off",
        "K_lambda_trace_v1", "L_lambda_trace_v2",
    }
    assert set(_SCENARIOS) == required
    assert len(_SCENARIOS) == 12


def test_simple_poisson_and_shrink_scenarios_included():
    from backend.tools.audit_totals_edge_robustness import _SCENARIOS
    assert "A_simple_poisson" in _SCENARIOS
    assert "C_nb_variance_shrink_25" in _SCENARIOS
    assert "D_nb_variance_shrink_50" in _SCENARIOS
    assert "E_nb_variance_shrink_75" in _SCENARIOS


# ── 3. Classification ──────────────────────────────────────────────────────────

def test_pass_rate_calculated_correctly():
    from backend.tools.audit_totals_edge_robustness import _classify
    rows = _all_pass_rows()
    rb = _classify(rows, threshold=0.05, quote_bound_ok=True)
    assert rb["pass_count"] == 12
    assert rb["pass_rate"] == 1.0


def test_classification_robust():
    from backend.tools.audit_totals_edge_robustness import _classify
    rb = _classify(_all_pass_rows(), threshold=0.05, quote_bound_ok=True)
    assert rb["classification"] == "ROBUST"
    assert rb["min_edge"] >= 0.02


def test_classification_fragile_when_simple_poisson_negative():
    from backend.tools.audit_totals_edge_robustness import _classify, _SCENARIOS
    rows = _all_pass_rows()
    # Make simple_poisson edge negative
    for r in rows:
        if r["scenario"] == "A_simple_poisson":
            r["edge"] = -0.03
            r["passes_threshold"] = False
    rb = _classify(rows, threshold=0.05, quote_bound_ok=True)
    assert rb["classification"] == "FRAGILE"
    assert "simple_poisson_edge" in rb["reason"]


def test_classification_fragile_when_shrink50_fails():
    from backend.tools.audit_totals_edge_robustness import _classify
    rows = _all_pass_rows()
    for r in rows:
        if r["scenario"] == "D_nb_variance_shrink_50":
            r["edge"] = 0.01
            r["passes_threshold"] = False
    rb = _classify(rows, threshold=0.05, quote_bound_ok=True)
    assert rb["classification"] == "FRAGILE"
    assert "shrink" in rb["reason"]


def test_classification_stable_deterministic():
    from backend.tools.audit_totals_edge_robustness import _classify
    rows = _all_pass_rows()
    a = _classify(rows, 0.05, True)
    b = _classify(rows, 0.05, True)
    assert a["classification"] == b["classification"]
    assert a["pass_rate"] == b["pass_rate"]
    assert a["median_edge"] == b["median_edge"]


# ── 4. Variance audit warnings ─────────────────────────────────────────────────

def test_small_n_emits_warning():
    from backend.tools.audit_totals_edge_robustness import _variance_audit, _classify
    rb = _classify(_all_pass_rows(), 0.05, True)
    va = _variance_audit(_base_variance(), {"is_nt": True}, rb, True, 0.05)
    assert "VARIANCE_SAMPLE_SMALL_N_LT_30" in va["warnings"]


def test_large_n_no_small_warning():
    from backend.tools.audit_totals_edge_robustness import _variance_audit, _classify
    rb = _classify(_all_pass_rows(), 0.05, True)
    bv = _base_variance(); bv["n_matches"] = 50
    va = _variance_audit(bv, {"is_nt": True}, rb, True, 0.05)
    assert "VARIANCE_SAMPLE_SMALL_N_LT_30" not in va["warnings"]


def test_not_point_in_time_always_flagged():
    from backend.tools.audit_totals_edge_robustness import _variance_audit, _classify
    rb = _classify(_all_pass_rows(), 0.05, True)
    va = _variance_audit(_base_variance(), {"is_nt": True}, rb, True, 0.05)
    assert "VARIANCE_SOURCE_NOT_POINT_IN_TIME" in va["warnings"]


# ── 5. Guardrails — input validation ──────────────────────────────────────────

def test_invalid_prob_engine_raises():
    from backend.tools.audit_totals_edge_robustness import run
    with pytest.raises(ValueError, match="prob_engine"):
        run(match_id=15789, prob_engine="simple_poisson_v1", selector="shadow_v2")


def test_invalid_selector_raises():
    from backend.tools.audit_totals_edge_robustness import run
    with pytest.raises(ValueError, match="selector"):
        run(match_id=15789, prob_engine="shadow_v2", selector="none")


# ── 6. Guardrails — no production side effects ─────────────────────────────────

def test_no_db_writes_in_source():
    import inspect
    import backend.tools.audit_totals_edge_robustness as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src
    assert "session.add(" not in src


def test_no_llm_call():
    import inspect
    import backend.tools.audit_totals_edge_robustness as mod
    src = inspect.getsource(mod)
    for banned in ("openai", "chat_completion", "llm_service", "ollama"):
        assert banned not in src, f"Banned LLM ref: {banned!r}"


def test_no_market_service_call():
    import inspect
    import backend.tools.audit_totals_edge_robustness as mod
    src = inspect.getsource(mod)
    assert "_python_select_markets" not in src
    assert "market_service" not in src


def test_no_prediction_row_writes_or_best_bet_mutation():
    import inspect
    import backend.tools.audit_totals_edge_robustness as mod
    src = inspect.getsource(mod)
    assert "Match.best_bet" not in src
    assert ".best_bet =" not in src


# ── 7. Output JSON serializable + quote binding ───────────────────────────────

def test_robustness_output_json_serializable():
    """End-to-end run with mocked simulate_match + odds (no DB)."""
    from backend.tools import audit_totals_edge_robustness as mod

    sim_result = {
        "match_id": 15789, "fixture": "Uzbekistan vs Colombia", "league": "FIFA World Cup",
        "odds_available": True,
        "prob_engine_detail": {"shadow_lambda": {
            "lambda": {"home": 0.688, "away": 1.622},
            "variance_context": {"var_home": 1.248, "var_away": 2.58,
                                 "home_mean": 0.688, "away_mean": 1.622, "n_matches": 21,
                                 "source": "TeamStats.var_goals_overall_or_home_away"},
        }},
        "graph_shadow_v2": {"lambda": {"home": 0.688, "away": 1.622}},
        "legacy": {"lambda": {"home": 0.72, "away": 1.59}},
        "v2_component_detail": {"fifa_ranking_v2": {
            "enabled": True, "home_adj_pct": -0.0268, "away_adj_pct": 0.0268}},
        "shadow_selector_v2": {
            "metadata": {"reliability_tier": "HIGH"},
            "markets": [{"market": "UNDER_2_5", "market_type": "TOTALS",
                         "raw_odds": 1.976, "quote_bound": True,
                         "implied_prob": 0.4879, "model_prob": 0.604, "edge": 0.116,
                         "effective_min_edge": 0.05}],
        },
    }

    odds = {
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

    mock_match = MagicMock(); mock_match.status = "scheduled"
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch.object(mod, "_run_engine", wraps=mod._run_engine), \
         patch("backend.models.database.SessionLocal", return_value=mock_db), \
         patch("backend.tools.simulate_graph_shadow_markets.simulate_match", return_value=sim_result), \
         patch("backend.services.odds_service.get_odds_summary", return_value=odds):
        out = mod.run(match_id=15789, market="UNDER_2_5",
                      prob_engine="shadow_v2", selector="shadow_v2")

    raw = json.dumps(out, default=str)
    parsed = json.loads(raw)
    assert parsed["tool"] == "audit_totals_edge_robustness"
    assert parsed["used_for_final_prediction"] is False
    assert parsed["bookmaker"] == "1xBet"
    # quote must be bound for the eligible market
    assert parsed["quote_bound"] is True
    assert parsed["raw_odds"] == 1.976
    # all 12 scenarios present
    assert len(parsed["scenarios"]) == 12
    # only 1xBet
    assert parsed["bookmaker"] == "1xBet"


def test_raw_quote_must_be_bound_for_recommendation():
    """If target market has no raw quote, quote_bound must be False end-to-end."""
    from backend.tools import audit_totals_edge_robustness as mod

    sim_result = {
        "match_id": 15789, "fixture": "Uzbekistan vs Colombia", "league": "FIFA World Cup",
        "odds_available": True,
        "prob_engine_detail": {"shadow_lambda": {
            "lambda": {"home": 0.688, "away": 1.622},
            "variance_context": {"var_home": 1.248, "var_away": 2.58,
                                 "home_mean": 0.688, "away_mean": 1.622, "n_matches": 21,
                                 "source": "TeamStats"},
        }},
        "graph_shadow_v2": {"lambda": {"home": 0.688, "away": 1.622}},
        "legacy": {"lambda": {"home": 0.72, "away": 1.59}},
        "v2_component_detail": {"fifa_ranking_v2": {"enabled": True,
                                "home_adj_pct": -0.0268, "away_adj_pct": 0.0268}},
        # AH_HOME_-0_5 has no raw quote → quote_bound False
        "shadow_selector_v2": {
            "metadata": {"reliability_tier": "HIGH"},
            "markets": [{"market": "AH_HOME_-0_5", "market_type": "AH_PROXY",
                         "raw_odds": None, "quote_bound": False,
                         "implied_prob": 0.2384, "model_prob": 0.18, "edge": -0.0584,
                         "effective_min_edge": 0.06}],
        },
    }
    odds = {
        "h2h": {"implied_home": 0.0957, "implied_draw": 0.1963, "implied_away": 0.7081,
                "home": 10.0, "draw": 4.975, "away": 1.399},
        "totals_lines": [{"line": 2.5, "over": 1.886, "under": 1.976,
                          "implied_over": 0.5121, "implied_under": 0.4879}],
        "spreads_lines": [], "btts": {}, "fetched_at": "2026-06-18T01:01:32",
    }
    mock_match = MagicMock(); mock_match.status = "scheduled"
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.models.database.SessionLocal", return_value=mock_db), \
         patch("backend.tools.simulate_graph_shadow_markets.simulate_match", return_value=sim_result), \
         patch("backend.services.odds_service.get_odds_summary", return_value=odds):
        out = mod.run(match_id=15789, market="AH_HOME_-0_5",
                      prob_engine="shadow_v2", selector="shadow_v2")

    assert out["quote_bound"] is False
    assert out["driver_explanation"]["quote_binding"] == "RAW_ODDS_NOT_BOUND"
