"""Empirical uncertainty for the robust-EV shadow selector.

The estimator intentionally uses only already-settled shadow decisions.  It
never reads closing odds or future results while scoring the current match.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import Iterable

from backend.models.database import BestBetDecisionSnapshot


FALLBACK_RADIUS = 0.10
MIN_SPECIFIC = 30
MIN_MARKET = 100
MIN_GLOBAL = 200


@dataclass(frozen=True)
class UncertaintyEstimate:
    radius: float
    source: str
    sample_size: int


def _quantile90(values: list[float]) -> float:
    values = sorted(values)
    return values[max(0, ceil(len(values) * 0.90) - 1)]


def _error_radius(row) -> float | None:
    if row.profit_units is None or row.expected_value is None:
        return None
    payload = row.candidate_payload or {}
    candidate = next(
        (item for item in payload.get("candidates", [])
         if item.get("contract_key") == row.active_contract_key),
        None,
    )
    payouts = ((candidate or {}).get("settlement_contract") or {}).get("profit_by_outcome") or []
    try:
        spread = max(float(value) for value in payouts) - min(float(value) for value in payouts)
        error = abs(float(row.profit_units) - float(row.expected_value))
    except (TypeError, ValueError):
        return None
    if spread <= 0:
        return None
    # Convert realised economic error to the L1 radius consumed by
    # evaluate_contract: penalty = radius/2 * payoff_spread.
    return max(0.0, min(2.0, 2.0 * error / spread))


def estimate_uncertainty(rows: Iterable) -> UncertaintyEstimate:
    values = [radius for row in rows if (radius := _error_radius(row)) is not None]
    if not values:
        return UncertaintyEstimate(FALLBACK_RADIUS, "STATIC_FALLBACK", 0)
    return UncertaintyEstimate(
        radius=max(0.02, min(1.0, _quantile90(values))),
        source="SETTLED_ECONOMIC_Q90",
        sample_size=len(values),
    )


def uncertainty_by_contract(db, contracts: Iterable) -> dict[str, UncertaintyEstimate]:
    """Resolve specific → market → global evidence, then static fallback."""
    contracts = list(contracts)
    rows = db.query(BestBetDecisionSnapshot).filter(
        BestBetDecisionSnapshot.selector_arm.in_(("deepseek", "robust_ev_shadow", "robust_ev_production")),
        BestBetDecisionSnapshot.selection_status.in_(("SHADOW_PICK", "PRODUCTION_PICK")),
        BestBetDecisionSnapshot.settlement_status == "SETTLED",
    ).all()
    usable = [row for row in rows if _error_radius(row) is not None]
    global_estimate = estimate_uncertainty(usable) if len(usable) >= MIN_GLOBAL else UncertaintyEstimate(FALLBACK_RADIUS, "STATIC_FALLBACK", len(usable))
    result: dict[str, UncertaintyEstimate] = {}
    for contract in contracts:
        specific = [row for row in usable if row.active_contract_key == contract.contract_key]
        if len(specific) >= MIN_SPECIFIC:
            result[contract.contract_key] = estimate_uncertainty(specific)
            continue
        market = [row for row in usable if row.active_market == contract.market]
        if len(market) >= MIN_MARKET:
            result[contract.contract_key] = estimate_uncertainty(market)
            continue
        result[contract.contract_key] = global_estimate
    return result
