"""
Point-In-Time (PIT) Synthetic-xG Adapter — Phase 17.

Computes a team's expected-goals means/variance from MATCH-LEVEL xG of matches
that kicked off strictly before a cutoff. This removes the
SYNTHETIC_XG_CUTOFF_UNKNOWN blocker: xG inputs become provably leak-free instead
of being read from a season aggregate with no cutoff.

Source priority (no fake values):
  1. match-level xG (MatchStatistics.home_xg/away_xg) of prior matches → SAFE
  2. (season aggregate WITHOUT cutoff is explicitly REJECTED, never used as PIT)
  3. nothing available → SAFE_UNAVAILABLE (goals fallback is allowed downstream)

Pure read + arithmetic. No DB writes, no LLM, no production market selection.
"""
from __future__ import annotations

import statistics
from datetime import datetime

# Source tags
MATCH_LEVEL_XG_PRIOR_ONLY = "MATCH_LEVEL_XG_PRIOR_ONLY"
SEASON_AGGREGATE_REJECTED_NO_CUTOFF = "SEASON_AGGREGATE_REJECTED_NO_CUTOFF"
NO_XG_SOURCE_AVAILABLE = "NO_XG_SOURCE_AVAILABLE"


def _prior_xg_rows(db, team_name: str, cutoff_at: datetime, match_id: int | None):
    """(match, stats) rows for prior finished matches that carry match-level xG."""
    from backend.models.database import Match, MatchStatistics
    q = (db.query(Match, MatchStatistics)
         .join(MatchStatistics, MatchStatistics.match_id == Match.id)
         .filter(
             (Match.home_team == team_name) | (Match.away_team == team_name),
             Match.match_date < cutoff_at,
             MatchStatistics.home_xg.isnot(None),
             MatchStatistics.away_xg.isnot(None),
         )
         .order_by(Match.match_date.desc()))
    rows = q.all()
    if match_id is not None:
        rows = [(m, s) for (m, s) in rows if m.id != match_id]
    return rows


def build_synthetic_xg_asof(
    db,
    team_name: str,
    cutoff_at: datetime | None,
    match_id: int | None = None,
    min_matches: int = 5,
) -> dict:
    """As-of xG means/variance from match-level xG strictly before cutoff_at.

    Never fabricates xG. Missing/insufficient → SAFE_UNAVAILABLE (goals fallback
    is allowed downstream). Missing cutoff → blocked.
    """
    if cutoff_at is None:
        return {"team_name": team_name, "cutoff_at": None, "pit_safe": True,
                "xg_available": False, "blocked": True,
                "fallback_reason": "CUTOFF_AT_MISSING", "source": NO_XG_SOURCE_AVAILABLE,
                "n_matches": 0}

    rows = _prior_xg_rows(db, team_name, cutoff_at, match_id)
    n = len(rows)
    if n == 0:
        return {"team_name": team_name, "cutoff_at": cutoff_at.isoformat(),
                "pit_safe": True, "xg_available": False,
                "fallback_reason": "NO_PRIOR_XG_HISTORY_BEFORE_CUTOFF",
                "source": NO_XG_SOURCE_AVAILABLE, "n_matches": 0}
    if n < min_matches:
        return {"team_name": team_name, "cutoff_at": cutoff_at.isoformat(),
                "pit_safe": True, "xg_available": False,
                "fallback_reason": "INSUFFICIENT_PRIOR_XG_BEFORE_CUTOFF",
                "source": MATCH_LEVEL_XG_PRIOR_ONLY, "n_matches": n,
                "min_matches": min_matches}

    xg_for, xg_against = [], []
    for m, s in rows:
        if m.home_team == team_name:
            xg_for.append(float(s.home_xg)); xg_against.append(float(s.away_xg))
        else:
            xg_for.append(float(s.away_xg)); xg_against.append(float(s.home_xg))

    return {
        "team_name": team_name,
        "cutoff_at": cutoff_at.isoformat(),
        "source": MATCH_LEVEL_XG_PRIOR_ONLY,
        "pit_safe": True,
        "xg_available": True,
        "n_matches": n,
        "xg_for_mean": round(statistics.mean(xg_for), 4),
        "xg_against_mean": round(statistics.mean(xg_against), 4),
        "xg_for_var": round(statistics.pvariance(xg_for), 4) if n > 1 else 0.0,
        "xg_against_var": round(statistics.pvariance(xg_against), 4) if n > 1 else 0.0,
        "warnings": [],
    }
