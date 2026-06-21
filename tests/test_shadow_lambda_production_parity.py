"""
Tests for audit_shadow_lambda_production_parity.py (Phase 12).

Shadow model core production-parity audit. Uses mocked simulate_match +
enrichment so no DB/network is required for unit-level assertions.
"""
from __future__ import annotations

import json
import pytest
from unittest.mock import MagicMock, patch


# ── Mock helpers ───────────────────────────────────────────────────────────────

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
                         "raw_odds": 1.976, "quote_bound": True,
                         "model_prob": 0.604, "implied_prob": 0.4879, "edge": 0.116}],
        },
    }


def _run_audit(match_id=15789, target="UNDER_2_5"):
    from backend.tools import audit_shadow_lambda_production_parity as mod

    mock_match = MagicMock()
    mock_match.home_team = "Uzbekistan"; mock_match.away_team = "Colombia"
    mock_match.league = "FIFA World Cup"
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.models.database.SessionLocal", return_value=mock_db), \
         patch("backend.tools.materialize_shadow_prediction_snapshot._enrich_stats_for_match",
               return_value=_enriched()), \
         patch("backend.core.prediction.lambda_computer.compute_legacy_lambda",
               return_value=(0.72, 1.59, {"lambda_source": "legacy_prediction_pipeline",
                                          "warnings": ["NT_MARKET_ANCHOR_SKIPPED"]})), \
         patch("backend.tools.simulate_graph_shadow_markets.simulate_match",
               return_value=_sim_result()), \
         patch("backend.services.odds_service.get_odds_summary", return_value=_odds()):
        return mod.run(match_ids=[match_id], target_market=target,
                       prob_engine="shadow_v2", selector="shadow_v2")


# ── 1. JSON serializable ──────────────────────────────────────────────────────

def test_output_json_serializable():
    out = _run_audit()
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["tool"] == "audit_shadow_lambda_production_parity"


# ── 2. All lambda modes appear ────────────────────────────────────────────────

def test_all_lambda_modes_present():
    from backend.tools.audit_shadow_lambda_production_parity import _MODES
    out = _run_audit()
    a = out["audits"][0]
    ls = a["lambda_sources"]
    for mode in _MODES:
        assert mode in ls, f"missing mode {mode}"
    modes_in_results = {r["mode"] for r in a["target_market"]["lambda_mode_results"]}
    assert set(_MODES) == modes_in_results


# ── 3. Production-compatible λ has real values or explicit reason ──────────────

def test_production_compatible_has_values():
    out = _run_audit()
    pc = out["audits"][0]["lambda_sources"]["production_compatible_lambda"]
    assert pc["home"] == 0.72
    assert pc["away"] == 1.59
    assert "compute_legacy_lambda" in pc["source"]


# ── 4. No fake λ values (absent → null + reason) ──────────────────────────────

def test_no_fake_lambda_when_absent():
    from backend.tools import audit_shadow_lambda_production_parity as mod
    # Strip xg + goals fields → synthetic/goals modes must be null with reason
    home = {"adj_lambda": 0.985, "dc_lambda": 0.617, "dc_blend_w": 0.75,
            "dc_source": "nt", "stats_source": "National Team"}
    away = {"adj_lambda": 1.33, "dc_lambda": 1.681, "dc_blend_w": 0.75,
            "stats_source": "National Team"}
    mock_match = MagicMock()
    mock_match.home_team = "A"; mock_match.away_team = "B"; mock_match.league = "FIFA World Cup"
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match
    with patch("backend.models.database.SessionLocal", return_value=mock_db), \
         patch("backend.tools.materialize_shadow_prediction_snapshot._enrich_stats_for_match",
               return_value=(home, away)), \
         patch("backend.core.prediction.lambda_computer.compute_legacy_lambda",
               return_value=(0.72, 1.59, {"lambda_source": "x", "warnings": []})), \
         patch("backend.tools.simulate_graph_shadow_markets.simulate_match",
               return_value=_sim_result()), \
         patch("backend.services.odds_service.get_odds_summary", return_value=_odds()):
        out = mod.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2")
    ls = out["audits"][0]["lambda_sources"]
    assert ls["synthetic_xg_lambda"]["home"] is None
    assert ls["synthetic_xg_lambda"]["source_home"] == "NO_XG_FIELD"
    assert ls["goals_only_lambda"]["home"] is None
    assert ls["goals_only_lambda"]["source_home"] == "NO_AVG_GOALS_FOR"


# ── 5. 15789 Under 2.5 classified deterministically ───────────────────────────

def test_15789_classified_production_compatible_not_plain_robust():
    out = _run_audit()
    tm = out["audits"][0]["target_market"]
    # NOT plain "PRODUCTION_PARITY_ROBUST" — must carry production-compatible qualifier
    assert tm["classification"] == "PRODUCTION_COMPATIBLE_ROBUST"
    assert tm["classification"] != "PRODUCTION_PARITY_ROBUST"
    # Source-sensitivity flags
    assert tm["source_sensitivity"] == "LAMBDA_SOURCE_SENSITIVE"
    assert tm["lambda_source_sensitivity"] == "EDGE_DEPENDS_ON_OPPONENT_ADJUSTED_LAMBDA"
    assert "LAMBDA_SOURCE_SENSITIVE" in tm["flags"]
    assert "SYNTHETIC_XG_MODE_FAILS" in tm["flags"]
    assert "GOALS_ONLY_MODE_FAILS" in tm["flags"]
    assert tm["production_candidate_allowed"] is False
    # production-compatible edge positive; raw modes flip negative
    rows = {r["mode"]: r for r in tm["lambda_mode_results"]}
    assert rows["production_compatible_lambda"]["edge"] > 0
    assert rows["production_compatible_lambda"]["passes"] is True
    assert rows["goals_only_lambda"]["edge"] <= 0
    assert rows["synthetic_xg_lambda"]["edge"] <= 0


def test_classification_deterministic():
    a = _run_audit()["audits"][0]["target_market"]["classification"]
    b = _run_audit()["audits"][0]["target_market"]["classification"]
    assert a == b


# ── 6 & 7. Production candidate gate ───────────────────────────────────────────

def test_production_candidate_gate_present_and_blocked():
    out = _run_audit()
    g = out["audits"][0]["production_candidate_gate"]
    assert g["eligible"] is False
    # 15789 is source-sensitive → gate reason reflects that, not just no-forward-sample
    assert g["reason"] == "LAMBDA_SOURCE_SENSITIVE"
    assert g["model_core_parity"] == "PRODUCTION_COMPATIBLE_ROBUST"
    assert g["production_candidate_allowed"] is False
    assert "EDGE_DEPENDS_ON_OPPONENT_ADJUSTED_LAMBDA" in g["blocking_flags"]
    for req in ("FORWARD_SAMPLE_MIN_100", "CALIBRATION_VALIDATED",
                "LLM_REMOVED_FROM_DECISION_PATH", "PIT_SAFE_FEATURES"):
        assert req in g["requires"]


# ── 8. LLM decision-path audit ────────────────────────────────────────────────

def test_decision_path_audit_present():
    out = _run_audit()
    dp = out["decision_path_audit"]
    assert dp["production_uses_llm_for_market_pick"] is True
    assert dp["shadow_uses_llm_for_market_pick"] is False
    assert dp["production_candidate_requires_llm_removal"] is True


# ── 9-12. Guardrails (source inspection) ──────────────────────────────────────

def test_no_prediction_or_best_bet_or_market_service_writes():
    import inspect
    import backend.tools.audit_shadow_lambda_production_parity as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src
    assert ".best_bet =" not in src
    assert "_python_select_markets" not in src


def test_no_llm_call_in_tool():
    import inspect
    import backend.tools.audit_shadow_lambda_production_parity as mod
    src = inspect.getsource(mod)
    # The tool inspects market_service source for the audit (token strings appear in
    # a grep list), but never CALLS an LLM. Ban actual call/invocation syntax.
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat",
                   ".generate(", "client.responses"):
        assert banned not in src, f"banned LLM call: {banned!r}"


# ── 13. Only 1xBet ─────────────────────────────────────────────────────────────

def test_bookmaker_is_1xbet():
    out = _run_audit()
    assert out["bookmaker"] == "1xBet"


# ── Input validation ───────────────────────────────────────────────────────────

def test_invalid_prob_engine_raises():
    from backend.tools.audit_shadow_lambda_production_parity import run
    with pytest.raises(ValueError, match="prob_engine"):
        run(match_ids=[15789], prob_engine="simple_poisson_v1", selector="shadow_v2")


def test_invalid_selector_raises():
    from backend.tools.audit_shadow_lambda_production_parity import run
    with pytest.raises(ValueError, match="selector"):
        run(match_ids=[15789], prob_engine="shadow_v2", selector="none")
