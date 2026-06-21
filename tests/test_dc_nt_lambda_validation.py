"""
Tests for validate_dc_nt_lambda_model.py (Phase 13).

Uses mocked DB / match data so no network is required.
"""
from __future__ import annotations

import json
import pytest
from unittest.mock import MagicMock, patch


def _run(min_matches=20, include_case_study=None):
    from backend.tools import validate_dc_nt_lambda_model as mod
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.all.return_value = []  # No matches
    with patch("backend.models.database.SessionLocal", return_value=mock_db):
        return mod.run(
            competition_scope="national_team",
            min_ended_matches=min_matches,
            prob_engine="shadow_v2",
            odds_bookmaker="1xBet",
            include_case_study=include_case_study,
        )


# ── 1. JSON serializable ──────────────────────────────────────────────────────

def test_output_json_serializable():
    out = _run()
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["tool"] == "validate_dc_nt_lambda_model"
    assert parsed["bookmaker"] == "1xBet"


# ── 2. All lambda modes present ────────────────────────────────────────────────

def test_lambda_modes_structure():
    from backend.tools.validate_dc_nt_lambda_model import _MODES
    out = _run()
    mbm = out["metrics_by_mode"]
    for mode in _MODES:
        assert mode in mbm


# ── 3. No fake λ values (insufficient sample returns nulls) ────────────────────

def test_no_metrics_when_no_sample():
    out = _run()
    assert out["sample_count"] == 0
    assert out["sample_status"] == "NO_ENDED_NT_MATCHES"
    for metrics in out["metrics_by_mode"].values():
        assert metrics.get("n") == 0
        assert metrics.get("brier_under_2_5") is None


# ── 4. Insufficient sample status works ───────────────────────────────────────

def test_insufficient_sample_status():
    out = _run(min_matches=100)
    # Still 0 matches mocked, so status is NO_ENDED_NT_MATCHES (not INSUFFICIENT)
    assert out["sample_status"] == "NO_ENDED_NT_MATCHES"


# ── 5. Weight grid includes 0/25/50/75/100 ───────────────────────────────────

def test_weight_grid_present():
    from backend.tools.validate_dc_nt_lambda_model import _WEIGHT_GRID
    out = _run()
    grid = out["dc_nt_weight_grid"]
    grid_weights = [g["weight"] for g in grid]
    assert set(grid_weights) == set(_WEIGHT_GRID)


# ── 6. Metrics contain required fields ─────────────────────────────────────────

def test_metrics_fields_present():
    out = _run()
    for metrics in out["metrics_by_mode"].values():
        assert "n" in metrics
        assert "brier_under_2_5" in metrics
        assert "logloss_under_2_5" in metrics
        assert "total_goals_mae" in metrics


# ── 7. PIT warning prevents promotion evidence ────────────────────────────────

def test_pit_warning_blocks_promotion():
    out = _run()
    eq = out["evidence_quality"]
    assert eq["promotion_evidence"] is False
    # When no sample, reason is "NO_SAMPLE"; when sample exists, reason mentions PIT
    assert eq["reason"] in ("NO_SAMPLE", "HISTORICAL_FEATURES_NOT_FULLY_POINT_IN_TIME_SAFE")
    assert eq["usable_for"] in ("none", "model_diagnostics_only")


# ── 8. Current weight assessment exists ───────────────────────────────────────

def test_current_weight_assessment():
    out = _run()
    cwa = out["current_weight_assessment"]
    assert "status" in cwa
    assert "reason" in cwa
    assert "current_weight" in cwa


# ── 9. Case study optional, handled gracefully ────────────────────────────────

def test_case_study_absent_when_not_requested():
    out = _run(include_case_study=None)
    assert out.get("case_study") is None


# ── 10. Promotion gate eligible=false ─────────────────────────────────────────

def test_promotion_gate_blocked():
    out = _run()
    pg = out["promotion_gate"]
    assert pg["eligible"] is False
    assert pg["reason"] == "NO_VALIDATED_DC_NT_SAMPLE"
    assert "MIN_NT_SAMPLE_100" in pg["required"]
    assert "PIT_SAFE_FEATURES" in pg["required"]


# ── 11-16. Guardrails (source inspection) ────────────────────────────────────

def test_no_db_or_best_bet_writes():
    import inspect
    import backend.tools.validate_dc_nt_lambda_model as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src
    assert ".best_bet =" not in src


def test_no_production_market_service_change():
    import inspect
    import backend.tools.validate_dc_nt_lambda_model as mod
    src = inspect.getsource(mod)
    assert "_python_select_markets" not in src


def test_no_llm_call():
    import inspect
    import backend.tools.validate_dc_nt_lambda_model as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat"):
        assert banned not in src, f"banned LLM call: {banned!r}"


def test_bookmaker_is_1xbet():
    out = _run()
    assert out["bookmaker"] == "1xBet"


def test_shadow_only_no_production_write():
    out = _run()
    assert out["used_for_final_prediction"] is False
    assert out["production_write"] is False


# ── Input validation ───────────────────────────────────────────────────────────

def test_invalid_prob_engine_raises():
    from backend.tools.validate_dc_nt_lambda_model import run
    with pytest.raises(ValueError, match="prob_engine"):
        run(prob_engine="simple_poisson_v1")


def test_invalid_scope_raises():
    from backend.tools.validate_dc_nt_lambda_model import run
    with pytest.raises(ValueError, match="national_team"):
        run(competition_scope="domestic_leagues")
