"""Canonical bounded LLM-to-Python influence seam.

The provider contributes one validated categorical signal.  Python owns the
probability transform, normalization, market recomputation, economic metrics,
selection, and publication.  This module is shared by paper and production
canary adapters so their mathematics cannot drift.
"""
from __future__ import annotations

import copy
from typing import Any, Mapping


BOUNDED_ADJUSTMENT_POLICY_VERSION = "bounded_probability_adjustment_v1"
OUTCOMES = ("Home", "Draw", "Away")


def normalise_probabilities(values: Mapping[str, Any]) -> dict[str, float]:
    parsed = {key: max(0.0, float(values[key])) for key in OUTCOMES}
    total = sum(parsed.values())
    if total <= 0.0:
        raise ValueError("PROBABILITY_NORMALIZATION_FAILED")
    output = {key: value / total for key, value in parsed.items()}
    if any(value < 0.0 or value > 1.0 for value in output.values()):
        raise ValueError("INVALID_PROBABILITY_NORMALIZATION")
    return output


def bounded_probability_adjustment(base: Mapping[str, Any], *, selected_outcome: str,
                                   signal: str, max_delta: float) -> dict[str, Any]:
    """Apply a bounded categorical signal; no provider probability is read."""
    probabilities = normalise_probabilities(base)
    if selected_outcome not in OUTCOMES or signal not in {"support", "oppose", "neutral"}:
        raise ValueError("INVALID_STRUCTURED_SIGNAL")
    requested = max_delta if signal == "support" else -max_delta if signal == "oppose" else 0.0
    actual = (
        min(requested, 1.0 - probabilities[selected_outcome])
        if requested >= 0
        else -min(-requested, probabilities[selected_outcome])
    )
    other = [outcome for outcome in OUTCOMES if outcome != selected_outcome]
    other_total = sum(probabilities[outcome] for outcome in other)
    if other_total <= 0.0 and abs(actual) > 1e-12:
        raise ValueError("PROBABILITY_NORMALIZATION_FAILED")
    output = dict(probabilities)
    output[selected_outcome] += actual
    for outcome in other:
        output[outcome] -= actual * (probabilities[outcome] / other_total) if other_total else 0.0
    output = normalise_probabilities(output)
    delta = {key: output[key] - probabilities[key] for key in OUTCOMES}
    if any(abs(value) > max_delta + 1e-12 for value in delta.values()):
        raise ValueError("BOUNDED_ADJUSTMENT_POLICY_VIOLATION")
    return {
        "python_base_probabilities": probabilities,
        "llm_adjusted_probabilities": output,
        "probability_delta": delta,
        "adjustment_reason": f"structured_context_{signal}",
        "llm_signal": signal,
        "applied_delta": actual,
        "max_probability_delta": max_delta,
        "bounded_adjustment_policy_version": BOUNDED_ADJUSTMENT_POLICY_VERSION,
    }


def reweight_margin_distribution(distribution: Mapping[Any, Any], target: Mapping[str, float]) -> dict[Any, float]:
    """Preserve Python conditional margins while changing only 1X2 mass."""
    raw = {key: max(0.0, float(value)) for key, value in (distribution or {}).items()}
    total = sum(raw.values())
    if total <= 0.0:
        raise ValueError("MARGIN_DISTRIBUTION_UNAVAILABLE")
    raw = {key: value / total for key, value in raw.items()}
    grouped = {"Home": 0.0, "Draw": 0.0, "Away": 0.0}
    for key, value in raw.items():
        margin = int(key)
        grouped["Home" if margin > 0 else "Away" if margin < 0 else "Draw"] += value
    if any(grouped[outcome] <= 0.0 < target[outcome] for outcome in OUTCOMES):
        raise ValueError("MARGIN_DISTRIBUTION_CANNOT_REPRESENT_TARGET")
    factors = {
        outcome: target[outcome] / grouped[outcome] if grouped[outcome] > 0 else 0.0
        for outcome in OUTCOMES
    }
    adjusted: dict[Any, float] = {}
    for key, value in raw.items():
        margin = int(key)
        outcome = "Home" if margin > 0 else "Away" if margin < 0 else "Draw"
        adjusted[key] = value * factors[outcome]
    normalised = sum(adjusted.values())
    if normalised <= 0.0:
        raise ValueError("PROBABILITY_NORMALIZATION_FAILED")
    return {key: value / normalised for key, value in adjusted.items()}


def as_hda(raw: Mapping[str, Any]) -> dict[str, float]:
    return normalise_probabilities({
        "Home": raw.get("home", raw.get("Home")),
        "Draw": raw.get("draw", raw.get("Draw")),
        "Away": raw.get("away", raw.get("Away")),
    })


def validate_runtime_identity(expected: Mapping[str, Any], observed: Mapping[str, Any]) -> str | None:
    """Validate provider response identity against the frozen provider contract."""
    extensions = expected.get("material_extensions") or {}
    expected_values = {
        "provider": expected.get("provider"),
        "model": extensions.get("actual_model") or expected.get("model"),
        "model_fingerprint": expected.get("model_fingerprint"),
        "prompt_version": expected.get("prompt_version"),
        "schema_version": expected.get("schema_version"),
        "evidence_mode": expected.get("evidence_mode"),
        "odds_mode": expected.get("odds_mode"),
        "thinking_mode": expected.get("thinking_mode"),
        "feature_snapshot_version": expected.get("feature_snapshot_version"),
    }
    aliases = {"model": ("actual_model", "response_model", "model")}
    for field, frozen in expected_values.items():
        candidates = aliases.get(field, (field,))
        value = next((observed.get(key) for key in candidates if observed.get(key) not in (None, "")), None)
        # Fingerprints may be unavailable, but a frozen non-unknown fingerprint
        # must never accept an unknown response identity for policy effect.
        if field == "model_fingerprint" and frozen not in (None, "", "unknown") and value in (None, "", "unknown"):
            return "MODEL_FINGERPRINT_UNAVAILABLE"
        if value not in (None, "", "unknown") and frozen not in (None, "", "unknown") and str(value) != str(frozen):
            return "TREATMENT_RUNTIME_IDENTITY_MISMATCH"
    return None


def run_bounded_influence(*, expected_identity: Mapping[str, Any], observed_identity: Mapping[str, Any],
                          context_assessment: Mapping[str, Any], poisson_data: Mapping[str, Any],
                          selection_kwargs: Mapping[str, Any], control_result: Mapping[str, Any],
                          market_odds: Mapping[str, Any] | None, max_probability_delta: float) -> dict[str, Any]:
    """Produce a side-by-side Python control/treatment result without mutation."""
    mismatch = validate_runtime_identity(expected_identity, observed_identity)
    if mismatch:
        raise ValueError(mismatch)
    if context_assessment.get("validation_status") != "VALID":
        status = str(context_assessment.get("validation_status") or "INVALID")
        raise ValueError(status if status.startswith("EVIDENCE_") else "EVIDENCE_" + status)
    raw = context_assessment.get("raw") or {}
    signal = str(raw.get("assessment") or "unavailable")
    if signal not in {"support", "oppose", "neutral"}:
        raise ValueError("INVALID_STRUCTURED_SIGNAL")
    selection = str((control_result.get("1x2") or {}).get("prediction") or "")
    adjustment = bounded_probability_adjustment(
        as_hda(poisson_data.get("p1x2") or {}), selected_outcome=selection,
        signal=signal, max_delta=float(max_probability_delta),
    )
    adjusted_poisson = copy.deepcopy(dict(poisson_data))
    adjusted_poisson["p1x2"] = {
        "home": adjustment["llm_adjusted_probabilities"]["Home"] * 100,
        "draw": adjustment["llm_adjusted_probabilities"]["Draw"] * 100,
        "away": adjustment["llm_adjusted_probabilities"]["Away"] * 100,
    }
    adjusted_poisson["margin_distribution"] = reweight_margin_distribution(
        adjusted_poisson.get("margin_distribution") or {}, adjustment["llm_adjusted_probabilities"],
    )
    from backend.services.market_service import _python_select_markets

    args = copy.deepcopy(dict(selection_kwargs))
    args.update({
        "poisson_data": adjusted_poisson,
        "turn1_1x2": "", "turn1_1x2_conv": "", "turn1_ou": "", "turn1_ou_conv": "",
        "turn1_ah_side": "", "turn1_ah_conv": "", "turn1_verdict": "",
        "turn1_arm": "", "turn1_conv_src": "", "turn1_vote_share": None,
        "one_x_two_policy_mode": "bounded",
    })
    if abs(float(adjustment["applied_delta"])) <= 1e-12:
        # A validated neutral signal is a useful observation but has no state
        # mutation.  Its market graph is exactly the frozen Python control and
        # should not be executed/logged a second time.
        adjusted_result = copy.deepcopy(dict(control_result))
    else:
        adjusted_result = _python_select_markets(**args)
    adjusted_result["poisson_probs"] = adjusted_poisson
    from backend.services.best_bet_economics_service import build_economic_shadow

    control_for_economics = copy.deepcopy(dict(control_result))
    control_for_economics["poisson_probs"] = copy.deepcopy(dict(poisson_data))
    control_economics = build_economic_shadow(control_for_economics, market_odds)
    treatment_economics = (
        copy.deepcopy(control_economics)
        if abs(float(adjustment["applied_delta"])) <= 1e-12
        else build_economic_shadow(adjusted_result, market_odds)
    )
    control_best = copy.deepcopy(control_economics.get("best"))
    treatment_best = copy.deepcopy(treatment_economics.get("best"))
    return {
        **adjustment,
        "evidence_snapshot_id": raw.get("evidence_snapshot_id"),
        "claims": copy.deepcopy(raw.get("claims") or []),
        "adjusted_poisson": adjusted_poisson,
        "treatment_market_result": adjusted_result,
        "control": {
            "probabilities": adjustment["python_base_probabilities"],
            "economics": control_economics,
            "best_bet": control_best,
            "stake": 1.0 if control_best else 0.0,
            "stake_policy": "flat_unit_existing_policy_v1",
        },
        "treatment": {
            "probabilities": adjustment["llm_adjusted_probabilities"],
            "economics": treatment_economics,
            "best_bet": treatment_best,
            "stake": 1.0 if treatment_best else 0.0,
            "stake_policy": "flat_unit_existing_policy_v1",
        },
        "state_adjustment_scope": (
            "1X2_and_margin_distribution; total/BTTS distributions unchanged "
            "without a joint score surface"
        ),
    }
