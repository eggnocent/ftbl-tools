"""Tests for report_shadow_candidate_v1.py (Phase 24)."""
from __future__ import annotations

import json
import inspect
from datetime import datetime
from unittest.mock import MagicMock, patch

_KICKOFF = datetime(2026, 6, 1, 18, 0, 0)


def _mk_match(mid: int, hs: int = 1, as_: int = 0):
    m = MagicMock()
    m.id = mid; m.home_team = f"H{mid}"; m.away_team = f"A{mid}"
    m.home_score = hs; m.away_score = as_; m.match_date = _KICKOFF
    m.league = "FIFA World Cup"
    return m


_PIT_RES = {
    "available": True, "blocked": False,
    "lambda_home": 0.835, "lambda_away": 1.703,
    "total_lambda": 2.538,
    "lambda_source": "compute_production_compatible_lambda_pit",
    "dc_applied": True, "opponent_adjustment_applied": True,
    "warnings": [], "trace": [],
}


def _run(**kwargs):
    from backend.tools import report_shadow_candidate_v1 as mod
    matches = [_mk_match(100 + i, 1, 2) for i in range(5)]
    with patch("backend.models.database.SessionLocal", return_value=MagicMock()), \
         patch("backend.tools.replay_pit_safe_model_core._ended_matches",
               return_value=matches), \
         patch("backend.tools.replay_pit_safe_model_core._production_pit_lambda",
               return_value=_PIT_RES), \
         patch("backend.tools.replay_pit_safe_model_core._aware",
               side_effect=lambda v: v):
        return mod.run(min_ended_matches=5, **kwargs)


# ── 1. Candidate report JSON serializable ─────────────────────────────────────

def test_json_serializable():
    out = _run()
    parsed = json.loads(json.dumps(out, default=str))
    assert "candidate_id" in parsed
    assert "historical_replay" in parsed


# ── 2. Contract valid in output ───────────────────────────────────────────────

def test_contract_valid_in_output():
    out = _run()
    assert out["contract_valid"] is True
    assert out["contract_errors"] == []


# ── 3. Candidate_id matches ───────────────────────────────────────────────────

def test_candidate_id_matches():
    out = _run()
    assert out["candidate_id"] == "shadow_v2_pit_candidate_v1"


# ── 4. Historical replay has required keys ────────────────────────────────────

def test_historical_replay_keys():
    out = _run()
    hr = out["historical_replay"]
    assert hr is not None
    for k in ("sample_count", "brier_1x2", "logloss_1x2", "top_pick_accuracy",
              "brier_under_2_5", "logloss_under_2_5", "total_goals_mae", "total_goals_rmse"):
        assert k in hr, f"missing key: {k}"


# ── 5. Readiness production_candidate false ───────────────────────────────────

def test_readiness_production_candidate_false():
    out = _run()
    rd = out["readiness"]
    assert rd["production_candidate"] is False


# ── 6. Readiness blockers present ────────────────────────────────────────────

def test_readiness_blockers_present():
    out = _run()
    blockers = out["readiness"]["blockers"]
    # Phase 32: blocker name now reflects actual evidence count
    # With 4 evidence rows in DB → FORWARD_SAMPLE_MIN_20_NOT_MET; with 0 → NO_FORWARD_SAMPLE
    assert any(b.startswith("FORWARD_SAMPLE") or b == "NO_FORWARD_SAMPLE" for b in blockers)
    assert "CALIBRATION_NOT_VALIDATED" in blockers
    assert "PRODUCTION_LLM_PATH_NOT_REPLACED" in blockers
    assert "CANARY_ROLLBACK_NOT_CONFIGURED" in blockers


# ── 7. Replay accepts candidate-contract ─────────────────────────────────────

def test_replay_accepts_candidate_contract():
    out = _run(candidate_contract="shadow_v2_pit_candidate_v1")
    assert out["contract_valid"] is True
    assert out["candidate_id"] == "shadow_v2_pit_candidate_v1"


# ── 8. Invalid candidate_contract raises ──────────────────────────────────────

def test_invalid_candidate_contract_raises():
    import pytest
    with pytest.raises(KeyError):
        _run(candidate_contract="nonexistent_xyz")


# ── 9. LLM guardrail ok ──────────────────────────────────────────────────────

def test_llm_guardrail_ok():
    out = _run()
    g = out.get("llm_guardrail", {})
    assert g.get("uses_llm") is False
    assert g.get("llm_call_count") == 0
    assert g.get("status") == "OK_NO_LLM"


# ── 10. Configuration block present ───────────────────────────────────────────

def test_configuration_block_present():
    out = _run()
    cfg = out.get("configuration", {})
    assert cfg.get("probability_engine") == "poisson_independent"
    assert cfg.get("uses_llm") is False
    assert cfg.get("calibration") == "none"
    assert cfg.get("production_allowed") is False


# ── 11. No production writes ──────────────────────────────────────────────────

def test_no_production_writes():
    import backend.tools.report_shadow_candidate_v1 as mod
    src = inspect.getsource(mod)
    for banned in ("db.add(", "db.commit(", ".best_bet ="):
        assert banned not in src, f"banned: {banned}"


# ── 12. No LLM call ──────────────────────────────────────────────────────────

def test_no_llm_call():
    import backend.tools.report_shadow_candidate_v1 as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "chat_stream(", "openai.chat"):
        assert banned not in src, f"banned: {banned}"


# ── 13. No calibration fitting ───────────────────────────────────────────────

def test_no_calibration_fitting():
    import backend.tools.report_shadow_candidate_v1 as mod
    src = inspect.getsource(mod)
    for banned in ("calibration.fit", "fit_platt", "LogisticRegression"):
        assert banned not in src, f"banned: {banned}"


# ── 14. No ML frameworks ─────────────────────────────────────────────────────

def test_no_ml_frameworks():
    import backend.tools.report_shadow_candidate_v1 as mod
    src = inspect.getsource(mod)
    for banned in ("LightGBM", "XGBoost", "CatBoost"):
        assert banned not in src, f"banned: {banned}"


# ── 15. 1xBet only enforcement ───────────────────────────────────────────────

def test_1xbet_only_enforcement():
    """Contract bookmaker=1xBet is validated; changing it would raise."""
    from backend.core.prediction.shadow_candidate_contract import validate_shadow_candidate_contract
    bad_contract = {"candidate_id": "test", "scope": "national_team",
                    "bookmaker": "Pinnacle", "lambda_mode": "canonical_pit",
                    "lambda_source": "compute_production_compatible_lambda_pit",
                    "dc_applied": True, "opponent_adjustment_applied": True,
                    "probability_engine": "poisson_independent",
                    "market_selector": "shadow_v2",
                    "decision_contract": "llm_free_shadow_v1",
                    "use_pit_lambda": True, "uses_llm": False,
                    "calibration": "none", "production_allowed": False,
                    "reason": "test"}
    result = validate_shadow_candidate_contract(bad_contract)
    assert not result["valid"]
    assert any("BOOKMAKER" in e for e in result["errors"])
