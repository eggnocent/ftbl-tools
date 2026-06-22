"""Tests for report_shadow_candidate_forward_evidence.py (Phase 27)."""
from __future__ import annotations

import inspect
import json
from unittest.mock import MagicMock, patch


def _mk_evidence(eid=1, clv=None, settlement_status="pending",
                  market_result=None, snapshot_mode="FORWARD",
                  excluded=False):
    ev = MagicMock()
    ev.id = eid
    ev.candidate_id = "shadow_v2_pit_candidate_v1"
    ev.snapshot_mode = snapshot_mode
    ev.clv = clv
    ev.settlement_status = settlement_status
    ev.market_result = market_result
    ev.excluded_from_metrics = excluded
    return ev


def _patched_run(rows, **kwargs):
    from backend.tools import report_shadow_candidate_forward_evidence as mod
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = rows
    with patch("backend.models.database.SessionLocal", return_value=db):
        return mod.run(**kwargs)


# ── Test 16: Evidence report present ──────────────────────────────────────────

def test_forward_evidence_report_fields():
    out = _patched_run([])
    assert "forward_sample" in out
    assert "clv" in out
    assert "settlement" in out
    assert "blockers" in out


# ── Test 17: CLV stats computed correctly ─────────────────────────────────────

def test_clv_stats_correct():
    rows = [
        _mk_evidence(eid=1, clv=0.05),   # positive
        _mk_evidence(eid=2, clv=-0.02),  # negative
        _mk_evidence(eid=3, clv=None),   # no closing odds yet
    ]
    out = _patched_run(rows)
    clv = out["clv"]
    assert clv["with_closing_odds"] == 2
    assert clv["positive_clv_count"] == 1
    assert clv["negative_clv_count"] == 1
    assert abs(clv["avg_clv"] - 0.015) < 0.0001


# ── Test 18: Settlement counts correct ────────────────────────────────────────

def test_settlement_counts_correct():
    rows = [
        _mk_evidence(eid=10, settlement_status="settled", market_result="WIN"),
        _mk_evidence(eid=11, settlement_status="settled", market_result="WIN"),
        _mk_evidence(eid=12, settlement_status="settled", market_result="LOSS"),
        _mk_evidence(eid=13, settlement_status="pending"),
    ]
    out = _patched_run(rows)
    s = out["settlement"]
    assert s["settled"] == 3
    assert s["win"] == 2
    assert s["loss"] == 1
    assert s["push"] == 0
    # roi_shadow = (1+1-1)/3 = 0.3333
    assert abs(s["roi_shadow"] - round(1/3, 4)) < 0.001


# ── Test: JSON serializable ────────────────────────────────────────────────────

def test_report_json_serializable():
    out = _patched_run([])
    parsed = json.loads(json.dumps(out, default=str))
    assert "forward_sample" in parsed


# ── Test: no Prediction writes ─────────────────────────────────────────────────

def test_report_no_prediction_writes():
    import backend.tools.report_shadow_candidate_forward_evidence as mod
    src = inspect.getsource(mod)
    for banned in ("Prediction(", ".best_bet =", "chat_completion(", "fit_platt("):
        assert banned not in src, f"banned: {banned}"


# ── Test: llm_guardrail present ───────────────────────────────────────────────

def test_report_llm_guardrail():
    out = _patched_run([])
    assert out["llm_guardrail"]["uses_llm"] is False
    assert out["production_write"] is False
    assert out["used_for_final_prediction"] is False


# ── Test: blocker tier naming (Phase 33 fix) ─────────────────────────────────

def test_report_blockers_empty_sample():
    """n=0 → NO_FORWARD_SAMPLE"""
    out = _patched_run([])
    assert "NO_FORWARD_SAMPLE" in out["blockers"]
    assert "CALIBRATION_NOT_VALIDATED" in out["blockers"]


def test_report_blocker_forward_sample_min_20():
    """0 < n < 20 → FORWARD_SAMPLE_MIN_20_NOT_MET (not NO_FORWARD_SAMPLE)"""
    rows = [_mk_evidence(eid=i) for i in range(4)]  # n=4, below 20
    out = _patched_run(rows)
    assert "FORWARD_SAMPLE_MIN_20_NOT_MET" in out["blockers"]
    assert "NO_FORWARD_SAMPLE" not in out["blockers"]
    assert "FORWARD_SAMPLE_MIN_100_NOT_MET" not in out["blockers"]
    assert "CALIBRATION_NOT_VALIDATED" in out["blockers"]


def test_report_blocker_forward_sample_min_100():
    """20 ≤ n < 100 → FORWARD_SAMPLE_MIN_100_NOT_MET"""
    rows = [_mk_evidence(eid=i) for i in range(25)]  # n=25, ≥20 but <100
    out = _patched_run(rows)
    assert "FORWARD_SAMPLE_MIN_100_NOT_MET" in out["blockers"]
    assert "NO_FORWARD_SAMPLE" not in out["blockers"]
    assert "FORWARD_SAMPLE_MIN_20_NOT_MET" not in out["blockers"]


def test_report_blocker_no_forward_sample_blocker_when_sufficient():
    """n ≥ 100 → no forward-sample blocker (calibration blocker remains)"""
    rows = [_mk_evidence(eid=i) for i in range(100)]
    out = _patched_run(rows)
    assert "NO_FORWARD_SAMPLE" not in out["blockers"]
    assert "FORWARD_SAMPLE_MIN_20_NOT_MET" not in out["blockers"]
    assert "FORWARD_SAMPLE_MIN_100_NOT_MET" not in out["blockers"]
    assert "CALIBRATION_NOT_VALIDATED" in out["blockers"]


# ── Test: eligible_for_monitoring True when ≥20 rows ──────────────────────────

def test_eligible_for_monitoring():
    rows = [_mk_evidence(eid=i) for i in range(25)]
    out = _patched_run(rows)
    assert out["forward_sample"]["eligible_for_monitoring"] is True


# ── Test: readiness report has forward_evidence block ─────────────────────────

def test_readiness_has_forward_evidence():
    from backend.tools import report_model_production_readiness as rr
    out = rr.run()
    assert "forward_evidence" in out
    fe = out["forward_evidence"]
    assert "sample_count" in fe
    assert "clv_sample_count" in fe
    assert fe["production_forward_evidence_allowed"] is False


# ── Test: candidate report has forward_evidence block ─────────────────────────

def test_candidate_report_has_forward_evidence():
    from backend.tools import report_shadow_candidate_v1 as cv1
    from backend.tools.replay_pit_safe_model_core import _ended_matches, _production_pit_lambda, _aware
    from unittest.mock import MagicMock, patch

    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = []
    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.replay_pit_safe_model_core._ended_matches", return_value=[]), \
         patch("backend.models.database.SessionLocal", return_value=db):
        out = cv1.run(min_ended_matches=1)
    assert "forward_evidence" in out
    fe = out["forward_evidence"]
    assert fe["production_forward_evidence_allowed"] is False


# ── Test: excluded rows not counted ───────────────────────────────────────────

def test_excluded_not_counted():
    rows = [
        _mk_evidence(eid=1),
        _mk_evidence(eid=2, excluded=True),
    ]
    out = _patched_run(rows)
    assert out["forward_sample"]["total"] == 1  # excluded row not in forward_only
