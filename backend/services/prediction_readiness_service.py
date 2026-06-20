"""Prediction readiness gates derived from graph audit and 1xBet odds state."""

from __future__ import annotations

from typing import Any


_MARKET_REASON_CODES = {
    "1x2": "MARKET_1X2_MISSING",
    "h2h": "MARKET_1X2_MISSING",
    "over_under": "MARKET_OU_MISSING",
    "totals": "MARKET_OU_MISSING",
    "asian_handicap": "MARKET_AH_MISSING",
    "spreads": "MARKET_AH_MISSING",
    "btts": "MARKET_BTTS_MISSING",
    "double_chance": "MARKET_DC_MISSING",
}


def build_prediction_readiness(
    *,
    audit_snapshot: dict[str, Any] | None,
    market_odds: dict[str, Any] | None,
    model_result: dict[str, Any] | None = None,
    persist_requested: bool = False,
    backtest: bool = False,
    required_markets: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Build multi-level readiness without blocking probability calculation."""
    audit = audit_snapshot or {}
    odds = market_odds or {}
    warnings = set(audit.get("warnings") or [])
    reason_codes: list[str] = []

    audit_result = audit.get("graph_audit_result")
    audit_ready = audit.get("ready_for_prediction_data_layer")
    ready_for_probability_model = audit_result in {"PASS", "WARN"} and audit_ready is not False
    if not ready_for_probability_model:
        reason_codes.append("AUDIT_FAIL" if audit_result == "FAIL" else "AUDIT_UNAVAILABLE")

    if "PLAYER_POST_KICKOFF_BLOCKED" in warnings:
        reason_codes.append("PLAYER_POST_KICKOFF_BLOCKED")

    odds_status = _odds_status(audit)
    if odds_status == "NOT_AVAILABLE" or "ODDS_1XBET_MISSING" in warnings:
        reason_codes.append("ODDS_1XBET_MISSING")
    elif odds_status == "STALE" or "ODDS_1XBET_STALE" in warnings:
        reason_codes.append("ODDS_1XBET_STALE")
    elif odds_status == "INVALID":
        reason_codes.append("ODDS_1XBET_INVALID")

    required = required_markets or _required_markets_from_result(model_result)
    available_markets = _available_markets(odds)
    missing_markets = [
        market for market in required
        if market not in available_markets
    ]
    if not any(code.startswith("ODDS_1XBET_") for code in reason_codes):
        for market in missing_markets:
            reason_codes.append(_MARKET_REASON_CODES.get(market, f"MARKET_{market.upper()}_MISSING"))

    ready_for_market_selection = (
        ready_for_probability_model
        and not any(code.startswith("ODDS_1XBET_") for code in reason_codes)
        and not missing_markets
    )

    model_probability_available = _model_probability_available(model_result)
    if model_result is not None and not model_probability_available:
        reason_codes.append("MODEL_PROBABILITY_MISSING")

    ready_for_value_bet = ready_for_market_selection and model_probability_available

    if not persist_requested or backtest:
        reason_codes.append("DRY_RUN")
        ready_for_persist = False
    else:
        ready_for_persist = ready_for_value_bet
        if not ready_for_persist:
            reason_codes.append("PRODUCTION_DISABLED")

    reason_codes = _dedupe(reason_codes)
    note = None
    if ready_for_probability_model and not ready_for_market_selection:
        note = "Model probability available, market selection unavailable because 1xBet odds missing/stale."

    return {
        "ready_for_probability_model": ready_for_probability_model,
        "ready_for_market_selection": ready_for_market_selection,
        "ready_for_value_bet": ready_for_value_bet,
        "ready_for_persist": ready_for_persist,
        "reason_codes": reason_codes,
        "note": note,
    }


def _odds_status(audit_snapshot: dict[str, Any]) -> str | None:
    details = audit_snapshot.get("details") or {}
    odds = details.get("odds") or {}
    status = odds.get("status")
    if status:
        return str(status)
    warnings = set(audit_snapshot.get("warnings") or [])
    if "ODDS_1XBET_MISSING" in warnings:
        return "NOT_AVAILABLE"
    if "ODDS_1XBET_STALE" in warnings:
        return "STALE"
    return None


def _required_markets_from_result(model_result: dict[str, Any] | None) -> tuple[str, ...]:
    if not model_result:
        return ("1x2",)
    predictions = model_result.get("predictions")
    if isinstance(predictions, dict):
        keys = tuple(k for k in predictions if k in _MARKET_REASON_CODES)
        if keys:
            return keys
    direct_keys = tuple(
        key for key in ("1x2", "over_under", "asian_handicap", "btts", "double_chance")
        if isinstance(model_result.get(key), dict) and model_result.get(key)
    )
    if direct_keys:
        return direct_keys
    return ("1x2",)


def _available_markets(market_odds: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    key_aliases = {
        "h2h": "1x2",
        "1x2": "1x2",
        "totals": "over_under",
        "over_under": "over_under",
        "spreads": "asian_handicap",
        "asian_handicap": "asian_handicap",
        "btts": "btts",
        "double_chance": "double_chance",
    }
    for key, alias in key_aliases.items():
        value = market_odds.get(key)
        if isinstance(value, dict) and value:
            out.add(alias)
    return out


def _model_probability_available(model_result: dict[str, Any] | None) -> bool:
    if model_result is None:
        return True
    if model_result.get("poisson_probs"):
        return True
    predictions = model_result.get("predictions")
    if isinstance(predictions, dict) and predictions:
        one_x_two = predictions.get("1x2") or {}
        if any(key in one_x_two for key in ("home_prob", "draw_prob", "away_prob", "prediction_value")):
            return True
    return any(key in model_result for key in ("1x2", "over_under", "btts", "asian_handicap"))


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out
