"""Point-in-time Asian Handicap EV diagnostics for an exact entry contract.

The market anchor is a shadow calibration baseline fitted before the active AH
direction policy. It is deliberately not an eligibility or ranking rule: a
single bookmaker's own 1X2 probabilities cannot establish a betting edge.
"""

from __future__ import annotations

import math
from typing import Any

from backend.core.ah_settlement import HALF_LOSS, HALF_WIN, LOSS, PUSH, WIN
from backend.core.prediction.ah_margin_surface import settlement_probabilities


CALIBRATION_VERSION = "ah_exact_ev_market_anchor_v1"
MODEL_WEIGHT = 0.0
FIT_CUTOFF_DATE = "2026-09-09"
_OUTCOMES = (WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS)


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def exact_settlement_ev(probabilities: dict[str, float], odds: float) -> float | None:
    """Net return per unit stake, including half settlement and refunds."""
    price = _number(odds)
    values = [_number(probabilities.get(outcome)) for outcome in _OUTCOMES]
    if (price is None or price <= 1.0 or any(value is None or value < 0 for value in values)
            or abs(sum(values) - 1.0) > 1e-5):
        return None
    win, half_win, _, half_loss, loss = values
    return win * (price - 1.0) + half_win * (price - 1.0) / 2.0 - half_loss / 2.0 - loss


def quarter_ev_from_three_way(
    side: str, line: float, odds: float, probabilities: dict[str, float]
) -> float | None:
    """Exact ±0.25 EV from home/draw/away probabilities and exact AH odds."""
    price = _number(odds)
    selected_line = _number(line)
    if side not in {"Home", "Away"} or selected_line not in {-0.25, 0.25} or price is None or price <= 1.0:
        return None
    home = _number(probabilities.get("home"))
    draw = _number(probabilities.get("draw"))
    away = _number(probabilities.get("away"))
    if (home is None or draw is None or away is None
            or min(home, draw, away) < 0 or max(home, draw, away) > 1
            or abs(home + draw + away - 1.0) > 0.01):
        return None
    total = home + draw + away
    picked = (home if side == "Home" else away) / total
    drawn = draw / total
    lost = (away if side == "Home" else home) / total
    draw_profit = -0.5 if selected_line < 0 else (price - 1.0) / 2.0
    return picked * (price - 1.0) + drawn * draw_profit - lost


def build_exact_ev_diagnostic(
    *, result: dict[str, Any], market_odds: dict[str, Any] | None,
    side: str, line: float, entry_odds: float,
) -> dict[str, Any]:
    """Freeze model EV and a market-only shadow baseline for the same quote."""
    diagnostic: dict[str, Any] = {
        "version": CALIBRATION_VERSION,
        "quote_source": "exact_selected_ah",
        "side": side,
        "line": line,
        "entry_odds": entry_odds,
        "model_weight": MODEL_WEIGHT,
        "fit_cutoff_date": FIT_CUTOFF_DATE,
        "decision_use": "SHADOW_ONLY",
        "model_ev": None,
        "market_anchor_ev": None,
        "calibrated_ev": None,
        "status": "MODEL_DISTRIBUTION_MISSING",
    }
    margins = ((result.get("poisson_probs") or {}).get("margin_distribution") or {})
    if margins:
        settlement = settlement_probabilities(margins, side, line)
        diagnostic["model_ev"] = exact_settlement_ev(settlement, entry_odds)
    if diagnostic["model_ev"] is None:
        return diagnostic

    diagnostic["status"] = "MARKET_ANCHOR_UNAVAILABLE"
    h2h = ((market_odds or {}).get("h2h") or {})
    market_probabilities = {
        "home": h2h.get("implied_home"),
        "draw": h2h.get("implied_draw"),
        "away": h2h.get("implied_away"),
    }
    anchor = quarter_ev_from_three_way(side, line, entry_odds, market_probabilities)
    if anchor is None:
        return diagnostic
    diagnostic["market_anchor_ev"] = anchor
    diagnostic["calibrated_ev"] = MODEL_WEIGHT * diagnostic["model_ev"] + (1.0 - MODEL_WEIGHT) * anchor
    diagnostic["status"] = "AVAILABLE"
    return diagnostic
