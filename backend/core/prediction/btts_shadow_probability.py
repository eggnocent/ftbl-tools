"""PIT-safe, non-production BTTS probability stacker.

This module is intentionally not imported by market selection.  Its only job
is to make a future shadow arm auditable: it accepts frozen pre-kickoff model
features, rejects look-ahead / market-odds inputs, and outputs an independent
probability.  Promotion is governed by forward evidence, never this module.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Iterable


ARM = "shadow_pit_logit_v2"
FEATURE_VERSION = "pit_btts_pressure_features_v2"
FIT_DATA_CONTRACT = "PIT_FROZEN_NO_MARKET_ODDS"
_PROBABILITY_FEATURES = ("poisson_yes",)
_PRESSURE_FEATURES = ("home_pressure", "away_pressure")
_FORBIDDEN_FEATURE_TOKENS = ("odds", "implied", "closing", "result", "outcome")


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _logit(probability: float) -> float:
    p = min(1.0 - 1e-6, max(1e-6, probability))
    return math.log(p / (1.0 - p))


def _sigmoid(value: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, value))))


def validate_frozen_features(features: dict[str, Any]) -> tuple[bool, str]:
    """Validate point-in-time and feature-only contract before any prediction."""
    if not isinstance(features, dict):
        return False, "FEATURES_INVALID"
    if features.get("feature_version") != FEATURE_VERSION:
        return False, "FEATURE_VERSION_INVALID"
    snapshot_at = _as_datetime(features.get("snapshot_at"))
    kickoff_at = _as_datetime(features.get("kickoff_at"))
    if snapshot_at is None or kickoff_at is None or snapshot_at >= kickoff_at:
        return False, "PIT_SNAPSHOT_INVALID"
    if features.get("source_contract") != FIT_DATA_CONTRACT:
        return False, "SOURCE_CONTRACT_INVALID"
    for key in features:
        normalised = str(key).lower()
        if any(token in normalised for token in _FORBIDDEN_FEATURE_TOKENS):
            return False, f"FORBIDDEN_FEATURE:{key}"
    for key in _PROBABILITY_FEATURES:
        value = _as_float(features.get(key))
        if value is None or not 0.0 < value < 1.0:
            return False, f"FEATURE_INVALID:{key}"
    for key in _PRESSURE_FEATURES:
        value = _as_float(features.get(key))
        if value is None or value < 0.0:
            return False, f"FEATURE_INVALID:{key}"
    return True, "VALID"


def predict_shadow_btts(features: dict[str, Any], coefficients: dict[str, Any] | None) -> dict[str, Any]:
    """Return a shadow-only BTTS probability or a fail-closed status.

    ``coefficients`` must state the same PIT/no-market contract.  The returned
    mapping is suitable for a later shadow capture job but has no production
    selector side effect.
    """
    valid, reason = validate_frozen_features(features)
    if not valid:
        return {"arm": ARM, "status": reason, "probability_yes": None}
    coefficients = coefficients or {}
    if (
        coefficients.get("feature_version") != FEATURE_VERSION
        or coefficients.get("fit_data_contract") != FIT_DATA_CONTRACT
    ):
        return {"arm": ARM, "status": "COEFFICIENTS_UNAVAILABLE", "probability_yes": None}
    required = (
        "intercept", "beta_poisson_logit",
        "beta_home_pressure", "beta_away_pressure",
    )
    values = {key: _as_float(coefficients.get(key)) for key in required}
    if any(value is None for value in values.values()):
        return {"arm": ARM, "status": "COEFFICIENTS_INVALID", "probability_yes": None}
    score = (
        values["intercept"]
        + values["beta_poisson_logit"] * _logit(float(features["poisson_yes"]))
        + values["beta_home_pressure"] * float(features["home_pressure"])
        + values["beta_away_pressure"] * float(features["away_pressure"])
    )
    probability_yes = round(_sigmoid(score), 6)
    return {
        "arm": ARM,
        "status": "SHADOW_ONLY",
        "probability_yes": probability_yes,
        "probability_no": round(1.0 - probability_yes, 6),
        "feature_version": FEATURE_VERSION,
        "fit_data_contract": FIT_DATA_CONTRACT,
    }


def fit_shadow_coefficients(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Fit a logit stacker only from frozen PIT feature rows.

    The caller supplies frozen rows rather than this module querying mutable
    ``TeamStats``. This prevents the historical look-ahead that invalidated the
    legacy GAP-BTTS fit. Raw odds/implied values are rejected by the same input
    contract and are never part of the feature vector.
    """
    try:
        import numpy as np
        from scipy.optimize import minimize
    except ImportError as exc:  # pragma: no cover - environment dependent
        return {"status": "SCIPY_UNAVAILABLE", "detail": str(exc)}

    vectors: list[list[float]] = []
    outcomes: list[int] = []
    for row in rows:
        features = row.get("features") if isinstance(row, dict) else None
        valid, reason = validate_frozen_features(features or {})
        outcome = row.get("outcome_yes") if isinstance(row, dict) else None
        if not valid:
            return {"status": "PIT_CONTRACT_VIOLATION", "detail": reason}
        if outcome not in (0, 1, False, True):
            return {"status": "OUTCOME_INVALID"}
        vectors.append([
            1.0,
            _logit(float(features["poisson_yes"])),
            float(features["home_pressure"]),
            float(features["away_pressure"]),
        ])
        outcomes.append(int(outcome))
    if len(vectors) < 100:
        return {"status": "INSUFFICIENT_PIT_SAMPLE", "n_samples": len(vectors)}

    x = np.array(vectors, dtype=float)
    y = np.array(outcomes, dtype=float)

    def loss(params):
        score = np.clip(x @ params, -20, 20)
        probability = np.clip(1.0 / (1.0 + np.exp(-score)), 1e-9, 1 - 1e-9)
        return -float(np.mean(y * np.log(probability) + (1 - y) * np.log(1 - probability)))

    fit = minimize(loss, x0=np.zeros(4), method="BFGS")
    params = fit.x
    return {
        "status": "FITTED_SHADOW_ONLY",
        "arm": ARM,
        "feature_version": FEATURE_VERSION,
        "fit_data_contract": FIT_DATA_CONTRACT,
        "n_samples": len(vectors),
        "intercept": round(float(params[0]), 8),
        "beta_poisson_logit": round(float(params[1]), 8),
        "beta_home_pressure": round(float(params[2]), 8),
        "beta_away_pressure": round(float(params[3]), 8),
        "optimisation_success": bool(fit.success),
    }
