"""Tests for calibration_diagnostic.py (Phase 25)."""
from __future__ import annotations

import json
import math
import inspect


# ── 1. Reliability bins JSON serializable ─────────────────────────────────────

def test_reliability_bins_json_serializable():
    from backend.core.prediction.calibration_diagnostic import build_reliability_bins
    preds = [0.3, 0.4, 0.5, 0.6, 0.7, 0.8]
    outs = [0, 0, 1, 1, 1, 1]
    bins = build_reliability_bins(preds, outs, n_bins=3)
    parsed = json.loads(json.dumps(bins))
    assert isinstance(parsed, list)
    assert len(parsed) > 0


# ── 2. ECE calculation correct on deterministic example ───────────────────────

def test_ece_calculation_correct():
    from backend.core.prediction.calibration_diagnostic import (
        build_reliability_bins, compute_ece_mce)
    # Perfect calibration: predicted=observed → ECE=0
    n = 50
    preds = [0.5] * n
    outs = [1] * (n // 2) + [0] * (n // 2)
    bins = build_reliability_bins(preds, outs, n_bins=5, strategy="uniform")
    result = compute_ece_mce(bins, total_n=n)
    # All preds 0.5, obs_freq 0.5 → ECE=0
    assert result["ece"] is not None
    assert abs(result["ece"]) < 0.01


# ── 3. MCE calculation correct ────────────────────────────────────────────────

def test_mce_calculation_correct():
    from backend.core.prediction.calibration_diagnostic import (
        build_reliability_bins, compute_ece_mce)
    # Overconfident: always predict 0.9, actually correct 50%
    n = 40
    preds = [0.9] * n
    outs = [1] * (n // 2) + [0] * (n // 2)
    bins = build_reliability_bins(preds, outs, n_bins=5, strategy="uniform")
    result = compute_ece_mce(bins, total_n=n)
    assert result["mce"] is not None
    # gap should be ~0.4 (0.9 - 0.5)
    assert result["mce"] > 0.3


# ── 4. Empty bins handled ────────────────────────────────────────────────────

def test_empty_bins_handled():
    from backend.core.prediction.calibration_diagnostic import (
        build_reliability_bins, compute_ece_mce)
    # Only predictions in [0.9, 1.0] → uniform bins [0.0, 0.1, ..., 0.9, 1.0]
    # most bins empty
    preds = [0.92, 0.95, 0.98]
    outs = [1, 0, 1]
    bins = build_reliability_bins(preds, outs, n_bins=10, strategy="uniform")
    # Check empty bins have count=0 and null fields
    empty = [b for b in bins if b["count"] == 0]
    for b in empty:
        assert b["observed_frequency"] is None
        assert b["gap"] is None
    # compute_ece_mce must not crash
    result = compute_ece_mce(bins, total_n=3)
    assert "ece" in result


# ── 5. Overconfident → positive calibration gap ───────────────────────────────

def test_overconfident_positive_gap():
    from backend.core.prediction.calibration_diagnostic import compute_binary_calibration_report
    # Model always says 0.9, truth only 40% correct
    n = 50
    preds = [0.9] * n
    outs = [1] * 20 + [0] * 30
    report = compute_binary_calibration_report(preds, outs, n_bins=5, label="test")
    assert report["calibration_gap"] > 0  # overconfident → avg_conf > obs_freq


# ── 6. Multiclass top-pick calibration works ─────────────────────────────────

def test_multiclass_top_pick_calibration():
    from backend.core.prediction.calibration_diagnostic import compute_multiclass_top_pick_calibration
    probs = [{"home": 0.6, "draw": 0.2, "away": 0.2}] * 30 + \
            [{"home": 0.2, "draw": 0.6, "away": 0.2}] * 30
    actuals = ["H"] * 20 + ["A"] * 10 + ["D"] * 20 + ["H"] * 10
    result = compute_multiclass_top_pick_calibration(probs, actuals)
    assert "ece" in result
    assert "top_pick_accuracy" in result
    assert result["sample_count"] == 60


# ── 7. Chronological split preserves order ────────────────────────────────────

def test_chronological_split_preserves_order():
    from backend.tools.report_candidate_calibration_diagnostic import _chronological_split
    rows = [{"match_id": i, "match_date": f"2026-0{i+1}-01"} for i in range(10)]
    splits = _chronological_split(rows)
    early = splits["early_70_percent"]
    late = splits["latest_30_percent"]
    # Early must come before late
    assert early[-1]["match_id"] < late[0]["match_id"]
    assert len(early) + len(late) == len(rows)
    assert len(late) == 3  # 30% of 10


# ── 8. Chronological split covers full sample ─────────────────────────────────

def test_chronological_split_complete():
    from backend.tools.report_candidate_calibration_diagnostic import _chronological_split
    rows = [{"match_id": i} for i in range(20)]
    splits = _chronological_split(rows)
    assert len(splits["all"]) == 20
    assert len(splits["early_70_percent"]) + len(splits["latest_30_percent"]) == 20


# ── 9. ECE thresholds correct ────────────────────────────────────────────────

def test_verdict_acceptable():
    from backend.core.prediction.calibration_diagnostic import calibration_verdict
    v = calibration_verdict(ece_1x2=0.04, ece_u25=0.03, ece_btts=0.04,
                             sample_count=150)
    assert v["status"] == "ACCEPTABLE_DIAGNOSTIC"
    assert v["production_calibration_allowed"] is False


def test_verdict_watch():
    from backend.core.prediction.calibration_diagnostic import calibration_verdict
    v = calibration_verdict(ece_1x2=0.06, ece_u25=0.04, ece_btts=0.04,
                             sample_count=150)
    assert v["status"] == "WATCH"


def test_verdict_needs_calibration():
    from backend.core.prediction.calibration_diagnostic import calibration_verdict
    v = calibration_verdict(ece_1x2=0.10, ece_u25=0.09, ece_btts=0.07,
                             sample_count=150)
    assert v["status"] == "NEEDS_CALIBRATION"


# ── 10. Sample < 100 returns INSUFFICIENT_SAMPLE ──────────────────────────────

def test_insufficient_sample_verdict():
    from backend.core.prediction.calibration_diagnostic import calibration_verdict
    v = calibration_verdict(ece_1x2=0.04, ece_u25=0.03, ece_btts=0.03,
                             sample_count=50)
    assert v["status"] == "INSUFFICIENT_SAMPLE"
    assert v["production_calibration_allowed"] is False


def test_insufficient_sample_in_report():
    from backend.core.prediction.calibration_diagnostic import compute_binary_calibration_report
    # < 20 samples → INSUFFICIENT_SAMPLE
    report = compute_binary_calibration_report([0.6] * 5, [1, 0, 1, 0, 1])
    assert report["status"] == "INSUFFICIENT_SAMPLE"
    assert report["ece"] is None


# ── 11. Production calibration never allowed ──────────────────────────────────

def test_production_calibration_never_allowed():
    from backend.core.prediction.calibration_diagnostic import calibration_verdict
    for ece in (0.01, 0.03, 0.05, 0.10):
        v = calibration_verdict(ece, ece, ece, sample_count=500)
        assert v["production_calibration_allowed"] is False


# ── 12. Brier score correct ───────────────────────────────────────────────────

def test_brier_score_correct():
    from backend.core.prediction.calibration_diagnostic import compute_binary_calibration_report
    # Perfect predictions: brier=0
    n = 30
    preds = [1.0] * n
    outs = [1] * n
    report = compute_binary_calibration_report(preds, outs, n_bins=5)
    assert report["brier"] is not None
    assert abs(report["brier"]) < 1e-9


# ── 13. No calibration artifact in module ─────────────────────────────────────

def test_no_calibration_artifact():
    import backend.core.prediction.calibration_diagnostic as mod
    src = inspect.getsource(mod)
    for banned in ("json.dump", "Path(", "open(", "write_text", "pickle.dump",
                   "LogisticRegression", "LightGBM", "XGBoost", "CatBoost"):
        assert banned not in src, f"banned in calibration_diagnostic: {banned}"


# ── 14. No production writes ─────────────────────────────────────────────────

def test_no_production_writes_diag():
    import backend.core.prediction.calibration_diagnostic as mod
    src = inspect.getsource(mod)
    for banned in ("db.add(", "db.commit(", ".best_bet ="):
        assert banned not in src, f"banned: {banned}"


# ── 15. No LLM call in core ──────────────────────────────────────────────────

def test_no_llm_call_diag():
    import backend.core.prediction.calibration_diagnostic as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "chat_stream(", "openai.chat"):
        assert banned not in src, f"banned: {banned}"


# ── 16. Mismatched lengths raise ─────────────────────────────────────────────

def test_mismatched_lengths_raise():
    from backend.core.prediction.calibration_diagnostic import build_reliability_bins
    import pytest
    with pytest.raises(ValueError, match="len"):
        build_reliability_bins([0.5, 0.6], [1, 0, 1])


# ── 17. Bins with zero count in ECE don't crash ───────────────────────────────

def test_all_empty_bins_ece():
    from backend.core.prediction.calibration_diagnostic import compute_ece_mce
    bins = [{"bin_index": i, "count": 0, "observed_frequency": None, "gap": None}
            for i in range(5)]
    result = compute_ece_mce(bins, total_n=0)
    assert result["status"] == "INSUFFICIENT_SAMPLE"
    assert result["ece"] is None


# ── 18. ECE weighted by bin count ────────────────────────────────────────────

def test_ece_weighted_by_count():
    from backend.core.prediction.calibration_diagnostic import compute_ece_mce
    # Bin A: n=90, gap=0.01; Bin B: n=10, gap=0.20 → ECE = 90/100*0.01 + 10/100*0.20
    bins = [
        {"bin_index": 0, "count": 90, "mean_predicted": 0.51, "observed_frequency": 0.50, "gap": 0.01},
        {"bin_index": 1, "count": 10, "mean_predicted": 0.70, "observed_frequency": 0.50, "gap": 0.20},
    ]
    result = compute_ece_mce(bins, total_n=100)
    expected_ece = 0.90 * 0.01 + 0.10 * 0.20
    assert abs(result["ece"] - expected_ece) < 1e-6
    assert result["mce"] == 0.20
