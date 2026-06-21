"""Tests for V1 data source migration audit tool (Phase 30).

Covers audit_v1_data_source_migration.run() and helper functions.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest


def _run_audit(**kwargs):
    from backend.tools import audit_v1_data_source_migration as mod
    return mod.run(**kwargs)


# ── 1. Migration status READY when no blockers ───────────────────────────────

def test_migration_status_ready():
    out = _run_audit()
    assert out["migration_status"] in ("READY", "BLOCKED")
    # As long as our Phase 30 code is correctly wired, should be READY
    assert out["migration_status"] == "READY", f"Blockers: {out['blockers']}"


# ── 2. sofascore_in_decision_path is False ───────────────────────────────────

def test_sofascore_not_in_decision_path():
    out = _run_audit()
    assert out["sofascore_in_decision_path"] is False


# ── 3. WhoScored adapter available ───────────────────────────────────────────

def test_whoscored_adapter_available():
    out = _run_audit()
    assert out["whoscored_adapter_available"] is True


# ── 4. Existing PIT fallback available ───────────────────────────────────────

def test_existing_pit_fallback_available():
    out = _run_audit()
    assert out["existing_pit_fallback_available"] is True


# ── 5. No blockers in READY state ────────────────────────────────────────────

def test_no_blockers():
    out = _run_audit()
    assert out["blockers"] == [], f"Unexpected blockers: {out['blockers']}"


# ── 6. Contract valid ────────────────────────────────────────────────────────

def test_contract_check_valid():
    out = _run_audit()
    cc = out["contract_check"]
    assert cc["contract_found"] is True
    assert cc["contract_valid"] is True
    assert cc["allow_sofascore"] is False


# ── 7. Policy module importable and correct ───────────────────────────────────

def test_policy_module_check():
    out = _run_audit()
    pc = out["policy_module_check"]
    assert pc["module_importable"] is True
    assert pc["allow_sofascore"] is False
    assert pc["policy_ok"] is True


# ── 8. WhoScored adapter check correct ───────────────────────────────────────

def test_whoscored_adapter_check():
    out = _run_audit()
    wc = out["whoscored_adapter_check"]
    assert wc["adapter_importable"] is True
    assert wc["season_end_date_ok"] is True
    assert wc["completed_season_safe"] is True
    assert wc["not_yet_completed_season_unsafe"] is True


# ── 9. PIT lambda provenance wired ───────────────────────────────────────────

def test_pit_lambda_provenance_wired():
    out = _run_audit()
    pc = out["pit_lambda_provenance_check"]
    assert pc["provenance_wired"] is True
    assert pc["sofascore_used_false_present"] is True
    assert pc["adapter_has_provenance"] is True


# ── 10. PIT xG uses MatchStatistics (not sc_xg aggregate) ───────────────────

def test_pit_xg_source_safe():
    out = _run_audit()
    xc = out["pit_xg_source_check"]
    assert xc["pit_safe"] is True
    assert xc["uses_MatchStatistics"] is True
    assert xc["uses_sc_xg_aggregate"] is False


# ── 11. Module scan has V1 decision path modules ─────────────────────────────

def test_module_scan_has_decision_path():
    out = _run_audit()
    dp = out["module_sc_scan"]["v1_decision_path_modules"]
    module_names = [m["module"] for m in dp]
    assert "backend.core.prediction.pit_lambda_adapter" in module_names
    assert "backend.core.prediction.pit_xg_adapter" in module_names


# ── 12. No blocking violations in V1 decision path ───────────────────────────

def test_no_blocking_violations():
    out = _run_audit()
    bv = out["module_sc_scan"]["blocking_violations"]
    assert bv == [], f"Blocking violations: {bv}"


# ── 13. Output JSON serializable ─────────────────────────────────────────────

def test_output_json_serializable():
    out = _run_audit()
    parsed = json.loads(json.dumps(out, default=str))
    assert "migration_status" in parsed


# ── 14. output_json writes file ──────────────────────────────────────────────

def test_output_json_writes_file():
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        path = f.name
    _run_audit(output_json=path)
    content = json.loads(Path(path).read_text())
    assert content["migration_status"] in ("READY", "BLOCKED")


# ── 15. No Prediction writes ─────────────────────────────────────────────────

def test_no_prediction_writes():
    out = _run_audit()
    assert out["prediction_rows_written"] is False


# ── 16. No Match.best_bet update ─────────────────────────────────────────────

def test_no_best_bet_update():
    out = _run_audit()
    assert out["match_best_bet_updated"] is False


# ── 17. No LLM call ──────────────────────────────────────────────────────────

def test_no_llm_call():
    out = _run_audit()
    assert out["llm_guardrail"]["uses_llm"] is False
    assert out["llm_guardrail"]["llm_call_count"] == 0


# ── 18. No calibration fitting ───────────────────────────────────────────────

def test_no_calibration_fitting():
    out = _run_audit()
    assert out["calibration_fitted"] is False
