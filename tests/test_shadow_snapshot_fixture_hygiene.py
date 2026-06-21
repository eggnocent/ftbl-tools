"""
Phase 25.5 — Shadow Snapshot Fixture Hygiene.

Verifies that:
- test_real_db_simulate_four_matches uses tmp_path (no global /tmp dependency)
- no test hard-requires /tmp/shadow_prediction_snapshots.json to exist
- stale-file guards are present
- snapshot is JSON-serializable
- no Prediction writes, no best_bet, no LLM, no calibration
"""
from __future__ import annotations

import ast
import inspect
import json
import os
import textwrap
from pathlib import Path

import pytest

_ROOT = Path(__file__).parent.parent

# ── 1. test_real_db_simulate_four_matches uses tmp_path ───────────────────────

def test_simulation_test_uses_tmp_path():
    """test_real_db_simulate_four_matches must accept tmp_path, not hard-code /tmp."""
    src = (_ROOT / "tests" / "test_graph_shadow_market_simulation.py").read_text()
    # Find the function
    lines = src.splitlines()
    in_fn = False
    fn_lines: list[str] = []
    for line in lines:
        if "def test_real_db_simulate_four_matches" in line:
            in_fn = True
        if in_fn:
            fn_lines.append(line)
            # End of function: next unindented def
            if len(fn_lines) > 2 and line.strip() and not line.startswith("    ") and not line.startswith("def "):
                break
    fn_src = "\n".join(fn_lines)
    assert "tmp_path" in fn_src, (
        "test_real_db_simulate_four_matches must use pytest tmp_path fixture")
    assert '"/tmp/shadow_prediction_snapshots.json"' not in fn_src, (
        "test_real_db_simulate_four_matches must not hard-code /tmp global path")


# ── 2. No test hard-requires global /tmp snapshot to exist ────────────────────

def test_no_test_requires_global_tmp_snapshot():
    """No test may call open('/tmp/shadow...') or assert os.path.exists('/tmp/shadow...')
    without a preceding skip guard."""
    test_files = list((_ROOT / "tests").glob("test_*.py"))
    violations: list[str] = []
    for tf in test_files:
        src = tf.read_text()
        # Look for raw open() or exists() on /tmp/shadow_prediction_snapshots.json
        # WITHOUT a preceding pytest.skip guard
        lines = src.splitlines()
        for i, line in enumerate(lines):
            if "/tmp/shadow_prediction_snapshots.json" in line:
                # Check if this is inside a tmp_path block or has a skip guard nearby
                context = "\n".join(lines[max(0, i - 10): i + 3])
                has_skip = "pytest.skip" in context
                has_tmp_path = "tmp_path" in context or "str(snapshot_path)" in context
                # Helper functions that return None when absent are also graceful
                has_graceful_return = ("return None" in context or
                                       "if not path.exists()" in context or
                                       "if not os.path.exists" in context)
                if not has_skip and not has_tmp_path and not has_graceful_return:
                    violations.append(f"{tf.name}:{i+1}: {line.strip()}")
    assert not violations, (
        "Tests hard-require /tmp/shadow_prediction_snapshots.json without skip guard:\n"
        + "\n".join(violations))


# ── 3. Stale snapshot guard: explicit error codes present in simulation test ───

def test_stale_snapshot_guard_present():
    """test_real_db_simulate_four_matches must have explicit stale error codes."""
    src = (_ROOT / "tests" / "test_graph_shadow_market_simulation.py").read_text()
    for guard in ("MISSING_SNAPSHOT_FIXTURE", "SNAPSHOT_MATCH_ID_MISMATCH",
                  "SNAPSHOT_MATERIALIZE_ERROR"):
        assert guard in src, f"Missing stale guard: {guard}"


# ── 4. Materialize run → verifies snapshot existence ─────────────────────────

def test_materialize_snapshot_existence_check(tmp_path):
    """The hygiene-test pattern: materialize → assert exists → stale guard."""
    from backend.tools.materialize_shadow_prediction_snapshot import run as materialize
    _MATCH_IDS = [15796, 15789, 15786, 15787]
    snapshot_path = tmp_path / "hygiene_snapshot.json"
    mat = materialize(_MATCH_IDS, output_json=str(snapshot_path))
    # File must exist
    assert snapshot_path.exists(), "MISSING_SNAPSHOT_FIXTURE"
    # No errors during materialize
    assert mat["error_count"] == 0, f"SNAPSHOT_MATERIALIZE_ERROR: {mat['error_count']} errors"
    # Stale guard: check expected match IDs present
    snap_data = json.loads(snapshot_path.read_text())
    snap_ids = {r.get("match_id") for r in snap_data.get("results", [])}
    missing = set(_MATCH_IDS) - snap_ids
    assert not missing, f"SNAPSHOT_MATCH_ID_MISMATCH: missing {missing}"


# ── 5. Snapshot JSON serializable ────────────────────────────────────────────

def test_snapshot_json_serializable(tmp_path):
    from backend.tools.materialize_shadow_prediction_snapshot import run as materialize
    snapshot_path = tmp_path / "serial_check.json"
    mat = materialize([15796], output_json=str(snapshot_path))
    assert snapshot_path.exists()
    data = json.loads(snapshot_path.read_text())
    # Re-dump to confirm no non-serializable objects leaked
    re_dumped = json.dumps(data)
    assert len(re_dumped) > 10


# ── 6. No Prediction writes in materialize ───────────────────────────────────

def test_no_prediction_writes_materialize():
    import backend.tools.materialize_shadow_prediction_snapshot as mod
    src = inspect.getsource(mod)
    for banned in ("db.add(", "db.commit(", ".best_bet ="):
        assert banned not in src, f"banned: {banned}"


# ── 7. No Match.best_bet update in simulate ──────────────────────────────────

def test_no_best_bet_update_simulate():
    import backend.tools.simulate_graph_shadow_markets as mod
    src = inspect.getsource(mod)
    assert ".best_bet =" not in src, "simulate must not write Match.best_bet"


# ── 8. No LLM call in materialize or simulate ────────────────────────────────

def test_no_llm_call_snapshot_tools():
    import backend.tools.materialize_shadow_prediction_snapshot as mat_mod
    import backend.tools.simulate_graph_shadow_markets as sim_mod
    for mod in (mat_mod, sim_mod):
        src = inspect.getsource(mod)
        for banned in ("chat_completion(", "openai.chat", "ollama.chat",
                       "llm_service.generate"):
            assert banned not in src, f"{mod.__name__}: banned LLM call: {banned}"


# ── 9. No calibration fitting in snapshot tools ──────────────────────────────

def test_no_calibration_fitting_snapshot():
    import backend.tools.materialize_shadow_prediction_snapshot as mat_mod
    import backend.tools.simulate_graph_shadow_markets as sim_mod
    for mod in (mat_mod, sim_mod):
        src = inspect.getsource(mod)
        for banned in ("LogisticRegression", "fit_platt", "platt_coefficients",
                       "LightGBM", "XGBoost", "CatBoost"):
            assert banned not in src, f"{mod.__name__}: banned: {banned}"
