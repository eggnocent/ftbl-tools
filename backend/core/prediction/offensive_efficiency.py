"""Canonical defensive guard for the legacy goals/xG finishing adjustment.

This module deliberately does *not* add sample-size shrinkage.  That would be
a modelling-policy change and needs a separately calibrated experiment.  It
does make the existing policy deterministic and safe: malformed or effectively
zero xG denominators produce a neutral factor rather than a clipped extreme.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any


OFFEFF_LOWER_CLAMP = 0.82
OFFEFF_UPPER_CLAMP = 1.22
OFFEFF_ACTIVATION_DELTA = 0.05
# A rate below 0.05 xG/match is an unusable divisor for a finishing ratio.  This
# is a data-integrity floor, not a finishing-performance prior or shrinkage.
OFFEFF_MIN_XG_PER_MATCH = 0.05
_THRESHOLD_EPSILON = 1e-12


@dataclass(frozen=True)
class OffensiveEfficiency:
    """Result of evaluating the existing goals-per-xG multiplier policy."""

    raw_factor: float | None
    factor: float
    applied: bool
    reason: str
    goals_per_match: float | None
    xg_per_match: float | None


def _finite_nonnegative(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0.0:
        return None
    return number


def evaluate_offensive_efficiency(
    goals_per_match: Any,
    xg_per_match: Any,
) -> OffensiveEfficiency:
    """Evaluate the frozen OffEff policy without mutating a lambda.

    Existing valid inputs retain the same formula:

      ``clip(goals_per_match / xg_per_match, 0.82, 1.22)``

    The activation boundary is strictly outside ±5%, evaluated with a tiny
    numerical tolerance so a mathematically exact 0.95/1.05 remains neutral.
    """
    goals = _finite_nonnegative(goals_per_match)
    xg = _finite_nonnegative(xg_per_match)
    if goals is None or xg is None:
        return OffensiveEfficiency(None, 1.0, False, "OFFEFF_NONFINITE_OR_MISSING", goals, xg)
    if xg < OFFEFF_MIN_XG_PER_MATCH:
        return OffensiveEfficiency(None, 1.0, False, "OFFEFF_XG_DENOMINATOR_TOO_SMALL", goals, xg)

    raw_factor = goals / xg
    # Inputs above are finite and xG is positive, but keep this boundary
    # explicit so malformed numeric implementations cannot reach a λ mutation.
    if not math.isfinite(raw_factor):
        return OffensiveEfficiency(None, 1.0, False, "OFFEFF_RATIO_NONFINITE", goals, xg)
    factor = max(OFFEFF_LOWER_CLAMP, min(OFFEFF_UPPER_CLAMP, raw_factor))
    applied = abs(factor - 1.0) > OFFEFF_ACTIVATION_DELTA + _THRESHOLD_EPSILON
    return OffensiveEfficiency(
        raw_factor=raw_factor,
        factor=factor,
        applied=applied,
        reason="OFFEFF_APPLIED" if applied else "OFFEFF_WITHIN_NEUTRAL_BAND",
        goals_per_match=goals,
        xg_per_match=xg,
    )


__all__ = [
    "OFFEFF_ACTIVATION_DELTA",
    "OFFEFF_LOWER_CLAMP",
    "OFFEFF_MIN_XG_PER_MATCH",
    "OFFEFF_UPPER_CLAMP",
    "OffensiveEfficiency",
    "evaluate_offensive_efficiency",
]
