"""Tests for replay_pit_probability_engine_ablation.py (Phase 23)."""
from __future__ import annotations

import json
import inspect
from datetime import datetime
from unittest.mock import MagicMock, patch

_KICKOFF = datetime(2026, 6, 1, 18, 0, 0)
_CASE_STUDY_ID = 15789


def _mk_match(mid: int, hs: int = 1, as_: int = 0):
    m = MagicMock()
    m.id = mid
    m.home_team = f"Home{mid}"
    m.away_team = f"Away{mid}"
    m.home_score = hs
    m.away_score = as_
    m.match_date = _KICKOFF
    m.league = "FIFA World Cup"
    return m


_PIT_RES = {
    "available": True, "blocked": False,
    "lambda_home": 0.835, "lambda_away": 1.703,
    "total_lambda": 2.538,
    "lambda_source": "compute_production_compatible_lambda_pit",
    "dc_applied": True,
    "opponent_adjustment_applied": True,
    "warnings": [], "trace": [],
    "fallback_used": False, "fallback_reason": None,
}

_VAR_RES = {
    "variance_available": True,
    "goals_for_var": 0.8,
    "n_matches": 12,
}

_ODDS_RES = {
    "totals_lines": [
        {"line": 2.5, "implied_over": 0.42, "implied_under": 0.55},
        {"line": 1.5, "implied_over": 0.72, "implied_under": 0.26},
    ],
    "totals": {"implied_under": 0.55},
}


def _run(**kwargs):
    """Patch all external dependencies and run the ablation."""
    import backend.tools.replay_pit_probability_engine_ablation as mod

    matches = [_mk_match(100 + i, hs=1, as_=2) for i in range(5)]

    with patch("backend.models.database.SessionLocal", return_value=MagicMock()), \
         patch("backend.tools.replay_pit_safe_model_core._ended_matches",
               return_value=matches), \
         patch("backend.tools.replay_pit_safe_model_core._production_pit_lambda",
               return_value=_PIT_RES), \
         patch("backend.tools.replay_pit_safe_model_core._team_variance_asof",
               return_value=_VAR_RES), \
         patch("backend.tools.replay_pit_safe_model_core._aware",
               side_effect=lambda v: v), \
         patch("backend.services.odds_service.get_odds_summary",
               return_value=_ODDS_RES):
        return mod.run(min_ended_matches=5, **kwargs)


# ── 1. All engines appear ──────────────────────────────────────────────────────

def test_all_engines_present():
    out = _run()
    expected = {
        "poisson_independent",
        "negative_binomial_pit_variance",
        "shadow_v2_current",
        "production_compatible_current",
        "dixon_coles_pit",
    }
    assert expected.issubset(set(out["metrics_by_engine"].keys()))


# ── 2. All engines use same canonical PIT lambda ───────────────────────────────

def test_all_engines_same_lambda_source():
    import backend.tools.replay_pit_probability_engine_ablation as mod
    src = inspect.getsource(mod)
    assert "compute_production_compatible_lambda_pit" in src
    # The single lambda fetch is reused by all engines
    assert "_ENGINES" in src
    # All engines receive the same lh, la from the same pit call
    assert "for eng_name, eng_fn in _ENGINES.items()" in src


# ── 3. Engine output has provenance ───────────────────────────────────────────

def test_engine_output_has_provenance():
    out = _run()
    for eng, metrics in out["metrics_by_engine"].items():
        assert "n" in metrics, f"engine {eng} missing n"
        assert "brier_1x2" in metrics, f"engine {eng} missing brier_1x2"
        assert "logloss_1x2" in metrics, f"engine {eng} missing logloss_1x2"
    assert out["lambda_source_canonical"] == "compute_production_compatible_lambda_pit"


# ── 4. NB fallback explicit when variance unavailable ─────────────────────────

def test_nb_explicit_fallback_when_variance_unavailable():
    import backend.tools.replay_pit_probability_engine_ablation as mod
    # Call NB engine directly with SAFE_UNAVAILABLE
    ep = mod._engine_nb_pit_variance(0.8, 1.6, variance_ctx=None,
                                      pit_variance_status="SAFE_UNAVAILABLE")
    assert ep["fallback_used"] is True
    assert ep["fallback_reason"] == "PIT_VARIANCE_SAFE_UNAVAILABLE"
    assert ep.get("fallback_engine") == "NB_ENGINE_FALLBACK_TO_POISSON"
    assert ep["model_used"] == "Poisson_only"


# ── 5. No silent fallback ─────────────────────────────────────────────────────

def test_no_silent_fallback():
    import backend.tools.replay_pit_probability_engine_ablation as mod
    # If NB variance available, fallback_used must be False
    ep = mod._engine_nb_pit_variance(
        1.2, 0.9,
        variance_ctx={"var_home": 1.5, "var_away": 1.2, "n_matches": 15},
        pit_variance_status="SAFE",
    )
    # NB should succeed (var > mean in at least one case)
    # Either no fallback, or explicit reason if overdispersion fails
    if ep["fallback_used"]:
        assert ep["fallback_reason"] is not None, "Silent fallback — missing reason"


# ── 6. Brier/logloss metrics present ──────────────────────────────────────────

def test_metrics_present():
    out = _run()
    required_keys = [
        "brier_1x2", "logloss_1x2", "top_pick_accuracy",
        "brier_under_2_5", "logloss_under_2_5",
        "brier_btts", "logloss_btts",
        "total_goals_mae", "total_goals_rmse",
    ]
    for eng, m in out["metrics_by_engine"].items():
        for k in required_keys:
            assert k in m, f"engine {eng} missing metric {k}"


# ── 7. Decision stability present ────────────────────────────────────────────

def test_decision_stability_present():
    out = _run()
    stabs = out.get("decision_stability", [])
    assert len(stabs) > 0, "decision_stability list empty"
    for s in stabs:
        assert "engine_pair" in s
        assert "matches_compared" in s
        assert "same_primary_market_rate" in s
        assert "same_pass_fail_rate" in s
        assert "flip_count" in s
        assert "dangerous_flip_count" in s


# ── 8. Dangerous flips detected (key present even if 0) ──────────────────────

def test_dangerous_flips_key_present():
    out = _run()
    for s in out.get("decision_stability", []):
        assert "dangerous_flip_count" in s
        assert isinstance(s["dangerous_flip_count"], int)
        assert "top_dangerous_flips" in s


# ── 9. Case study 15789 present ───────────────────────────────────────────────

def test_case_study_15789_present():
    out = _run(case_study_match_id=_CASE_STUDY_ID)
    cs = out.get("case_study", {})
    assert cs["match_id"] == _CASE_STUDY_ID
    # Either in sample or standalone — both should be present
    assert cs is not None


# ── 10. Probability engine verdict exists ────────────────────────────────────

def test_probability_engine_verdict_exists():
    out = _run()
    v = out.get("probability_engine_verdict", {})
    assert "recommended_engine" in v
    assert "accepted" in v
    assert "reason" in v
    assert "candidate_for_shadow_v2" in v
    assert "requires_calibration" in v
    assert "requires_forward_validation" in v


# ── 11. production_candidate always False ────────────────────────────────────

def test_production_candidate_false():
    out = _run()
    v = out["probability_engine_verdict"]
    assert v["production_candidate"] is False


# ── 12. No Prediction writes ──────────────────────────────────────────────────

def test_no_prediction_writes():
    import backend.tools.replay_pit_probability_engine_ablation as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src


# ── 13. No Match.best_bet update ────────────────────────────────────────────

def test_no_best_bet_update():
    import backend.tools.replay_pit_probability_engine_ablation as mod
    src = inspect.getsource(mod)
    assert ".best_bet =" not in src
    assert "best_bet.update" not in src


# ── 14. No production market selection ───────────────────────────────────────

def test_no_production_market_selection():
    import backend.tools.replay_pit_probability_engine_ablation as mod
    src = inspect.getsource(mod)
    assert "_python_select_markets(" not in src
    assert "market_service" not in src


# ── 15. No LLM call ──────────────────────────────────────────────────────────

def test_no_llm_call():
    import backend.tools.replay_pit_probability_engine_ablation as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat",
                   "llm_service.generate", "llm_service.predict"):
        assert banned not in src, f"LLM call found: {banned}"
    # guardrail output
    out = _run()
    g = out.get("llm_guardrail", {})
    assert g["llm_called"] is False
    assert g["llm_call_count"] == 0
    assert g["status"] in ("OK_PROVIDER_INIT_ONLY", "OK_NO_PROVIDER")


# ── 16. No calibration fitting ───────────────────────────────────────────────

def test_no_calibration_fitting():
    import backend.tools.replay_pit_probability_engine_ablation as mod
    src = inspect.getsource(mod)
    for banned in ("calibration.fit", "platt_coefficients", "LogisticRegression",
                   "IsotonicRegression", "fit_platt"):
        assert banned not in src, f"calibration call found: {banned}"


# ── 17. No LightGBM/XGBoost/CatBoost ────────────────────────────────────────

def test_no_ml_frameworks():
    import backend.tools.replay_pit_probability_engine_ablation as mod
    src = inspect.getsource(mod)
    for banned in ("LightGBM", "XGBoost", "CatBoost", "lightgbm", "xgboost", "catboost"):
        assert banned not in src, f"banned ML framework: {banned}"


# ── 18. Provider init ≠ LLM called ───────────────────────────────────────────

def test_provider_init_not_llm_called():
    out = _run()
    g = out.get("llm_guardrail", {})
    # provider_initialized can be True (config loaded) but llm_called must be False
    assert g["llm_call_count"] == 0
    assert g["llm_called"] is False
    if g["provider_initialized"]:
        assert g["status"] == "OK_PROVIDER_INIT_ONLY"


# ── 19. JSON serializable ─────────────────────────────────────────────────────

def test_json_serializable():
    out = _run()
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["tool"] == "replay_pit_probability_engine_ablation"
    assert "metrics_by_engine" in parsed


# ── 20. Delta vs poisson_independent calculated ──────────────────────────────

def test_delta_vs_poisson_calculated():
    out = _run()
    d = out.get("delta_vs_poisson_independent", {})
    assert "poisson_independent" in d
    # base delta must be zero
    base = d["poisson_independent"]
    for v in base.values():
        assert abs(v) < 1e-9, f"self-delta non-zero: {base}"
    # other engines have delta keys
    for eng in ("shadow_v2_current", "negative_binomial_pit_variance", "dixon_coles_pit"):
        assert eng in d
        assert "logloss_1x2" in d[eng]


# ── 21. Total goals MAE ~equal across engines (same λ) ───────────────────────

def test_total_goals_mae_stable_across_engines():
    """Same λ → total_goals_mae should be identical (lambda not modified by engine)."""
    out = _run()
    maes = [m.get("total_goals_mae") for m in out["metrics_by_engine"].values()
            if m.get("total_goals_mae") is not None]
    if len(maes) >= 2:
        spread = max(maes) - min(maes)
        assert spread < 1e-4, f"MAE spread too large: {spread} — engine is changing lambda"


# ── 22. 1xBet only enforcement ───────────────────────────────────────────────

def test_1xbet_only():
    import pytest
    with pytest.raises(ValueError, match="1xBet"):
        _run(odds_bookmaker="Bet365")


# ── 23. Case study has per-engine u25 and edge fields ────────────────────────

def test_case_study_per_engine_fields():
    out = _run(case_study_match_id=100)  # use match in sample
    cs = out.get("case_study", {})
    # Should have per-engine entries
    for eng in ("poisson_independent", "shadow_v2_current"):
        assert f"{eng}_u25" in cs, f"missing {eng}_u25 in case study"
        assert f"{eng}_decision" in cs, f"missing {eng}_decision in case study"


# ── 24. Bookmaker field present ───────────────────────────────────────────────

def test_bookmaker_field():
    out = _run()
    assert out["bookmaker"] == "1xBet"


# ── 25. Top U2.5 delta list present ──────────────────────────────────────────

def test_top_u25_delta_list_present():
    out = _run()
    deltas = out.get("top_u25_probability_delta_matches", [])
    assert isinstance(deltas, list)
    for entry in deltas:
        assert "match_id" in entry
        assert "u25_delta" in entry
        assert "poisson_u25" in entry
        assert "sv2_u25" in entry
