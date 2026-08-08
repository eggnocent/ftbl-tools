import pytest


def test_isotonic_calibrator_is_monotonic_and_shrunk_by_global_prior():
    from backend.core.prediction.ah_margin_calibration import (
        apply_isotonic,
        fit_margin_calibration,
    )

    rows = [
        {"model_probability": 0.40, "outcome": 0, "bucket": "all"},
        {"model_probability": 0.45, "outcome": 1, "bucket": "all"},
        {"model_probability": 0.60, "outcome": 1, "bucket": "all"},
        {"model_probability": 0.70, "outcome": 0, "bucket": "all"},
    ]
    fitted = fit_margin_calibration(rows, min_bucket=10, prior_strength=2.0)

    values = [apply_isotonic(fitted["global"], p) for p in (0.4, 0.45, 0.6, 0.7)]
    assert values == sorted(values)
    assert all(0.0 <= value <= 1.0 for value in values)
    assert fitted["metadata"]["fit_type"] == "isotonic_pava"


def test_small_bucket_falls_back_to_global_calibrator():
    from backend.core.prediction.ah_margin_calibration import fit_margin_calibration

    rows = [
        {"model_probability": 0.5, "outcome": 1, "bucket": "small"},
        {"model_probability": 0.6, "outcome": 0, "bucket": "small"},
        {"model_probability": 0.7, "outcome": 1, "bucket": "large"},
    ]
    fitted = fit_margin_calibration(rows, min_bucket=3)

    assert fitted["buckets"]["small"]["source"] == "global_fallback"
    assert fitted["buckets"]["large"]["source"] == "global_fallback"
    assert fitted["metadata"]["n_rows"] == 3
