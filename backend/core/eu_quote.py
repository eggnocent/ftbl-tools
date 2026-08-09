"""Executable quote resolution for European Handicap selections.

EU handicap is only actionable when an equivalent single-market contract is
actually quoted.  This module centralises that boundary so selector, MinOdds,
value-bet detection, and forward evidence cannot disagree about what can be
placed.
"""
from __future__ import annotations

import math
from typing import Any

from backend.core.ah_quote import resolve_ah_quote
from backend.core.eu_anchor import ah_line_implied, dc_implied


def resolve_eu_quote(
    side: str,
    level: int,
    market_odds: dict[str, Any] | None,
) -> dict[str, Any]:
    """Resolve an EU handicap selection into an exact executable proxy quote.

    ``level`` follows the selector convention: ``-1`` = EU +1, ``0`` = EU 0,
    ``1`` = EU -1 and ``2`` = EU -2.  ``analysis_implied_prob`` is allowed to
    be interpolated/derived for explanation, but only ``executable=True`` may
    drive an edge, a value-bet, or a forward ROI observation.
    """
    if side not in {"Home", "Away"}:
        return _missing("INVALID_SELECTION")
    if level not in {-1, 0, 1, 2}:
        return _missing("UNSUPPORTED_LINE")

    odds = market_odds or {}
    if level == -1:
        return _resolve_plus_one(side, odds)
    if level == 0:
        return _resolve_zero(side, odds)
    return _resolve_negative(side, level, odds)


def _resolve_plus_one(side: str, odds: dict[str, Any]) -> dict[str, Any]:
    dc = odds.get("double_chance") or {}
    key = "1X" if side == "Home" else "X2"
    raw = _valid_odds(dc.get(key))
    implied_pct = dc_implied(side, dc)
    if raw is not None and implied_pct is not None:
        return _quote(
            raw_odds=raw,
            implied_prob=implied_pct / 100.0,
            analysis_implied_prob=implied_pct / 100.0,
            source="exact_double_chance",
            status="EXECUTABLE",
        )

    h2h = odds.get("h2h") or {}
    opponent_key = "implied_away" if side == "Home" else "implied_home"
    opponent = _valid_probability(h2h.get(opponent_key))
    if opponent is not None:
        return _analysis(
            1.0 - opponent,
            source="derived_1x2_complement",
            status="ANALYSIS_DERIVED",
        )
    return _missing("MISSING_EXACT_DOUBLE_CHANCE")


def _resolve_zero(side: str, odds: dict[str, Any]) -> dict[str, Any]:
    h2h = odds.get("h2h") or {}
    raw = _valid_odds(h2h.get("home" if side == "Home" else "away"))
    implied = _valid_probability(h2h.get("implied_home" if side == "Home" else "implied_away"))
    if raw is not None and implied is not None:
        return _quote(
            raw_odds=raw,
            implied_prob=implied,
            analysis_implied_prob=implied,
            source="exact_1x2",
            status="EXECUTABLE",
        )
    return _missing("MISSING_EXACT_1X2")


def _resolve_negative(side: str, level: int, odds: dict[str, Any]) -> dict[str, Any]:
    # EU -n wins only by n+1 or more.  AH -(n+.5) has the identical payoff.
    ah_line = -(level + 0.5)
    exact = resolve_ah_quote(
        side,
        ah_line,
        odds.get("spreads"),
        odds.get("spreads_lines"),
    )
    if exact["executable"]:
        implied = float(exact["implied_prob"])
        return _quote(
            raw_odds=float(exact["raw_odds"]),
            implied_prob=implied,
            analysis_implied_prob=implied,
            source=f"{exact['source']}_ah_{ah_line:+.1f}",
            status="EXECUTABLE",
        )

    home_line = ah_line if side == "Home" else -ah_line
    interpolated_pct = ah_line_implied(side, home_line, odds.get("spreads_lines"))
    if interpolated_pct is not None:
        return _analysis(
            interpolated_pct / 100.0,
            source=f"interpolated_ah_{home_line:+.1f}",
            status="ANALYSIS_INTERPOLATED",
        )
    return _missing("MISSING_EXACT_AH_EQUIVALENT")


def _quote(*, raw_odds: float, implied_prob: float, analysis_implied_prob: float,
           source: str, status: str) -> dict[str, Any]:
    return {
        "raw_odds": raw_odds,
        "implied_prob": implied_prob,
        "analysis_implied_prob": analysis_implied_prob,
        "source": source,
        "status": status,
        "executable": True,
    }


def _analysis(implied_prob: float, *, source: str, status: str) -> dict[str, Any]:
    return {
        "raw_odds": None,
        "implied_prob": None,
        "analysis_implied_prob": implied_prob,
        "source": source,
        "status": status,
        "executable": False,
    }


def _missing(status: str) -> dict[str, Any]:
    return {
        "raw_odds": None,
        "implied_prob": None,
        "analysis_implied_prob": None,
        "source": "missing",
        "status": status,
        "executable": False,
    }


def _valid_probability(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) and 0.0 < result < 1.0 else None


def _valid_odds(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) and result > 1.0 else None
