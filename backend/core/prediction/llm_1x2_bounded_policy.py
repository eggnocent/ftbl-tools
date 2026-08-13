"""Versioned rollout policy for bounded DeepSeek influence on 1X2.

The selector owns the decision: DeepSeek may only adjust the recommendation
confidence after Python has fixed the outcome and model probability.  Keeping
this policy independent from provider/runtime handling makes the rollout arm
auditable and deterministic for a match id.
"""
from __future__ import annotations

import hashlib
import math
import os
import json
from dataclasses import dataclass


POLICY_VERSION = os.getenv("LLM_1X2_POLICY_VERSION", "llm_1x2_bounded_v1")
VALID_MODES = frozenset({"off", "shadow", "canary", "full"})
DEFAULT_MODE = "shadow"
DEFAULT_CANARY_PERCENT = 10.0
DEFAULT_DELTA = 0.015
EXPERIMENTAL_WEIGHT_VERSION = "agreement_weight_shadow_v1"
FEATURE_SNAPSHOT_VERSION = "prediction_features_v1"


@dataclass(frozen=True)
class Bounded1X2Settings:
    mode: str
    canary_percent: float
    experimental_policy_weight: float
    revalidated_treatment_id: str | None
    rollout_salt: str


def validate_mode(mode: str | None = None) -> str:
    value = (mode or os.getenv("LLM_1X2_BOUNDED_MODE", DEFAULT_MODE)).strip().lower()
    if value not in VALID_MODES:
        raise ValueError(f"INVALID_LLM_1X2_BOUNDED_MODE: {value!r}")
    return value


def validate_canary_percent(percent: float | int | str | None = None) -> float:
    raw = percent if percent is not None else os.getenv(
        "LLM_1X2_BOUNDED_CANARY_PERCENT", str(DEFAULT_CANARY_PERCENT)
    )
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"INVALID_LLM_1X2_BOUNDED_CANARY_PERCENT: {raw!r}") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 100.0:
        raise ValueError(f"INVALID_LLM_1X2_BOUNDED_CANARY_PERCENT: {raw!r}; expected 0..100")
    return value


def validate_experimental_policy_weight(weight: float | int | str | None = None) -> float:
    raw = weight if weight is not None else os.getenv(
        "LLM_1X2_EXPERIMENTAL_POLICY_WEIGHT",
        os.getenv("LLM_1X2_BOUNDED_DELTA", str(DEFAULT_DELTA)),
    )
    try:
        value = abs(float(raw))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"INVALID_LLM_1X2_EXPERIMENTAL_POLICY_WEIGHT: {raw!r}") from exc
    if not math.isfinite(value) or value > 0.05:
        raise ValueError(f"INVALID_LLM_1X2_EXPERIMENTAL_POLICY_WEIGHT: {raw!r}; expected 0..0.05")
    return value


def load_settings(
    *, mode: str | None = None, canary_percent: float | int | str | None = None,
    experimental_policy_weight: float | int | str | None = None,
) -> Bounded1X2Settings:
    return Bounded1X2Settings(
        mode=validate_mode(mode),
        canary_percent=validate_canary_percent(canary_percent),
        experimental_policy_weight=validate_experimental_policy_weight(experimental_policy_weight),
        revalidated_treatment_id=os.getenv("LLM_1X2_REVALIDATED_TREATMENT_ID") or None,
        rollout_salt=os.getenv("LLM_1X2_ROLLOUT_SALT", POLICY_VERSION),
    )


def deterministic_canary_assignment(match_id: int | str, percent: float, *, rollout_salt: str = POLICY_VERSION) -> bool:
    if percent <= 0.0:
        return False
    if percent >= 100.0:
        return True
    if match_id is None or not str(match_id).strip():
        raise ValueError("LLM_1X2_CANARY_MATCH_ID_REQUIRED")
    digest = hashlib.sha256(f"{rollout_salt}:{match_id}".encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:8], byteorder="big") % 1_000_000
    return bucket < round(percent * 10_000)


def active_arm(settings: Bounded1X2Settings, match_id: int | str | None, *, treatment_id: str | None) -> tuple[str, bool, str | None]:
    """Return the production arm and whether this match is in the canary cohort."""
    if settings.mode == "full":
        if settings.revalidated_treatment_id != treatment_id:
            # A drifted treatment must never regain authority through the
            # historical hybrid selector.  The only safe fallback is the
            # deterministic Python baseline.
            return "python_base", False, "TREATMENT_REVALIDATION_REQUIRED"
        return "bounded", True, None
    if settings.mode == "canary":
        assigned = deterministic_canary_assignment(match_id, settings.canary_percent, rollout_salt=settings.rollout_salt)
        if assigned and settings.revalidated_treatment_id != treatment_id:
            return "python_base", False, "TREATMENT_REVALIDATION_REQUIRED"
        # The control cohort is Python-only, not the pre-Case-1 hybrid path.
        return ("bounded" if assigned else "python_base"), assigned, None
    # SHADOW records observations but has no policy effect.
    return "python_base", False, "SHADOW_NO_POLICY_EFFECT"


def llm_signal(*, llm_pick: str, python_pick: str, available: bool) -> str:
    """Raw observation from DeepSeek; it is not a probability or confidence delta."""
    if not available or llm_pick not in {"Home", "Draw", "Away"}:
        return "unavailable"
    if llm_pick == python_pick:
        return "agree"
    return "disagree"


def experimental_policy_weight(signal: str, weight: float) -> float:
    """Heuristic shadow treatment, deliberately not an empirically calibrated LLM probability."""
    return weight if signal == "agree" else (-weight if signal == "disagree" else 0.0)


def treatment_identity(*, provider: str, requested_model: str, response_model: str | None,
                       system_fingerprint: str | None, prompt_version: str,
                       schema_version: str, feature_snapshot_version: str,
                       settings: Bounded1X2Settings) -> dict:
    # Case 5's canonical identity is the source of treatment isolation.  Keep
    # the legacy aliases below because Case 1--4 snapshots/readers still expose
    # them, but every new snapshot now also has the complete canonical fields.
    from backend.core.eval.deepseek_case5 import canonical_treatment
    canonical = canonical_treatment(
        provider=provider,
        model=response_model or requested_model,
        model_fingerprint=system_fingerprint,
        prompt_version=prompt_version,
        schema_version=schema_version,
        policy_version=POLICY_VERSION,
        evidence_mode="full",
        odds_mode="include",
        thinking_mode=True,
        feature_snapshot_version=feature_snapshot_version,
        market_policy_version=f"{EXPERIMENTAL_WEIGHT_VERSION}:{settings.experimental_policy_weight:.6f}",
    )
    identity = {
        "provider": provider, "requested_model": requested_model,
        "response_model": response_model or requested_model,
        "model_version": system_fingerprint,
        "prompt_version": prompt_version, "schema_version": schema_version,
        "bounded_policy_version": POLICY_VERSION,
        "experimental_policy_weight_version": EXPERIMENTAL_WEIGHT_VERSION,
        "experimental_policy_weight": settings.experimental_policy_weight,
        "feature_snapshot_version": feature_snapshot_version,
        "thinking_mode": True, "temperature": 0.1, "top_p": 0.90,
        "rollout_salt": settings.rollout_salt,
    }
    return {**identity, **canonical}
