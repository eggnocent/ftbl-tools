"""Shared O/U quote resolution for selection and value-bet detection."""
from __future__ import annotations

from typing import Any


def resolve_totals_quote(
    line: float,
    direction: str,
    totals: dict[str, Any] | None,
    totals_lines: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Resolve an implied total-goals quote without crossing market lines.

    Exact quotes are executable. Interpolation is returned for analytical use
    only; it is never considered an executable bookmaker quote.
    """
    target = float(line)
    is_over = direction.lower() == "over"
    key = "implied_over" if is_over else "implied_under"
    odds_key = "over" if is_over else "under"
    lines = list(totals_lines or [])

    for entry in lines:
        if (
            _same_line(entry.get("line"), target)
            and _valid_probability(entry.get(key))
            and _valid_odds(entry.get(odds_key))
        ):
            return {
                "implied_prob": float(entry[key]),
                "raw_odds": float(entry[odds_key]),
                "source": "exact_ladder",
                "executable": True,
            }

    if (
        isinstance(totals, dict)
        and _same_line(totals.get("line"), target)
        and _valid_probability(totals.get(key))
        and _valid_odds(totals.get(odds_key))
    ):
        return {
            "implied_prob": float(totals[key]),
            "raw_odds": float(totals[odds_key]),
            "source": "exact_main",
            "executable": True,
        }

    points = sorted(
        (
            float(entry["line"]),
            float(entry[key]),
        )
        for entry in lines
        if _valid_line(entry.get("line")) and _valid_probability(entry.get(key))
    )
    for (left_line, left_prob), (right_line, right_prob) in zip(points, points[1:]):
        if left_line < target < right_line:
            fraction = (target - left_line) / (right_line - left_line)
            return {
                "implied_prob": left_prob + fraction * (right_prob - left_prob),
                "raw_odds": None,
                "source": "interpolated",
                "executable": False,
            }

    return {"implied_prob": None, "raw_odds": None, "source": "missing", "executable": False}


def _same_line(value: Any, target: float) -> bool:
    try:
        return abs(float(value) - target) < 0.01
    except (TypeError, ValueError):
        return False


def _valid_line(value: Any) -> bool:
    try:
        float(value)
        return True
    except (TypeError, ValueError):
        return False


def _valid_probability(value: Any) -> bool:
    try:
        probability = float(value)
    except (TypeError, ValueError):
        return False
    return 0.0 < probability < 1.0


def _valid_odds(value: Any) -> bool:
    try:
        odds = float(value)
    except (TypeError, ValueError):
        return False
    return odds > 1.0
