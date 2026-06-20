"""
Shadow Market Thesis Grouping — Phase 10.5.

Correlated shadow watchlist markets often express the SAME underlying thesis
(e.g. UNDER_2_5 + UNDER_3_5 + BTTS_NO are all "this match stays low-scoring").
Treating them as independent bets double-counts exposure. This module clusters
candidates by deterministic thesis and elects one primary per (thesis, match).

Shadow-only — no DB writes, no LLM, no production market selection. Pure logic.
"""
from __future__ import annotations

# ── Thesis taxonomy (deterministic, auditable, no ML) ─────────────────────────

_LOW_TOTALS  = "LOW_TOTALS_THESIS"
_HIGH_TOTALS = "HIGH_TOTALS_THESIS"
_HOME_DOM    = "HOME_DOMINANCE_THESIS"
_AWAY_DOM    = "AWAY_DOMINANCE_THESIS"
_DRAW_STAB   = "DRAW_STABILITY_THESIS"
_UNGROUPED   = "UNGROUPED"

_EXPOSURE_WARNING = "CORRELATED_MARKETS_DO_NOT_TREAT_AS_INDEPENDENT"

# Exposure warning banner attached to grouped candidates.
_EXPOSURE_BANNER = [
    "CORRELATED_MARKETS",
    "DO_NOT_STACK_AS_INDEPENDENT_BETS",
    "SHADOW_ONLY",
    "UNCALIBRATED",
    "NOT_PRODUCTION",
]

# Direct market → thesis mapping (exact ids).
_DIRECT_THESIS: dict[str, str] = {
    "UNDER_1_5": _LOW_TOTALS,
    "UNDER_2_5": _LOW_TOTALS,
    "UNDER_3_5": _LOW_TOTALS,
    "BTTS_NO":   _LOW_TOTALS,
    "OVER_1_5":  _HIGH_TOTALS,
    "OVER_2_5":  _HIGH_TOTALS,
    "OVER_3_5":  _HIGH_TOTALS,
    "BTTS_YES":  _HIGH_TOTALS,
    "1X2_HOME":  _HOME_DOM,
    "DC_1X":     _HOME_DOM,
    "1X2_AWAY":  _AWAY_DOM,
    "DC_X2":     _AWAY_DOM,
    "1X2_DRAW":  _DRAW_STAB,
}

# Market prior per thesis (tie-break + primary election weight).
_MARKET_PRIOR: dict[str, dict[str, float]] = {
    _LOW_TOTALS: {
        "UNDER_2_5": 1.00, "UNDER_3_5": 0.80, "BTTS_NO": 0.75, "UNDER_1_5": 0.65,
    },
    _HIGH_TOTALS: {
        "OVER_2_5": 1.00, "OVER_3_5": 0.80, "BTTS_YES": 0.75, "OVER_1_5": 0.65,
    },
    _HOME_DOM: {"1X2_HOME": 1.00, "AH_HOME": 0.85, "DC_1X": 0.70},
    _AWAY_DOM: {"1X2_AWAY": 1.00, "AH_AWAY": 0.85, "DC_X2": 0.70},
    _DRAW_STAB: {"1X2_DRAW": 1.00},
}

# Robustness ranking (higher = better).
_ROBUSTNESS_RANK = {"ROBUST": 3, "SENSITIVE": 2, "FRAGILE": 1, None: 0}


def _thesis_for(candidate: dict) -> str:
    """Deterministic thesis id for one market candidate."""
    market = candidate.get("market") or ""
    if market in _DIRECT_THESIS:
        return _DIRECT_THESIS[market]
    # AH proxy markets map by side
    if market.startswith("AH_HOME"):
        return _HOME_DOM
    if market.startswith("AH_AWAY"):
        return _AWAY_DOM
    if market.startswith("DC_12"):
        # 12 (home or away) is not a clean single-side thesis → ungrouped
        return _UNGROUPED
    return _UNGROUPED


def _prior_for(thesis_id: str, market: str) -> float:
    """Market prior within a thesis. Falls back by AH side prefix, else 0.50."""
    priors = _MARKET_PRIOR.get(thesis_id, {})
    if market in priors:
        return priors[market]
    if market.startswith("AH_HOME") and "AH_HOME" in priors:
        return priors["AH_HOME"]
    if market.startswith("AH_AWAY") and "AH_AWAY" in priors:
        return priors["AH_AWAY"]
    return 0.50


def _primary_key(candidate: dict, thesis_id: str) -> tuple:
    """Sort key for primary election (descending = best first).

    Priority: robustness class → quote_bound → score → edge → market prior.
    """
    rb = candidate.get("robustness") or {}
    rclass = rb.get("classification") if rb.get("available") else None
    return (
        _ROBUSTNESS_RANK.get(rclass, 0),
        1 if candidate.get("quote_bound") else 0,
        candidate.get("score") or 0.0,
        candidate.get("edge") or 0.0,
        _prior_for(thesis_id, candidate.get("market") or ""),
    )


def group_shadow_candidates_by_thesis(candidates: list[dict]) -> dict:
    """Cluster shadow watchlist candidates by (match_id, thesis_id).

    Elects one primary per group, labels the rest correlated_secondary, and
    annotates each candidate in-place (returns same dicts, mutated) plus a
    thesis_groups summary. Correlated markets are flagged non-independent.
    """
    # Bucket by (match_id, thesis_id)
    buckets: dict[tuple, list[dict]] = {}
    order: list[tuple] = []
    for c in candidates:
        thesis_id = _thesis_for(c)
        key = (c.get("match_id"), thesis_id)
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(c)

    thesis_groups: list[dict] = []
    for key in order:
        match_id, thesis_id = key
        group = buckets[key]
        # Elect primary (highest sort key)
        ranked = sorted(group, key=lambda c: _primary_key(c, thesis_id), reverse=True)
        primary = ranked[0]
        secondaries = ranked[1:]
        correlated = len(group) > 1 and thesis_id != _UNGROUPED

        sibling_markets = [c.get("market") for c in group]

        # Annotate primary
        primary["thesis_id"]   = thesis_id
        primary["thesis_role"] = "primary" if correlated else "standalone"
        primary["correlated_with"] = [m for m in sibling_markets if m != primary.get("market")]
        primary["exposure_independent"] = not correlated
        if correlated:
            primary["exposure_warning"] = _EXPOSURE_WARNING
            primary["exposure_banner"]  = list(_EXPOSURE_BANNER)

        # Annotate secondaries
        for s in secondaries:
            s["thesis_id"]   = thesis_id
            s["thesis_role"] = "correlated_secondary"
            s["primary_market"] = primary.get("market")
            s["correlated_with"] = [m for m in sibling_markets if m != s.get("market")]
            s["exposure_independent"] = False
            s["exposure_warning"] = _EXPOSURE_WARNING
            s["exposure_banner"]  = list(_EXPOSURE_BANNER)

        thesis_groups.append({
            "thesis_id":           thesis_id,
            "match_id":            match_id,
            "primary_candidate":   primary,
            "secondary_candidates": secondaries,
            "candidate_count":     len(group),
            "correlated":          correlated,
            "exposure_warning":    _EXPOSURE_WARNING if correlated else None,
        })

    return {
        "thesis_groups": thesis_groups,
        "thesis_count":  len(thesis_groups),
        "candidate_count": len(candidates),
    }
