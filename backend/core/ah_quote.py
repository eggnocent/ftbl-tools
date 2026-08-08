"""Shared executable Asian Handicap quote resolution."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import math
from typing import Any


_QUARTER = Decimal("0.25")
_LINE_ARTIFACT_TOLERANCE = Decimal("0.000001")


def resolve_ah_quote(
    side: str,
    line: float,
    spreads: dict[str, Any] | None,
    spreads_lines: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Resolve only an exact, executable AH quote for a selected line.

    Odds ladders are expressed from the home-team perspective.  Interpolation
    and endpoint clamping deliberately have no executable fallback here:
    a different handicap is a different bet contract.
    """
    selected_tick = _quarter_tick(line)
    if selected_tick is None:
        return _missing(None)
    selected_line = selected_tick / 4
    if side not in {"Home", "Away"}:
        return _missing(selected_line)

    target_tick = selected_tick if side == "Home" else -selected_tick
    target = target_tick / 4
    odds_key = "home" if side == "Home" else "away"
    implied_key = "implied_home" if side == "Home" else "implied_away"

    for entry in spreads_lines or []:
        quote = _valid_exact_quote(entry, target_tick, odds_key, implied_key)
        if quote is not None:
            return {**quote, "source": "exact_ladder", "executable": True}

    quote = _valid_exact_quote(spreads, target_tick, odds_key, implied_key)
    if quote is not None:
        return {**quote, "source": "exact_main", "executable": True}

    return _missing(target)


def _valid_exact_quote(
    entry: dict[str, Any] | None,
    target_tick: int,
    odds_key: str,
    implied_key: str,
) -> dict[str, Any] | None:
    if not isinstance(entry, dict) or _quarter_tick(entry.get("line")) != target_tick:
        return None
    try:
        odds = float(entry.get(odds_key))
        implied = float(entry.get(implied_key))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(odds) or not math.isfinite(implied) or odds <= 1.0 or not 0.0 < implied < 1.0:
        return None
    return {"line": target_tick / 4, "raw_odds": odds, "implied_prob": implied}


def _missing(target: float | None) -> dict[str, Any]:
    return {
        "line": target,
        "raw_odds": None,
        "implied_prob": None,
        "source": "missing",
        "executable": False,
    }


def _quarter_tick(value: Any) -> int | None:
    """Return a canonical AH quarter-line tick, accepting only float noise.

    The shared inputs are ordinary decimal strings or binary floats.  A value
    such as ``-0.2500000001`` is the same bookmaker contract as ``-0.25``;
    ``-0.241`` is not.  Canonical integer ticks prevent nearby contracts from
    silently passing an executable-price check.
    """
    try:
        decimal = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not decimal.is_finite():
        return None
    tick = int((decimal / _QUARTER).to_integral_value(rounding=ROUND_HALF_EVEN))
    canonical = Decimal(tick) * _QUARTER
    if abs(decimal - canonical) > _LINE_ARTIFACT_TOLERANCE:
        return None
    return tick
