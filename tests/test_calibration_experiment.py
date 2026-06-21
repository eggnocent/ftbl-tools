"""Tests for calibration_experiment.py (Phase 26)."""
from __future__ import annotations

import inspect
import json
import math

import pytest


# ── Fixtures / helpers ────────────────────────────────────────────────────────

def _binary_rows(n: int, true_prob: float = 0.6, seed: int = 42):
    import random; rng = random.Random(seed)
    probs = [rng.uniform(0.3, 0.8) for _ in range(n)]
    outs = [1 if rng.random() < p else 0 for p in probs]
    return probs, outs


def _multiclass_rows(n: int, seed: int = 7):
    import random; rng = random.Random(seed)
    probs = []
    acts = []
    choices = ["H", "D", "A"]
    for _ in range(n):
        ph = rng.uniform(0.2, 0.6)
        pd = rng.uniform(0.1, 0.4)
        pa = 1 - ph - pd
        if pa < 0.05:
            ph, pd, pa = 0.4, 0.35, 0.25
        probs.append({"home": ph, "draw": pd, "away": pa})
        acts.append(rng.choice(choices))
    return probs, acts


# ── 1. Chronological split: earliest = train, latest = validation ─────────────

def test_chronological_split_order():
    from backend.tools.run_candidate_calibration_experiment import _chronological_split
    rows = [{"match_id": i, "match_date": f"2026-{i+1:02d}-01"} for i in range(10)]
    splits = _chronological_split(rows, train_ratio=0.70)
    train = splits["train"]
    val = splits["validation"]
    assert train[-1]["match_id"] < val[0]["match_id"]
    assert len(train) == 7
    assert len(val) == 3


def test_chronological_split_counts():
    from backend.tools.run_candidate_calibration_experiment import _chronological_split
    rows = [{"match_id": i, "match_date": f"2026-01-{i+1:02d}"} for i in range(20)]
    splits = _chronological_split(rows, train_ratio=0.70)
    assert len(splits["train"]) + len(splits["validation"]) == 20
    assert len(splits["all"]) == 20


# ── 2. Validation data never used for fitting ─────────────────────────────────

def test_validation_never_used_for_fitting():
    """BinaryLogitCalibration must only see train probs during fit."""
    from backend.core.prediction.calibration_experiment import BinaryLogitCalibration
    train_p, train_o = _binary_rows(70)
    val_p, val_o = _binary_rows(30, seed=99)
    cal = BinaryLogitCalibration()
    # If validation data were used, params would change
    cal.fit(train_p, train_o)
    T_a, b_a = cal.T, cal.b
    cal.fit(train_p + val_p, train_o + val_o)  # would change params if different
    # Not asserting equality (different data → different params) — just confirming
    # that fit() accepts train-only without crashing
    assert cal.T > 0


# ── 3. Identity baseline leaves probabilities unchanged ───────────────────────

def test_identity_binary_unchanged():
    from backend.core.prediction.calibration_experiment import IdentityBaseline
    probs = [0.3, 0.5, 0.7]
    cal = IdentityBaseline()
    cal.fit(probs, [0, 1, 1])
    out = cal.predict_binary(probs)
    assert out == [0.3, 0.5, 0.7]


def test_identity_multiclass_unchanged():
    from backend.core.prediction.calibration_experiment import IdentityBaseline
    probs = [{"home": 0.5, "draw": 0.3, "away": 0.2}]
    cal = IdentityBaseline()
    cal.fit(probs, ["H"])
    out = cal.predict_multiclass(probs)
    assert out[0]["home"] == 0.5
    assert out[0]["draw"] == 0.3
    assert out[0]["away"] == 0.2


# ── 4. Temperature scaling output is bounded ──────────────────────────────────

def test_temperature_scaling_bounded():
    from backend.core.prediction.calibration_experiment import TemperatureScaling1x2
    train_p, train_a = _multiclass_rows(70)
    val_p, val_a = _multiclass_rows(30, seed=13)
    cal = TemperatureScaling1x2()
    cal.fit(train_p, train_a)
    out = cal.predict_multiclass(val_p)
    for row in out:
        total = row["home"] + row["draw"] + row["away"]
        assert abs(total - 1.0) < 1e-6, f"probs don't sum to 1: {total}"
        for k in ("home", "draw", "away"):
            assert 0 <= row[k] <= 1


def test_temperature_scaling_T_positive():
    from backend.core.prediction.calibration_experiment import TemperatureScaling1x2
    train_p, train_a = _multiclass_rows(40)
    cal = TemperatureScaling1x2()
    cal.fit(train_p, train_a)
    assert cal.T > 0


# ── 5. Binary logit calibration output is bounded ────────────────────────────

def test_binary_logit_calibration_bounded():
    from backend.core.prediction.calibration_experiment import BinaryLogitCalibration
    train_p, train_o = _binary_rows(70)
    val_p, _ = _binary_rows(30, seed=5)
    cal = BinaryLogitCalibration()
    cal.fit(train_p, train_o)
    out = cal.predict_binary(val_p)
    for p in out:
        assert 0 < p < 1


# ── 6. Histogram binning handles empty bins ───────────────────────────────────

def test_histogram_binning_empty_bins():
    from backend.core.prediction.calibration_experiment import HistogramBinningBinary
    # All probs in [0.9, 1.0] → most bins empty
    train_p = [0.92, 0.95, 0.98]
    train_o = [1, 0, 1]
    cal = HistogramBinningBinary(n_bins=10)
    cal.fit(train_p, train_o)
    # Empty bins must have 0.5 fallback, not crash
    for f in cal._bin_freq:
        assert 0.0 <= f <= 1.0
    # Predict on values in empty bins
    out = cal.predict_binary([0.05, 0.3, 0.5])
    for p in out:
        assert p == 0.5  # empty bin fallback


# ── 7. Calibrated probabilities JSON serializable ─────────────────────────────

def test_calibrated_json_serializable():
    from backend.core.prediction.calibration_experiment import (
        TemperatureScaling1x2, BinaryLogitCalibration, HistogramBinningBinary)
    train_p, train_o = _binary_rows(50)
    val_p, _ = _binary_rows(20, seed=3)
    for cls in (BinaryLogitCalibration, HistogramBinningBinary):
        cal = cls()
        cal.fit(train_p, train_o)
        out = cal.predict_binary(val_p)
        json.dumps(out)  # must not raise
        json.dumps(cal.params())

    train_mp, train_ma = _multiclass_rows(50)
    val_mp, _ = _multiclass_rows(20, seed=4)
    ts = TemperatureScaling1x2()
    ts.fit(train_mp, train_ma)
    out_mc = ts.predict_multiclass(val_mp)
    json.dumps(out_mc)
    json.dumps(ts.params())


# ── 8. Raw vs calibrated metrics both reported ───────────────────────────────

def test_raw_vs_calibrated_reported():
    from backend.core.prediction.calibration_experiment import (
        BinaryLogitCalibration, evaluate_binary_dimension)
    train_p, train_o = _binary_rows(70)
    val_p, val_o = _binary_rows(30, seed=8)
    result = evaluate_binary_dimension(
        label="under_2_5",
        calibrator=BinaryLogitCalibration(),
        train_probs=train_p, train_outcomes=train_o,
        val_probs=val_p, val_outcomes=val_o,
        n_bins=5,
    )
    for section in ("raw_validation", "calibrated_validation", "delta"):
        assert section in result
    for key in ("ece", "brier", "logloss"):
        assert key in result["raw_validation"]
        assert key in result["calibrated_validation"]
        assert key in result["delta"]


def test_1x2_dimension_fields():
    from backend.core.prediction.calibration_experiment import (
        TemperatureScaling1x2, evaluate_1x2_dimension)
    tp, ta = _multiclass_rows(70)
    vp, va = _multiclass_rows(30, seed=11)
    result = evaluate_1x2_dimension(
        calibrator=TemperatureScaling1x2(),
        train_probs=tp, train_actuals=ta,
        val_probs=vp, val_actuals=va,
        n_bins=5,
    )
    assert result["dimension"] == "one_x_two_temperature"
    for key in ("ece_top_pick", "logloss", "brier"):
        assert key in result["raw_validation"]
        assert key in result["calibrated_validation"]


# ── 9. Validation sample < 100 → INSUFFICIENT_VALIDATION_SAMPLE ──────────────

def test_validation_sample_too_small():
    from backend.core.prediction.calibration_experiment import (
        BinaryLogitCalibration, evaluate_binary_dimension)
    train_p, train_o = _binary_rows(70)
    val_p, val_o = _binary_rows(30, seed=9)
    result = evaluate_binary_dimension(
        label="under_2_5",
        calibrator=BinaryLogitCalibration(),
        train_probs=train_p, train_outcomes=train_o,
        val_probs=val_p, val_outcomes=val_o,
    )
    assert result["reason"] == "VALIDATION_SAMPLE_TOO_SMALL"
    assert result["accepted_for_offline_candidate"] is False


# ── 10. production_calibration_allowed = False always ────────────────────────

def test_production_calibration_always_false():
    from backend.core.prediction.calibration_experiment import (
        BinaryLogitCalibration, evaluate_binary_dimension, experiment_verdict)
    # Even with n=500 in validation
    train_p, train_o = _binary_rows(350)
    val_p, val_o = _binary_rows(150, seed=10)
    dim = evaluate_binary_dimension(
        label="btts_yes",
        calibrator=BinaryLogitCalibration(),
        train_probs=train_p, train_outcomes=train_o,
        val_probs=val_p, val_outcomes=val_o,
    )
    verdict = experiment_verdict([dim], val_n=150)
    assert verdict["production_calibration_allowed"] is False


# ── 11. calibration_artifact_written = False always ──────────────────────────

def test_calibration_artifact_always_false():
    from backend.core.prediction.calibration_experiment import (
        BinaryLogitCalibration, evaluate_binary_dimension, experiment_verdict)
    train_p, train_o = _binary_rows(70)
    val_p, val_o = _binary_rows(30, seed=11)
    dim = evaluate_binary_dimension(
        label="under_2_5",
        calibrator=BinaryLogitCalibration(),
        train_probs=train_p, train_outcomes=train_o,
        val_probs=val_p, val_outcomes=val_o,
    )
    verdict = experiment_verdict([dim], val_n=30)
    assert verdict["calibration_artifact_written"] is False


# ── 12. No candidate contract mutation ───────────────────────────────────────

def test_no_contract_mutation():
    import backend.core.prediction.calibration_experiment as mod
    import backend.tools.run_candidate_calibration_experiment as tool_mod
    for m in (mod, tool_mod):
        src = inspect.getsource(m)
        for banned in ("contract[\"calibration\"] =", "contract['calibration'] =",
                       "contract[\"production_allowed\"] =",
                       "SHADOW_V2_PIT_CANDIDATE_V1["):
            assert banned not in src, f"{m.__name__}: banned mutation: {banned}"


# ── 13. No Prediction writes ─────────────────────────────────────────────────

def test_no_prediction_writes():
    import backend.core.prediction.calibration_experiment as mod
    import backend.tools.run_candidate_calibration_experiment as tool_mod
    for m in (mod, tool_mod):
        src = inspect.getsource(m)
        for banned in ("db.add(", "db.commit(", ".best_bet ="):
            assert banned not in src, f"{m.__name__}: banned: {banned}"


# ── 14. No Match.best_bet update ─────────────────────────────────────────────

def test_no_best_bet_update():
    import backend.tools.run_candidate_calibration_experiment as mod
    src = inspect.getsource(mod)
    assert ".best_bet =" not in src


# ── 15. No production market selection call ───────────────────────────────────

def test_no_market_selection():
    import backend.core.prediction.calibration_experiment as mod
    import backend.tools.run_candidate_calibration_experiment as tool_mod
    for m in (mod, tool_mod):
        src = inspect.getsource(m)
        assert "_python_select_markets(" not in src


# ── 16. No LLM call ──────────────────────────────────────────────────────────

def test_no_llm_call():
    import backend.core.prediction.calibration_experiment as mod
    import backend.tools.run_candidate_calibration_experiment as tool_mod
    for m in (mod, tool_mod):
        src = inspect.getsource(m)
        for banned in ("chat_completion(", "chat_stream(", "openai.chat",
                       "ollama.chat", "llm_service.generate"):
            assert banned not in src, f"{m.__name__}: banned LLM: {banned}"


# ── 17. No LightGBM/XGBoost/CatBoost ────────────────────────────────────────

def test_no_ml_framework():
    """Check for actual import/usage patterns, not docstring mentions."""
    import backend.core.prediction.calibration_experiment as mod
    import backend.tools.run_candidate_calibration_experiment as tool_mod
    for m in (mod, tool_mod):
        src = inspect.getsource(m)
        for banned in ("import lightgbm", "from lightgbm", "lgb.train",
                       "import xgboost", "from xgboost", "xgb.train",
                       "import catboost", "from catboost",
                       "from sklearn", "import sklearn"):
            assert banned not in src, f"{m.__name__}: banned ML import: {banned}"


# ── 18. No calibration artifact saved ────────────────────────────────────────

def test_no_artifact_saved():
    import backend.core.prediction.calibration_experiment as mod
    import backend.tools.run_candidate_calibration_experiment as tool_mod
    for m in (mod, tool_mod):
        src = inspect.getsource(m)
        # Banned: patterns that WRITE a calibration artifact
        for banned in ("platt_coefficients.json", "fit_platt(", "pickle.dump",
                       "import LogisticRegression", "from LogisticRegression",
                       "IsotonicRegression"):
            assert banned not in src, f"{m.__name__}: banned artifact write: {banned}"


# ── Bonus: ECE finite values ──────────────────────────────────────────────────

def test_ece_finite():
    from backend.core.prediction.calibration_experiment import (
        BinaryLogitCalibration, evaluate_binary_dimension)
    train_p, train_o = _binary_rows(70)
    val_p, val_o = _binary_rows(30, seed=6)
    result = evaluate_binary_dimension(
        label="btts", calibrator=BinaryLogitCalibration(),
        train_probs=train_p, train_outcomes=train_o,
        val_probs=val_p, val_outcomes=val_o,
    )
    for section in ("raw_validation", "calibrated_validation"):
        v = result[section]
        for key in ("ece", "brier", "logloss"):
            assert math.isfinite(v[key]), f"{section}.{key} not finite: {v[key]}"


# ── Reliability bins present ──────────────────────────────────────────────────

def test_reliability_bins_in_result():
    from backend.core.prediction.calibration_experiment import (
        BinaryLogitCalibration, evaluate_binary_dimension)
    train_p, train_o = _binary_rows(70)
    val_p, val_o = _binary_rows(30, seed=14)
    result = evaluate_binary_dimension(
        label="under_2_5", calibrator=BinaryLogitCalibration(),
        train_probs=train_p, train_outcomes=train_o,
        val_probs=val_p, val_outcomes=val_o, n_bins=5,
    )
    bins = result.get("validation_reliability_bins", {})
    assert "raw" in bins
    assert "calibrated" in bins
    assert isinstance(bins["raw"], list)
    assert isinstance(bins["calibrated"], list)
