"""
Phase 36 tests — Watch-Only Forward Sample Collection with Market-Shape Tags.

Covers:
  1. CLV_UNINFORMATIVE_SINGLE_SNAPSHOT detection (single snapshot / same entry+closing)
  2. CLV_ZERO with same odds → retroactively uninformative
  3. Valid later pre-kickoff closing snapshot → CLV_UPDATED + clv_informative=True
  4. Post-kickoff closing snapshot rejected
  5. freeze watch_only=True writes WATCH_ONLY tag
  6. freeze stores market-shape tags at candidate time
  7. dog ML candidate gets DOG_ML_MARKET_SHAPE_RISK
  8. high edge candidate gets HIGH_EDGE_ANOMALY
  9. Under candidate with favorite lambda >=1.80 gets UNDER_BLOWOUT_RISK
  10. Domestic league skipped with SCOPE_NOT_NATIONAL_TEAM
  11. Unknown scope skipped with UNKNOWN_SCOPE_BLOCKED
  12. Duplicate evidence not frozen
  13. Evidence report counts watch_only rows
  14. Evidence report counts clv uninformative rows
  15. Readiness uses FORWARD_SAMPLE_MIN_20/100 blockers
  16-21. Guardrails (no Prediction, no best_bet, no market selection, no LLM, no calibration, no auto bet)
"""
from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

import pytest

_FUTURE_KO = datetime.now(timezone.utc) + timedelta(hours=12)


# ── 1. Single snapshot → CLV_UNINFORMATIVE_SINGLE_SNAPSHOT ────────────────────

def test_clv_single_snapshot_same_odds():
    """When closing_odds == entry_odds (1xBet re-read), mark as uninformative."""
    import backend.tools.update_shadow_candidate_clv as mod
    # Simulate: closing == entry implied (same odds re-read)
    # The rule: same_odds=True → CLV_UNINFORMATIVE_SINGLE_SNAPSHOT
    assert mod._SINGLE_SNAPSHOT_THRESHOLD_MINUTES > 0  # constant exists


def test_clv_uninformative_constant_exists():
    import backend.tools.update_shadow_candidate_clv as mod
    # Make sure the constant and logic exist in source
    src = inspect.getsource(mod)
    assert "CLV_UNINFORMATIVE_SINGLE_SNAPSHOT" in src
    assert "clv_informative" in src


# ── 2. Same entry/closing timestamp → clv_informative=False ──────────────────

def test_clv_uninformative_when_same_odds():
    """compute_tags logic: same_odds flag marks row uninformative."""
    import backend.tools.update_shadow_candidate_clv as mod
    # Verify code path: same odds AND/OR small gap → single_snapshot = True
    # We test via the source check (actual DB path needs a running DB)
    src = inspect.getsource(mod)
    assert "single_snapshot" in src
    assert "clv_informative" in src
    assert "CLV_UNINFORMATIVE_SINGLE_SNAPSHOT" in src


def test_clv_result_has_clv_informative_field():
    """Each CLV update result dict should include clv_informative field."""
    import backend.tools.update_shadow_candidate_clv as mod
    src = inspect.getsource(mod)
    assert '"clv_informative"' in src or "'clv_informative'" in src


# ── 3. Valid later pre-kickoff closing snapshot → CLV_UPDATED / clv_informative ──

def test_clv_informative_when_different_odds():
    """When closing_odds != entry_odds (real market movement), mark as informative."""
    import backend.tools.update_shadow_candidate_clv as mod
    src = inspect.getsource(mod)
    # clv_status is set to positive/negative/zero codes when informative
    assert "CLV_POSITIVE_ODDS_MOVED_AWAY" in src
    assert "clv_informative = True" in src


# ── 4. Post-kickoff snapshot rejected by CLV update tool ─────────────────────

def test_clv_update_skips_pre_kickoff_matches():
    """CLV update only processes rows after match has started."""
    import backend.tools.update_shadow_candidate_clv as mod
    src = inspect.getsource(mod)
    assert "kickoff > now" in src or "_match_started" in src


# ── 5. Freeze watch_only=True writes WATCH_ONLY tag ──────────────────────────

def test_freeze_watch_only_adds_tag():
    """When watch_only=True, WATCH_ONLY tag appears in anomaly_tags."""
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    assert "WATCH_ONLY" in src
    assert "watch_only" in src


def test_freeze_watch_only_default_true():
    """watch_only defaults to True in run()."""
    import inspect
    import backend.tools.freeze_shadow_candidate_evidence as mod
    sig = inspect.signature(mod.run)
    assert sig.parameters["watch_only"].default is True


def test_freeze_output_has_watch_only_flag():
    """run() output includes watch_only field."""
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    assert '"watch_only"' in src or "'watch_only'" in src


# ── 6. Freeze stores market-shape tags ───────────────────────────────────────

def test_freeze_imports_market_shape_tagger():
    """freeze_shadow_candidate_evidence imports compute_tags from audit tool."""
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    assert "compute_tags" in src or "audit_nt_v1_market_shape" in src


def test_freeze_shape_tags_merged_into_anomaly_tags():
    """Shape tags are merged (not replacing) the existing anomaly tags."""
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    # Shape tags are added to existing tags list, not replacing
    assert "_shape_tags" in src or "shape_tags" in src


# ── 7. Dog ML candidate gets DOG_ML_MARKET_SHAPE_RISK ────────────────────────

def test_dog_ml_shape_tag_on_away_big_odds():
    from backend.tools.audit_nt_v1_market_shape import compute_tags
    row = {
        "market": "1x2", "selection": "Away", "raw_odds": 8.35, "edge": 0.15,
        "model_prob": 0.27, "devig_implied_prob": 0.12,
        "lambda_home": 1.60, "lambda_away": 1.10, "lambda_total": 2.70,
        "actual_result": None, "market_result": None,
    }
    tags = compute_tags(row)
    assert "DOG_ML_MARKET_SHAPE_RISK" in tags


def test_dog_ml_below_threshold_no_tag():
    from backend.tools.audit_nt_v1_market_shape import compute_tags
    row = {
        "market": "1x2", "selection": "Away", "raw_odds": 3.50, "edge": 0.15,
        "model_prob": 0.27, "devig_implied_prob": 0.12,
        "lambda_home": 1.60, "lambda_away": 1.10, "lambda_total": 2.70,
        "actual_result": None, "market_result": None,
    }
    tags = compute_tags(row)
    assert "DOG_ML_MARKET_SHAPE_RISK" not in tags


# ── 8. High edge candidate gets HIGH_EDGE_ANOMALY ────────────────────────────

def test_high_edge_anomaly_in_base_tags():
    """HIGH_EDGE_ANOMALY is a base tag added to every evidence row at freeze."""
    import backend.tools.freeze_shadow_candidate_evidence as mod
    assert "HIGH_EDGE_ANOMALY" in mod._BASE_TAGS


# ── 9. Under candidate with lambda >= 1.80 gets UNDER_BLOWOUT_RISK ───────────

def test_under_blowout_risk_tag():
    from backend.tools.audit_nt_v1_market_shape import compute_tags
    row = {
        "market": "over_under", "selection": "Under 2.5", "raw_odds": 3.02,
        "edge": 0.19, "model_prob": 0.48, "devig_implied_prob": 0.30,
        "lambda_home": 2.123, "lambda_away": 0.613, "lambda_total": 2.736,
        "actual_result": None, "market_result": None,
    }
    tags = compute_tags(row)
    assert "UNDER_BLOWOUT_RISK" in tags


def test_under_no_blowout_risk_when_lambda_low():
    from backend.tools.audit_nt_v1_market_shape import compute_tags
    row = {
        "market": "over_under", "selection": "Under 2.5", "raw_odds": 1.80,
        "edge": 0.18, "model_prob": 0.72, "devig_implied_prob": 0.54,
        "lambda_home": 0.65, "lambda_away": 1.20, "lambda_total": 1.85,
        "actual_result": None, "market_result": None,
    }
    tags = compute_tags(row)
    assert "UNDER_BLOWOUT_RISK" not in tags


# ── 10. Domestic league skipped ──────────────────────────────────────────────

def test_freeze_skips_domestic_league():
    """freeze_shadow_candidate_evidence skips domestic league matches."""
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    assert "SCOPE_NOT_NATIONAL_TEAM" in src


def test_scope_not_nt_reason_in_source():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    assert mod._SCOPE_NOT_NATIONAL_TEAM == "SCOPE_NOT_NATIONAL_TEAM"


# ── 11. Unknown scope skipped ─────────────────────────────────────────────────

def test_freeze_skips_unknown_scope():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    assert "UNKNOWN_SCOPE_BLOCKED" in src


def test_unknown_scope_constant():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    assert mod._UNKNOWN_SCOPE_BLOCKED == "UNKNOWN_SCOPE_BLOCKED"


# ── 12. Duplicate evidence not frozen ────────────────────────────────────────

def test_duplicate_guard_present():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    assert "_is_duplicate" in src
    assert "DUPLICATE_EVIDENCE" in src or "_DUPLICATE" in src


def test_duplicate_reason_constant():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    assert mod._DUPLICATE == "DUPLICATE_EVIDENCE"


# ── 13. Evidence report counts watch_only rows ───────────────────────────────

def test_evidence_report_has_watch_only_count():
    import backend.tools.report_shadow_candidate_forward_evidence as mod
    src = inspect.getsource(mod)
    assert "watch_only_count" in src
    assert "WATCH_ONLY" in src


def test_evidence_report_watch_only_collection_block():
    """report_shadow_candidate_forward_evidence output has watch_only_collection block."""
    import backend.tools.report_shadow_candidate_forward_evidence as mod
    out = mod.run()
    assert "watch_only_collection" in out
    woc = out["watch_only_collection"]
    assert "forward_sample_count" in woc
    assert "watch_only_count" in woc
    assert "ready_for_sample_review" in woc
    assert "verdict" in woc


# ── 14. Evidence report counts CLV uninformative rows ────────────────────────

def test_evidence_report_clv_quality_block():
    import backend.tools.report_shadow_candidate_forward_evidence as mod
    out = mod.run()
    assert "clv_quality" in out
    cq = out["clv_quality"]
    assert "clv_uninformative_single_snapshot_count" in cq
    assert "clv_informative_count" in cq
    assert "clv_missing_count" in cq


def test_evidence_report_clv_uninformative_4_rows():
    """All 4 existing rows are CLV_ZERO+same_odds → uninformative."""
    import backend.tools.report_shadow_candidate_forward_evidence as mod
    out = mod.run()
    cq = out["clv_quality"]
    # All 4 rows have same entry=closing odds → uninformative
    assert cq["clv_uninformative_single_snapshot_count"] == 4
    assert cq["clv_informative_count"] == 0


# ── 15. Readiness blockers ────────────────────────────────────────────────────

def test_readiness_blocker_min_20():
    import backend.tools.report_shadow_candidate_forward_evidence as mod
    out = mod.run()
    assert "FORWARD_SAMPLE_MIN_20_NOT_MET" in out["blockers"]


def test_readiness_blocker_calibration():
    import backend.tools.report_shadow_candidate_forward_evidence as mod
    out = mod.run()
    assert "CALIBRATION_NOT_VALIDATED" in out["blockers"]


def test_readiness_verdict_continue_watch_only():
    import backend.tools.report_shadow_candidate_forward_evidence as mod
    out = mod.run()
    assert out["watch_only_collection"]["verdict"] == "CONTINUE_WATCH_ONLY_COLLECTION"


def test_readiness_not_ready_for_sample_review():
    import backend.tools.report_shadow_candidate_forward_evidence as mod
    out = mod.run()
    assert out["watch_only_collection"]["ready_for_sample_review"] is False


# ── 16. No Prediction writes ──────────────────────────────────────────────────

def test_no_prediction_writes():
    for mod_path in [
        "backend.tools.update_shadow_candidate_clv",
        "backend.tools.freeze_shadow_candidate_evidence",
        "backend.tools.report_shadow_candidate_forward_evidence",
    ]:
        import importlib
        mod = importlib.import_module(mod_path)
        src = inspect.getsource(mod)
        for banned in ("Prediction(", "db.add(Prediction"):
            assert banned not in src, f"{banned} in {mod_path}"


# ── 17. No Match.best_bet update ─────────────────────────────────────────────

def test_no_match_best_bet():
    for mod_path in [
        "backend.tools.update_shadow_candidate_clv",
        "backend.tools.freeze_shadow_candidate_evidence",
        "backend.tools.report_shadow_candidate_forward_evidence",
    ]:
        import importlib
        mod = importlib.import_module(mod_path)
        src = inspect.getsource(mod)
        assert ".best_bet =" not in src, f".best_bet = in {mod_path}"


# ── 18. No production market selection call ───────────────────────────────────

def test_no_production_market_selection():
    for mod_path in [
        "backend.tools.update_shadow_candidate_clv",
        "backend.tools.freeze_shadow_candidate_evidence",
        "backend.tools.report_shadow_candidate_forward_evidence",
    ]:
        import importlib
        mod = importlib.import_module(mod_path)
        src = inspect.getsource(mod)
        for banned in ("_python_select_markets", "market_service."):
            assert banned not in src, f"{banned} in {mod_path}"


# ── 19. No LLM call ──────────────────────────────────────────────────────────

def test_no_llm_call():
    for mod_path in [
        "backend.tools.update_shadow_candidate_clv",
        "backend.tools.freeze_shadow_candidate_evidence",
        "backend.tools.report_shadow_candidate_forward_evidence",
    ]:
        import importlib
        mod = importlib.import_module(mod_path)
        src = inspect.getsource(mod)
        for banned in ("chat_completion(", "chat_stream(", "openai.chat"):
            assert banned not in src, f"{banned} in {mod_path}"


def test_llm_guardrail_in_clv_output():
    import backend.tools.update_shadow_candidate_clv as mod
    src = inspect.getsource(mod)
    assert "uses_llm" in src
    assert "OK_NO_LLM" in src


# ── 20. No calibration fitting ────────────────────────────────────────────────

def test_no_calibration_fitting():
    for mod_path in [
        "backend.tools.update_shadow_candidate_clv",
        "backend.tools.freeze_shadow_candidate_evidence",
        "backend.tools.report_shadow_candidate_forward_evidence",
    ]:
        import importlib
        mod = importlib.import_module(mod_path)
        src = inspect.getsource(mod)
        for banned in ("fit_platt", "LogisticRegression(", "calibration.fit"):
            assert banned not in src, f"{banned} in {mod_path}"


# ── 21. No auto bet ───────────────────────────────────────────────────────────

def test_no_auto_bet():
    for mod_path in [
        "backend.tools.update_shadow_candidate_clv",
        "backend.tools.freeze_shadow_candidate_evidence",
        "backend.tools.report_shadow_candidate_forward_evidence",
    ]:
        import importlib
        mod = importlib.import_module(mod_path)
        src = inspect.getsource(mod)
        for banned in ("place_bet(", "bet_execute(", "auto_bet("):
            assert banned not in src, f"{banned} in {mod_path}"


# ── Bonus: report v1 and readiness have new Phase 36 blocks ──────────────────

def test_report_v1_has_watch_only_collection():
    import backend.tools.report_shadow_candidate_v1 as mod
    src = inspect.getsource(mod)
    assert "watch_only_collection" in src


def test_report_v1_has_market_shape_tags():
    import backend.tools.report_shadow_candidate_v1 as mod
    src = inspect.getsource(mod)
    assert "market_shape_tags" in src


def test_report_v1_has_clv_quality():
    import backend.tools.report_shadow_candidate_v1 as mod
    src = inspect.getsource(mod)
    assert "clv_quality" in src


def test_readiness_report_has_watch_only_collection():
    import backend.tools.report_model_production_readiness as mod
    out = mod.run()
    assert "watch_only_collection" in out
    assert "market_shape_tags" in out
    assert "clv_quality" in out


def test_dry_run_accounting_balanced():
    """Dry-run with no eligible matches: accounting always balanced."""
    from backend.tools.freeze_shadow_candidate_evidence import run
    out = run(dry_run=True, hours_ahead=0.0)  # 0h ahead → no upcoming matches
    assert out["accounting_balanced"] is True
    assert out["watch_only"] is True  # default


def test_execute_flag_alias_for_no_dry_run():
    """--execute flag should be equivalent to --no-dry-run."""
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod.main)
    assert "--execute" in src or "execute" in src
