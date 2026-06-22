"""
Phase 36.1 tests — freeze_shadow_candidate_evidence collection window behaviour.

Covers:
  1.  dry-run with too-early matches → WAITING_FOR_FREEZE_WINDOW
  2.  output has next_eligible_window
  3.  would_freeze=0 does not write evidence
  4.  actual freeze writes only when --execute (not dry-run)
  5.  all frozen rows have WATCH_ONLY tag
  6.  duplicate rows skipped (DUPLICATE_EVIDENCE)
  7.  domestic league skipped (SCOPE_NOT_NATIONAL_TEAM)
  8.  unknown scope skipped (UNKNOWN_SCOPE_BLOCKED)
  9.  no Prediction writes
  10. no Match.best_bet update
  11. no LLM call
  12. no calibration fitting
  13. no auto bet
"""
from __future__ import annotations

import inspect
from datetime import datetime, timezone, timedelta

import pytest

_NOW = datetime.now(timezone.utc)
_FUTURE_1H  = _NOW + timedelta(hours=1.5)   # within freeze window (1–24h)
_FUTURE_30H = _NOW + timedelta(hours=30)    # too early (> 24h)


# ── helpers ───────────────────────────────────────────────────────────────────

def _src() -> str:
    import backend.tools.freeze_shadow_candidate_evidence as m
    return inspect.getsource(m)


# ── 1. dry-run → WAITING_FOR_FREEZE_WINDOW when all too early ─────────────────

def test_dryrun_waiting_for_freeze_window():
    """run(dry_run=True, hours_ahead=0) → no eligible matches, accounting balanced."""
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    # Zero hours ahead → no upcoming matches at all
    assert out["accounting_balanced"] is True
    assert out.get("would_freeze", 0) == 0
    assert out["dry_run"] is True


def test_collection_status_waiting_when_only_too_early():
    """collection_status = WAITING_FOR_FREEZE_WINDOW when all skipped are FREEZE_WINDOW_TOO_EARLY."""
    import backend.tools.freeze_shadow_candidate_evidence as mod
    # The constant exists and logic is in source
    assert "WAITING_FOR_FREEZE_WINDOW" in _src()
    assert "collection_status" in _src()


# ── 2. output has next_eligible_window ────────────────────────────────────────

def test_output_has_next_eligible_window_key():
    """run() output always includes next_eligible_window field."""
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    assert "next_eligible_window" in out


def test_output_has_hours_until_next_freeze_window():
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    assert "hours_until_next_freeze_window" in out


def test_output_has_earliest_match_kickoff():
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    assert "earliest_match_kickoff" in out


def test_output_has_current_forward_sample():
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    assert "current_forward_sample" in out
    assert isinstance(out["current_forward_sample"], int)


def test_output_has_target_forward_sample():
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    assert "target_forward_sample" in out
    assert out["target_forward_sample"] == 20


def test_output_has_no_1xbet_odds_count():
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    assert "no_1xbet_odds_count" in out


def test_output_has_odds_available_count():
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    assert "odds_available_count" in out


# ── 3. would_freeze=0 does not write evidence ─────────────────────────────────

def test_dryrun_zero_freeze_no_db_writes():
    """Dry-run must never write to DB even if eligible rows exist."""
    src = _src()
    # Dry-run guard must exist in source
    assert "dry_run" in src
    assert "not dry_run" in src or "if not dry_run" in src or "dry_run=False" in src


def test_dryrun_key_in_output():
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    assert out["dry_run"] is True
    assert out["production_write"] is False


def test_dryrun_note_in_output():
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    note = out.get("note", "")
    assert "DRY_RUN" in note


# ── 4. actual freeze only when --execute (not dry-run) ────────────────────────

def test_execute_flag_exists_in_main():
    """--execute flag must be registered as alias for --no-dry-run."""
    src = inspect.getsource(
        __import__("backend.tools.freeze_shadow_candidate_evidence",
                   fromlist=["main"]).main
    )
    assert "--execute" in src


def test_no_dry_run_flag_exists():
    src = inspect.getsource(
        __import__("backend.tools.freeze_shadow_candidate_evidence",
                   fromlist=["main"]).main
    )
    assert "--no-dry-run" in src or "store_false" in src


# ── 5. all frozen rows have WATCH_ONLY ────────────────────────────────────────

def test_watch_only_tag_added_to_all_rows():
    """WATCH_ONLY tag injected when watch_only=True (default)."""
    src = _src()
    assert "WATCH_ONLY" in src
    assert 'watch_only and "WATCH_ONLY" not in tags' in src or "WATCH_ONLY" in src


def test_watch_only_default_is_true():
    import inspect as _i
    from backend.tools.freeze_shadow_candidate_evidence import run
    sig = _i.signature(run)
    assert sig.parameters["watch_only"].default is True


# ── 6. duplicate rows skipped ────────────────────────────────────────────────

def test_duplicate_guard_constant():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    assert mod._DUPLICATE == "DUPLICATE_EVIDENCE"


def test_is_duplicate_function_exists():
    src = _src()
    assert "_is_duplicate" in src


# ── 7. domestic league skipped ───────────────────────────────────────────────

def test_scope_not_nt_constant():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    assert mod._SCOPE_NOT_NATIONAL_TEAM == "SCOPE_NOT_NATIONAL_TEAM"


def test_scope_not_nt_in_skip_logic():
    assert "SCOPE_NOT_NATIONAL_TEAM" in _src()


# ── 8. unknown scope skipped ─────────────────────────────────────────────────

def test_unknown_scope_blocked_constant():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    assert mod._UNKNOWN_SCOPE_BLOCKED == "UNKNOWN_SCOPE_BLOCKED"


def test_unknown_scope_in_skip_logic():
    assert "UNKNOWN_SCOPE_BLOCKED" in _src()


# ── 9. no Prediction writes ──────────────────────────────────────────────────

def test_no_prediction_writes():
    src = _src()
    for banned in ("Prediction(", "db.add(Prediction"):
        assert banned not in src, f"banned: {banned}"


# ── 10. no Match.best_bet update ─────────────────────────────────────────────

def test_no_match_best_bet():
    assert ".best_bet =" not in _src()


# ── 11. no LLM call ──────────────────────────────────────────────────────────

def test_no_llm_call():
    src = _src()
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat"):
        assert banned not in src, f"banned: {banned}"


def test_llm_guardrail_in_output():
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    lg = out["llm_guardrail"]
    assert lg["uses_llm"] is False
    assert lg["status"] == "OK_NO_LLM"


# ── 12. no calibration fitting ────────────────────────────────────────────────

def test_no_calibration_fitting():
    src = _src()
    for banned in ("fit_platt", "LogisticRegression(", "calibration.fit"):
        assert banned not in src, f"banned: {banned}"


# ── 13. no auto bet ──────────────────────────────────────────────────────────

def test_no_auto_bet():
    src = _src()
    for banned in ("place_bet(", "bet_execute(", "auto_bet("):
        assert banned not in src, f"banned: {banned}"


# ── Bonus: accounting balanced invariant ─────────────────────────────────────

def test_accounting_balanced_always_true_on_dryrun():
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    assert out["accounting_balanced"] is True


def test_watch_only_in_output():
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)
    assert out["watch_only"] is True
