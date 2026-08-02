"""Pure helpers for knockout-leg λ adjustments."""
from __future__ import annotations


_KO_LAM_BOOSTS = {
    "Champions League": {"trailing": 1.08, "level": 1.12},
    "Europa League": {"trailing": 1.06, "level": 1.08},
    "Conference League": {"trailing": 1.00, "level": 1.00},
}


def knockout_lambda_factor(competition: str | None, aggregate_state: str | None) -> float:
    """Return the multiplicative total-goals factor for a leg-two state."""
    boosts = _KO_LAM_BOOSTS.get(
        competition or "",
        {"trailing": 1.04, "level": 1.05},
    )
    if aggregate_state in {"home", "away"}:
        return boosts["trailing"]
    if aggregate_state == "level":
        return boosts["level"]
    return 1.0
