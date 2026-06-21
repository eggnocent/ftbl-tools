"""Tests for run_candidate_calibration_experiment.py (Phase 26)."""
from __future__ import annotations

import inspect
import json
from datetime import datetime
from unittest.mock import MagicMock, patch

_KICKOFF = datetime(2026, 6, 1, 18, 0, 0)
_MATCH_IDS = list(range(100, 120))


def _mk_match(mid: int, hs: int = 1, as_: int = 2):
    m = MagicMock()
    m.id = mid
    m.home_team = f"H{mid}"
    m.away_team = f"A{mid}"
    m.home_score = hs
    m.away_score = as_
    m.match_date = _KICKOFF
    m.league = "FIFA World Cup"
    return m


_PIT = {
    "available": True,
    "blocked": False,
    "lambda_home": 0.95,
    "lambda_away": 1.45,
    "lambda_source": "compute_production_compatible_lambda_pit",
    "dc_applied": True,
    "opponent_adjustment_applied": True,
    "warnings": [],
    "trace": [],
}


def _run(n_matches: int = 20, **kwargs):
    from backend.tools import run_candidate_calibration_experiment as mod
    matches = [_mk_match(100 + i, hs=i % 2, as_=1) for i in range(n_matches)]
    with patch("backend.models.database.SessionLocal", return_value=MagicMock()), \
         patch("backend.tools.replay_pit_safe_model_core._ended_matches",
               return_value=matches), \
         patch("backend.tools.replay_pit_safe_model_core._production_pit_lambda",
               return_value=_PIT), \
         patch("backend.tools.replay_pit_safe_model_core._aware",
               side_effect=lambda v: v):
        return mod.run(min_ended_matches=n_matches, **kwargs)


# ── 1. Contract loaded and validated ──────────────────────────────────────────

def test_contract_loaded():
    out = _run()
    assert out["contract_valid"] is True
    assert out["bookmaker"] == "1xBet"
    cfg = out["configuration"]
    assert cfg["probability_engine"] == "poisson_independent"
    assert cfg["uses_llm"] is False
    assert cfg["calibration"] == "none"
    assert cfg["production_allowed"] is False


# ── 2. All required dimensions present ───────────────────────────────────────

def test_dimensions_present():
    out = _run()
    dims = {d["dimension"] for d in out["dimensions"]}
    for required in ("one_x_two_temperature", "under_2_5", "btts_yes"):
        assert required in dims, f"missing dimension: {required}"


# ── 3. Verdict present ───────────────────────────────────────────────────────

def test_verdict_present():
    out = _run()
    v = out.get("calibration_experiment_verdict", {})
    assert "status" in v
    assert "production_calibration_allowed" in v
    assert "calibration_artifact_written" in v
    assert "recommended_calibrators" in v
    assert "recommended_next_phase" in v


# ── 4. Validation n < 100 → INSUFFICIENT_VALIDATION_SAMPLE ──────────────────

def test_insufficient_validation_sample():
    out = _run(n_matches=20)
    v = out["calibration_experiment_verdict"]
    assert v["status"] == "INSUFFICIENT_VALIDATION_SAMPLE"
    assert v["production_calibration_allowed"] is False


# ── 5. Sample counts reflect split ───────────────────────────────────────────

def test_sample_counts_correct():
    out = _run(n_matches=20, train_ratio=0.70)
    sc = out["sample_counts"]
    assert sc["train"] + sc["validation"] == sc["all"]
    assert sc["train"] == 14  # 70% of 20
    assert sc["validation"] == 6


# ── 6. JSON serializable ─────────────────────────────────────────────────────

def test_json_serializable():
    out = _run()
    parsed = json.loads(json.dumps(out, default=str))
    assert "calibration_experiment_verdict" in parsed


# ── 7. No calibration artifact written ───────────────────────────────────────

def test_no_artifact_written():
    out = _run()
    assert out["calibration_artifact_written"] is False
    assert out["calibration_experiment_verdict"]["calibration_artifact_written"] is False


# ── 8. No production writes ───────────────────────────────────────────────────

def test_no_production_writes():
    import backend.tools.run_candidate_calibration_experiment as mod
    src = inspect.getsource(mod)
    for banned in ("db.add(", "db.commit(", ".best_bet ="):
        assert banned not in src, f"banned: {banned}"


# ── 9. No LLM call ───────────────────────────────────────────────────────────

def test_no_llm_call():
    import backend.tools.run_candidate_calibration_experiment as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "openai.chat", "ollama.chat",
                   "llm_service.generate", "chat_stream("):
        assert banned not in src, f"banned LLM: {banned}"
    out = _run()
    assert out["llm_guardrail"]["uses_llm"] is False
    assert out["llm_guardrail"]["llm_call_count"] == 0
    assert out["llm_guardrail"]["status"] == "OK_NO_LLM"


# ── 10. No market selection ───────────────────────────────────────────────────

def test_no_market_selection():
    import backend.tools.run_candidate_calibration_experiment as mod
    src = inspect.getsource(mod)
    assert "_python_select_markets(" not in src


# ── 11. No LightGBM / XGBoost / CatBoost ────────────────────────────────────

def test_no_ml_framework():
    """Check actual import/usage patterns, not docstring mentions."""
    import backend.tools.run_candidate_calibration_experiment as mod
    src = inspect.getsource(mod)
    for banned in ("import lightgbm", "from lightgbm", "lgb.train",
                   "import xgboost", "from xgboost", "xgb.train",
                   "import catboost", "from catboost",
                   "from sklearn", "import sklearn"):
        assert banned not in src, f"banned ML import: {banned}"


# ── 12. production_calibration_allowed always False ──────────────────────────

def test_production_calibration_false():
    out = _run()
    assert out["production_calibration_allowed"] is False
    assert out["calibration_experiment_verdict"]["production_calibration_allowed"] is False


# ── 13. used_for_final_prediction always False ───────────────────────────────

def test_used_for_final_prediction_false():
    out = _run()
    assert out["used_for_final_prediction"] is False
    assert out["production_write"] is False


# ── 14. Reliability bins present in each dimension ───────────────────────────

def test_reliability_bins_in_dimensions():
    out = _run()
    for d in out["dimensions"]:
        b = d.get("validation_reliability_bins")
        assert b is not None, f"{d['dimension']} missing reliability bins"
        assert "raw" in b
        assert "calibrated" in b


# ── 15. Candidate report includes calibration_experiment block ────────────────

def test_candidate_report_has_experiment_block():
    from backend.tools.report_shadow_candidate_v1 import run
    from datetime import datetime
    from unittest.mock import MagicMock, patch
    matches = [_mk_match(200 + i) for i in range(5)]
    pit = {
        "available": True, "blocked": False,
        "lambda_home": 0.9, "lambda_away": 1.5,
        "lambda_source": "compute_production_compatible_lambda_pit",
        "dc_applied": True, "opponent_adjustment_applied": True,
        "warnings": [], "trace": [],
    }
    with patch("backend.models.database.SessionLocal", return_value=MagicMock()), \
         patch("backend.tools.replay_pit_safe_model_core._ended_matches",
               return_value=matches), \
         patch("backend.tools.replay_pit_safe_model_core._production_pit_lambda",
               return_value=pit), \
         patch("backend.tools.replay_pit_safe_model_core._aware",
               side_effect=lambda v: v):
        out = run(min_ended_matches=5)
    assert "calibration_experiment" in out
    ce = out["calibration_experiment"]
    assert ce["production_calibration_allowed"] is False
    assert ce["artifact_written"] is False


# ── 16. Readiness has calibration_experiment block ───────────────────────────

def test_readiness_has_experiment_block():
    from backend.tools.report_model_production_readiness import run
    out = run()
    assert "calibration_experiment" in out
    ce = out["calibration_experiment"]
    assert ce["production_calibration_allowed"] is False
    assert ce["artifact_written"] is False


# ── 17. Readiness still blocked by CALIBRATION_NOT_VALIDATED ─────────────────

def test_readiness_still_blocked():
    from backend.tools.report_model_production_readiness import run
    out = run()
    assert "CALIBRATION_NOT_VALIDATED" in out["blocked"]
    # New passed item added
    assert "CALIBRATION_EXPERIMENT_DIAGNOSTIC_AVAILABLE" in out["passed"]


# ── 18. Invalid contract raises ───────────────────────────────────────────────

def test_invalid_contract_raises():
    with pytest.raises(KeyError):
        _run(candidate_contract="nonexistent_xyz_abc")


import pytest
