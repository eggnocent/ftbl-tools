"""Executable-quote contract shared by Best Bet selection and economics.

Model picks are allowed without a bookmaker price.  They are analysis-only;
they must never be silently converted into an EV=0 executable candidate.
"""

from __future__ import annotations

from math import isfinite
from typing import Any


AVAILABLE = "AVAILABLE"
UNAVAILABLE_MISSING_EXACT_QUOTE = "UNAVAILABLE_MISSING_EXACT_QUOTE"
UNAVAILABLE_STALE_QUOTE = "UNAVAILABLE_STALE_QUOTE"
UNAVAILABLE_INVALID_QUOTE = "UNAVAILABLE_INVALID_QUOTE"
UNAVAILABLE_MARKET_IDENTITY_MISMATCH = "UNAVAILABLE_MARKET_IDENTITY_MISMATCH"
POLICY_EXCLUDED = "POLICY_EXCLUDED"


def valid_executable_odds(value: Any) -> bool:
    """A decimal bookmaker quote must be finite and strictly greater than one."""
    try:
        odds = float(value)
    except (TypeError, ValueError):
        return False
    return isfinite(odds) and odds > 1.0


def economics_status(
    *,
    execution_status: Any,
    entry_odds: Any,
    quote_source: Any,
    quote_observed_at: Any,
    quote_stale: bool = False,
    policy_excluded: bool = False,
) -> str:
    """Classify quote actionability without inventing economics.

    Missing price takes precedence over policy so diagnostics retain the real
    data defect.  A policy-excluded market with a valid exact quote remains a
    visible analytical contract but cannot enter Best Bet ranking.
    """
    if entry_odds is None or str(execution_status or "").upper() != "EXECUTABLE":
        return UNAVAILABLE_MISSING_EXACT_QUOTE
    if not valid_executable_odds(entry_odds):
        return UNAVAILABLE_INVALID_QUOTE
    if not isinstance(quote_source, str) or not quote_source.strip() or quote_source == "missing":
        return UNAVAILABLE_MARKET_IDENTITY_MISMATCH
    if not isinstance(quote_observed_at, str) or not quote_observed_at.strip():
        return UNAVAILABLE_MARKET_IDENTITY_MISMATCH
    if quote_stale:
        return UNAVAILABLE_STALE_QUOTE
    if policy_excluded:
        return POLICY_EXCLUDED
    return AVAILABLE


def annotate_market_economics(
    market: dict[str, Any],
    *,
    quote_observed_at: Any,
    quote_stale: bool = False,
    policy_excluded: bool = False,
) -> str:
    """Attach canonical analysis/execution fields to one market result.

    ``edge`` is retained untouched for old UI/parser compatibility.  It is
    explicitly marked display-only whenever no executable economics exists.
    Canonical EV fields use ``None`` for unavailable economics; numeric zero
    is reserved for a real exact quote whose EV is actually zero.
    """
    status = economics_status(
        execution_status=market.get("execution_status"),
        entry_odds=market.get("entry_odds"),
        quote_source=market.get("quote_source"),
        quote_observed_at=quote_observed_at,
        quote_stale=quote_stale,
        policy_excluded=policy_excluded,
    )
    market["quote_observed_at"] = quote_observed_at if isinstance(quote_observed_at, str) else None
    market["economics_status"] = status
    market["analysis_candidate"] = status != AVAILABLE
    market["best_bet_eligible"] = status == AVAILABLE and not bool(market.get("gated"))
    market["display_edge"] = market.get("edge")
    market["display_edge_status"] = "MEASURED" if status == AVAILABLE else "DISPLAY_SENTINEL_ONLY"
    if status != AVAILABLE:
        market["python_expected_return"] = None
        market["python_price_edge"] = None
        market["robust_ev"] = None
        market["market_candidate_id"] = None
    return status
