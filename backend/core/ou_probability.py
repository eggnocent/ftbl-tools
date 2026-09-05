"""Canonical O/U probabilities. Display percentages never enter economics."""
import math

from backend.core.bet_candidate import ou_settlement_probabilities

PROBABILITY_POLICY_VERSION = "ou_total_distribution_v1"
LEGACY_POLICY_VERSION = "ou_smile_legacy_diagnostic_v1"


def settlement(distribution, direction, line):
    if not isinstance(distribution, dict) or not distribution:
        raise ValueError("MISSING_CANONICAL_OU_DISTRIBUTION")
    try:
        mass = sum(float(p) for p in distribution.values())
        valid_buckets = all(float(k) == int(k) and int(k) >= 0 for k in distribution)
        valid_line = math.isfinite(float(line)) and float(line) > 0 and float(line) * 4 == round(float(line) * 4)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("INVALID_CANONICAL_OU_DISTRIBUTION") from exc
    if not valid_buckets or not valid_line or not math.isfinite(mass) or abs(mass - 1) > 1e-6:
        raise ValueError("INVALID_CANONICAL_OU_DISTRIBUTION")
    return ou_settlement_probabilities(distribution, direction, float(line))


def probability(distribution, direction, line):
    """P(full win); integer/quarter economics must also consume all five states."""
    return settlement(distribution, direction, line)["win"]


def canonical_table(distribution):
    return {str(line): probability(distribution, "Over", line) * 100.0
            for line in (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5)}
