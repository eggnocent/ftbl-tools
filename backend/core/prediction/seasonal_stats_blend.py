"""Early-season, point-in-time-safe seasonal-stat blending.

Team-season aggregates are deliberately not trusted as a complete early-season
sample.  Consumers provide a current-season stat dictionary plus a completed
prior-season baseline; this module applies the deterministic transition policy
without doing any database I/O.
"""
from __future__ import annotations

from typing import Any, Mapping


# (inclusive upper bound, current-season weight).  Ten completed league games
# is the point at which the current season becomes the sole baseline.
SEASONAL_BLEND_SCHEDULE: tuple[tuple[int, float], ...] = (
    (2, 0.10),
    (4, 0.25),
    (7, 0.50),
    (9, 0.75),
)

# Seasonal rates used directly by the lambda/venue-lambda chains.  Recent
# metrics are deliberately excluded: previous-season L5 is not current form.
LAMBDA_RATE_KEYS: tuple[str, ...] = (
    "xg_per_match", "xga_per_match",
    "avg_goals_for", "avg_goals_against",
    "xg_home_pm", "xga_home_pm", "gf_home_pm", "ga_home_pm",
    "xg_away_pm", "xga_away_pm", "gf_away_pm", "ga_away_pm",
)


def prior_season_key(season: str | None) -> str | None:
    """Return the immediately preceding canonical season key.

    Supports both European ``YYYY-YYYY`` and calendar-year ``YYYY`` keys.
    Sentinel/noncanonical keys intentionally have no prior-season fallback.
    """
    value = str(season or "").strip()
    if len(value) == 4 and value.isdigit():
        return str(int(value) - 1)
    parts = value.split("-")
    if len(parts) == 2 and all(len(part) == 4 and part.isdigit() for part in parts):
        return f"{int(parts[0]) - 1}-{int(parts[1]) - 1}"
    return None


def current_season_weight(completed_matches: int | None) -> float:
    """Weight of the current season under the agreed transition schedule."""
    n = max(0, int(completed_matches or 0))
    for upper_bound, weight in SEASONAL_BLEND_SCHEDULE:
        if n <= upper_bound:
            return weight
    return 1.0


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def blend_lambda_inputs(
    current: Mapping[str, Any],
    prior: Mapping[str, Any] | None,
    *,
    completed_matches: int | None,
    prior_source: str | None,
    prior_matches: int | None = None,
) -> dict[str, Any]:
    """Blend lambda-bearing rates and attach immutable decision provenance.

    A missing metric never becomes zero.  If either side of an individual
    metric is unavailable, its available value is retained and explicitly
    recorded; the policy remains useful when one provider lacks venue splits.
    """
    result = dict(current)
    n_current = max(0, int(completed_matches or 0))
    current_weight = current_season_weight(n_current)
    prior_weight = round(1.0 - current_weight, 4)
    baseline = dict(prior or {})
    metrics: dict[str, str] = {}

    for key in LAMBDA_RATE_KEYS:
        current_value = _number(result.get(key))
        prior_value = _number(baseline.get(key))
        if current_value is not None and prior_value is not None and current_weight < 1.0:
            result[key] = round(
                current_weight * current_value + prior_weight * prior_value,
                4,
            )
            metrics[key] = "blended"
        elif current_value is not None:
            metrics[key] = "current_only"
        elif prior_value is not None:
            result[key] = prior_value
            metrics[key] = "prior_only"

    result["matches_played"] = n_current
    metadata = {
        "policy": "early_season_v1",
        "current_completed_matches": n_current,
        "current_weight": current_weight,
        "prior_weight": prior_weight,
        "prior_source": prior_source if prior else None,
        "prior_matches": prior_matches,
        "metrics": metrics,
    }
    result["seasonal_blend"] = metadata
    arbitration = result.get("_source_arbitration")
    if isinstance(arbitration, Mapping):
        result["_source_arbitration"] = {
            **dict(arbitration),
            "seasonal_blend": metadata,
        }
    return result


__all__ = [
    "LAMBDA_RATE_KEYS",
    "SEASONAL_BLEND_SCHEDULE",
    "blend_lambda_inputs",
    "current_season_weight",
    "prior_season_key",
]
