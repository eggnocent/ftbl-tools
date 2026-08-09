from datetime import datetime, timedelta

from backend.core.prediction.btts_shadow_probability import (
    ARM,
    FEATURE_VERSION,
    FIT_DATA_CONTRACT,
    predict_shadow_btts,
    validate_frozen_features,
)


def _features(**changes):
    kickoff = datetime(2026, 8, 12, 12, 0)
    value = {
        "feature_version": FEATURE_VERSION,
        "source_contract": FIT_DATA_CONTRACT,
        "snapshot_at": (kickoff - timedelta(hours=1)).isoformat(),
        "kickoff_at": kickoff.isoformat(),
        "poisson_yes": 0.56,
        "home_pressure": 12.0,
        "away_pressure": 11.5,
    }
    value.update(changes)
    return value


def _coefficients():
    return {
        "feature_version": FEATURE_VERSION,
        "fit_data_contract": FIT_DATA_CONTRACT,
        "intercept": 0.0,
        "beta_poisson_logit": 0.8,
        "beta_home_pressure": 0.01,
        "beta_away_pressure": 0.01,
    }


def test_shadow_probability_accepts_only_frozen_non_market_features():
    result = predict_shadow_btts(_features(), _coefficients())

    assert result["arm"] == ARM
    assert result["status"] == "SHADOW_ONLY"
    assert 0.0 < result["probability_yes"] < 1.0
    assert result["probability_yes"] + result["probability_no"] == 1.0


def test_shadow_probability_fails_closed_on_lookahead_or_market_feature():
    future = _features(snapshot_at="2026-08-12T12:00:00")
    assert validate_frozen_features(future) == (False, "PIT_SNAPSHOT_INVALID")
    assert predict_shadow_btts(future, _coefficients())["probability_yes"] is None

    contaminated = _features(implied_yes=0.55)
    valid, reason = validate_frozen_features(contaminated)
    assert valid is False
    assert reason == "FORBIDDEN_FEATURE:implied_yes"


def test_shadow_probability_never_uses_uncontracted_coefficients():
    result = predict_shadow_btts(_features(), {"intercept": 0.0})

    assert result == {
        "arm": ARM,
        "status": "COEFFICIENTS_UNAVAILABLE",
        "probability_yes": None,
    }
