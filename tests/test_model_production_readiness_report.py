"""
Tests for report_model_production_readiness.py (Phase 14).
"""
from __future__ import annotations

import json


def _run():
    from backend.tools.report_model_production_readiness import run
    return run()


# ── 1. ready_for_production false ──────────────────────────────────────────────

def test_not_ready_for_production():
    out = _run()
    assert out["ready_for_production"] is False


# ── 2. DC-NT diagnostic validation in passed ──────────────────────────────────

def test_dc_nt_validation_passed():
    out = _run()
    assert "DC_NT_DIAGNOSTIC_VALIDATION" in out["passed"]


# ── 3. Forward sample blocker present ──────────────────────────────────────────

def test_forward_sample_blocker():
    out = _run()
    assert any("FORWARD_SAMPLE" in b for b in out["blocked"])


# ── 4. Calibration blocker present ─────────────────────────────────────────────

def test_calibration_blocker():
    out = _run()
    assert any("CALIBRATION" in b for b in out["blocked"])


# ── 5. PIT-safe blocker present ────────────────────────────────────────────────

def test_pit_safe_blocker():
    out = _run()
    assert not any("PIT_SAFE" in b for b in out["blocked"])
    assert "PIT_SAFE_FEATURE_CHAIN_AVAILABLE" in out["passed"]


# ── 6. LLM production blocker present ──────────────────────────────────────────

def test_llm_production_blocker():
    out = _run()
    assert any("LLM" in b for b in out["blocked"])


# ── 7. Report JSON serializable ───────────────────────────────────────────────

def test_json_serializable():
    out = _run()
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["tool"] == "report_model_production_readiness"


# ── 8. No DB writes (source inspection) ───────────────────────────────────────

def test_no_db_writes():
    import inspect
    import backend.tools.report_model_production_readiness as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src
    assert "SessionLocal" not in src  # readiness report needs no DB at all


# ── Extra: next steps + stage ─────────────────────────────────────────────────

def test_next_steps_and_stage():
    out = _run()
    assert out["current_stage"] == "SHADOW_PRODUCTION_CANDIDATE_PREP"
    assert len(out["next_fastest_steps"]) >= 1


# ── Phase 15: PIT contract blocker appears in readiness report ────────────────

def test_pit_contract_in_readiness():
    out = _run()
    pit = out["pit_safe_feature_contract"]
    assert pit["available"] is True
    assert pit["status"] == "READY_WITH_PIT_LAMBDA"
    assert pit["critical_features_safe"] is True
    assert pit["main_blockers"] == []


# ── Phase 16: PIT lambda adapter in readiness report ──────────────────────────

def test_pit_lambda_adapter_in_readiness():
    out = _run()
    pla = out["pit_lambda_adapter"]
    assert pla["available"] is True
    assert pla["status"] == "SAFE"
    assert "NO_FORWARD_SAMPLE_YET" in pla["remaining_blockers"]


# ── Phase 17: PIT synthetic-xG adapter in readiness report ────────────────────

def test_pit_synthetic_xg_adapter_in_readiness():
    out = _run()
    sx = out["pit_synthetic_xg_adapter"]
    assert sx["available"] is True
    assert sx["status"] == "PARTIAL"
    assert sx["safe_unavailable_fallback"] is True
    # SYNTHETIC_XG_CUTOFF_UNKNOWN must no longer be a blocker
    assert "SYNTHETIC_XG_CUTOFF_UNKNOWN" not in sx["remaining_blockers"]


def test_calibration_gate_remains_blocked():
    out = _run()
    assert out["calibration_gate"] == {
        "eligible": False,
        "reason": "INSUFFICIENT_PIT_SAFE_FORWARD_SAMPLE",
        "current_forward_sample": 0,
        "required_forward_sample": 100,
    }
