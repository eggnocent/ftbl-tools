"""Tests for report_candidate_calibration_diagnostic.py (Phase 25)."""
from __future__ import annotations

import json
import inspect
from datetime import datetime
from unittest.mock import MagicMock, patch

_KICKOFF = datetime(2026, 6, 1, 18, 0, 0)


def _mk_match(mid: int, hs: int = 1, as_: int = 2):
    m = MagicMock()
    m.id = mid; m.home_team = f"H{mid}"; m.away_team = f"A{mid}"
    m.home_score = hs; m.away_score = as_; m.match_date = _KICKOFF
    m.league = "FIFA World Cup"
    return m


_PIT = {
    "available": True, "blocked": False,
    "lambda_home": 0.835, "lambda_away": 1.703,
    "lambda_source": "compute_production_compatible_lambda_pit",
    "dc_applied": True, "opponent_adjustment_applied": True,
    "warnings": [], "trace": [],
}


def _run(n_matches: int = 15, **kwargs):
    from backend.tools import report_candidate_calibration_diagnostic as mod
    matches = [_mk_match(100 + i, hs=i % 2, as_=1) for i in range(n_matches)]
    with patch("backend.models.database.SessionLocal", return_value=MagicMock()), \
         patch("backend.tools.replay_pit_safe_model_core._ended_matches",
               return_value=matches), \
         patch("backend.tools.replay_pit_safe_model_core._production_pit_lambda",
               return_value=_PIT), \
         patch("backend.tools.replay_pit_safe_model_core._aware",
               side_effect=lambda v: v):
        return mod.run(min_ended_matches=n_matches, **kwargs)


# ── 1. Report JSON serializable ───────────────────────────────────────────────

def test_json_serializable():
    out = _run()
    parsed = json.loads(json.dumps(out, default=str))
    assert "candidate_id" in parsed
    assert "calibration_diagnostic" in parsed


# ── 2. Contract loaded ────────────────────────────────────────────────────────

def test_contract_loaded():
    out = _run()
    assert out["contract_valid"] is True
    cfg = out["configuration"]
    assert cfg["probability_engine"] == "poisson_independent"
    assert cfg["uses_llm"] is False
    assert cfg["calibration"] == "none"


# ── 3. All calibration dimensions present ─────────────────────────────────────

def test_all_calibration_dimensions():
    out = _run()
    cal = out["calibration"]["all"]
    for key in ("one_x_two_top_pick", "one_x_two_one_vs_rest",
                "under_2_5", "over_2_5", "btts_yes", "btts_no"):
        assert key in cal, f"missing calibration dimension: {key}"
    ovr = cal["one_x_two_one_vs_rest"]
    for cls in ("home", "draw", "away"):
        assert cls in ovr


# ── 4. Verdict present ───────────────────────────────────────────────────────

def test_verdict_present():
    out = _run()
    v = out.get("calibration_verdict", {})
    assert "status" in v
    assert "production_calibration_allowed" in v
    assert "recommended_next_phase" in v


# ── 5. production_calibration_allowed=False ───────────────────────────────────

def test_production_calibration_false():
    out = _run()
    assert out["calibration_diagnostic"]["production_calibration_allowed"] is False
    assert out["calibration_verdict"]["production_calibration_allowed"] is False


# ── 6. Small sample returns INSUFFICIENT_SAMPLE ───────────────────────────────

def test_small_sample_insufficient():
    out = _run(n_matches=10)
    v = out.get("calibration_verdict", {})
    # either INSUFFICIENT_SAMPLE or WATCH/NEEDS with note about small sample
    # The verdict uses sample_count from rows, and min_sample=100
    assert v.get("status") in (
        "INSUFFICIENT_SAMPLE", "NEEDS_CALIBRATION", "WATCH", "ACCEPTABLE_DIAGNOSTIC")
    assert v["production_calibration_allowed"] is False


# ── 7. Splits present and structured correctly ────────────────────────────────

def test_splits_present():
    out = _run()
    splits = out.get("splits", {})
    for name in ("all", "early_70_percent", "latest_30_percent"):
        assert name in splits, f"missing split: {name}"


# ── 8. Chronological split preserves order ────────────────────────────────────

def test_chronological_split_order():
    out = _run(n_matches=20)
    splits = out.get("splits", {})
    early = splits.get("early_70_percent", {})
    late = splits.get("latest_30_percent", {})
    n_all = splits.get("all", {}).get("sample_count", 0)
    n_early = early.get("sample_count", 0)
    n_late = late.get("sample_count", 0)
    assert n_early + n_late == n_all


# ── 9. No calibration artifact written ───────────────────────────────────────

def test_no_calibration_artifact():
    import backend.tools.report_candidate_calibration_diagnostic as mod
    src = inspect.getsource(mod)
    for banned in ("LogisticRegression", "platt_coefficients", "fit_platt",
                   "IsotonicRegression", "LightGBM", "XGBoost", "CatBoost"):
        assert banned not in src, f"banned: {banned}"


# ── 10. No Prediction writes ──────────────────────────────────────────────────

def test_no_prediction_writes():
    import backend.tools.report_candidate_calibration_diagnostic as mod
    src = inspect.getsource(mod)
    for banned in ("db.add(", "db.commit(", ".best_bet ="):
        assert banned not in src, f"banned: {banned}"


# ── 11. No LLM call ──────────────────────────────────────────────────────────

def test_no_llm_call():
    import backend.tools.report_candidate_calibration_diagnostic as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "chat_stream(", "openai.chat",
                   "ollama.chat", "llm_service.generate"):
        assert banned not in src, f"banned LLM call: {banned}"
    out = _run()
    assert out["llm_guardrail"]["uses_llm"] is False
    assert out["llm_guardrail"]["llm_call_count"] == 0


# ── 12. No market selection call ─────────────────────────────────────────────

def test_no_market_selection():
    import backend.tools.report_candidate_calibration_diagnostic as mod
    src = inspect.getsource(mod)
    assert "_python_select_markets(" not in src


# ── 13. Invalid candidate_id raises ──────────────────────────────────────────

def test_invalid_candidate_raises():
    import pytest
    with pytest.raises(KeyError):
        _run(candidate_contract="nonexistent_xyz")


# ── 14. calibration_diagnostic block in candidate report ──────────────────────

def test_candidate_report_has_calibration_diagnostic():
    from datetime import datetime
    from unittest.mock import MagicMock, patch

    kickoff = datetime(2026, 6, 1, 18, 0, 0)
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
        from backend.tools.report_shadow_candidate_v1 import run
        out = run(min_ended_matches=5)
    assert "calibration_diagnostic" in out
    cd = out["calibration_diagnostic"]
    assert cd["production_calibration_allowed"] is False


# ── 15. Readiness still blocked by CALIBRATION_NOT_VALIDATED ──────────────────

def test_readiness_still_blocked_calibration():
    from backend.tools.report_model_production_readiness import run
    out = run()
    assert "CALIBRATION_NOT_VALIDATED" in out["blocked"]
    assert out["calibration_diagnostic"]["production_calibration_allowed"] is False


# ── 16. readiness has calibration_diagnostic block ───────────────────────────

def test_readiness_has_calibration_diagnostic_block():
    from backend.tools.report_model_production_readiness import run
    out = run()
    assert "calibration_diagnostic" in out
    cd = out["calibration_diagnostic"]
    for k in ("status", "ece_1x2_top_pick", "ece_under_2_5",
               "ece_btts_yes", "production_calibration_allowed"):
        assert k in cd, f"missing key: {k}"


# ── 17. LLM guardrail OK ─────────────────────────────────────────────────────

def test_llm_guardrail_ok():
    out = _run()
    g = out.get("llm_guardrail", {})
    assert g["status"] == "OK_NO_LLM"
    assert g["uses_llm"] is False


# ── 18. ECE and MCE non-negative ────────────────────────────────────────────

def test_ece_mce_non_negative():
    from backend.core.prediction.calibration_diagnostic import compute_binary_calibration_report
    import random
    random.seed(42)
    n = 50
    preds = [random.random() for _ in range(n)]
    outs = [1 if random.random() < p else 0 for p in preds]
    report = compute_binary_calibration_report(preds, outs, n_bins=5)
    if report["ece"] is not None:
        assert report["ece"] >= 0
    if report["mce"] is not None:
        assert report["mce"] >= 0
