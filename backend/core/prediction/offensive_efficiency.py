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
# Minimum fraction of the goals sample that must also carry xG before the
# goals/xG ratio is statistically valid.  `goals_per_match` is averaged over
# every finished fixture, while `xg_per_match` is averaged only over fixtures
# with xG.  When those two samples diverge this much, the numerator and
# denominator no longer describe the same matches and the ratio is not a valid
# finishing-efficiency estimate.
OFFEFF_MIN_XG_COVERAGE_RATIO = 0.80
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


def _coverage_mismatch(score_matches: Any, xg_matches: Any) -> bool:
    """True when the xG sample covers too little of the goals sample.

    Returns False when either count is unknown, so a caller that cannot see the
    sample sizes keeps the legacy behaviour instead of silently disabling the
    adjustment.
    """
    scores = _finite_nonnegative(score_matches)
    xgs = _finite_nonnegative(xg_matches)
    if scores is None or xgs is None:
        return False
    if scores <= 0:
        return False
    if xgs > scores:
        return False
    return (xgs / scores) < OFFEFF_MIN_XG_COVERAGE_RATIO


def evaluate_offensive_efficiency(
    goals_per_match: Any,
    xg_per_match: Any,
    score_matches: Any = None,
    xg_matches: Any = None,
) -> OffensiveEfficiency:
    """Evaluate the frozen OffEff policy without mutating a lambda.

    Existing valid inputs retain the same formula:

      ``clip(goals_per_match / xg_per_match, 0.82, 1.22)``

    The activation boundary is strictly outside ±5%, evaluated with a tiny
    numerical tolerance so a mathematically exact 0.95/1.05 remains neutral.

    ``score_matches`` / ``xg_matches`` are the sample sizes behind the two
    rates.  When both are known and the xG sample covers less than
    ``OFFEFF_MIN_XG_COVERAGE_RATIO`` of the goals sample, the ratio is skipped:
    its numerator and denominator would describe different match sets.  Unknown
    counts preserve the legacy behaviour rather than silently disabling a valid
    adjustment on missing metadata.
    """
    goals = _finite_nonnegative(goals_per_match)
    xg = _finite_nonnegative(xg_per_match)
    if goals is None or xg is None:
        return OffensiveEfficiency(None, 1.0, False, "OFFEFF_NONFINITE_OR_MISSING", goals, xg)
    if xg < OFFEFF_MIN_XG_PER_MATCH:
        return OffensiveEfficiency(None, 1.0, False, "OFFEFF_XG_DENOMINATOR_TOO_SMALL", goals, xg)

    if _coverage_mismatch(score_matches, xg_matches):
        return OffensiveEfficiency(None, 1.0, False, "OFFEFF_COVERAGE_MISMATCH", goals, xg)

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
    "OFFEFF_MIN_XG_COVERAGE_RATIO",
    "OFFEFF_MIN_XG_PER_MATCH",
    "OFFEFF_UPPER_CLAMP",
    "OffensiveEfficiency",
    "evaluate_offensive_efficiency",
]
