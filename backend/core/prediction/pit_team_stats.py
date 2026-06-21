"""
Point-In-Time (PIT) TeamStats Adapter — Phase 16.

Computes team goal means + variance using ONLY matches that kicked off strictly
before a cutoff. This makes the core lambda inputs provably leak-free (no
look-ahead into the match being predicted or any later match).

Pure read + arithmetic. No DB writes, no LLM, no production market selection.
No fake fallback — missing data returns an explicit reason.
"""
from __future__ import annotations

import statistics
from datetime import datetime


def _prior_finished_matches(db, team_name: str, cutoff_at: datetime,
                            league: str | None = None):
    """Finished matches for a team that kicked off strictly before cutoff_at."""
    from backend.models.database import Match
    q = db.query(Match).filter(
        (Match.home_team == team_name) | (Match.away_team == team_name),
        Match.match_date < cutoff_at,
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
    )
    if league:
        q = q.filter(Match.league == league)
    return q.order_by(Match.match_date.desc()).all()


def _gf_ga(match, team_name: str) -> tuple[int, int]:
    """(goals_for, goals_against) for team_name in a finished match."""
    if match.home_team == team_name:
        return match.home_score, match.away_score
    return match.away_score, match.home_score


def build_team_stats_asof(
    db,
    team_name: str,
    cutoff_at: datetime | None,
    match_id: int | None = None,
    scope: str = "overall",
    min_matches: int = 5,
    league: str | None = None,
) -> dict:
    """As-of team goal means/variance from matches strictly before cutoff_at.

    Excludes the target match by construction (cutoff is the target kickoff).
    Returns explicit reasons (never fabricates) when data is missing/insufficient.
    """
    if cutoff_at is None:
        return {"team_name": team_name, "cutoff_at": None, "pit_safe": True,
                "available": False, "reason": "CUTOFF_AT_MISSING",
                "n_matches": 0, "warnings": ["CUTOFF_AT_MISSING"]}

    matches = _prior_finished_matches(db, team_name, cutoff_at, league)
    # Defensive: never include the target match even if a stray row matches.
    if match_id is not None:
        matches = [m for m in matches if m.id != match_id]

    n = len(matches)
    if n == 0:
        return {"team_name": team_name, "cutoff_at": cutoff_at.isoformat(),
                "source": "match_results_before_cutoff", "pit_safe": True,
                "available": False, "reason": "NO_PRIOR_MATCH_HISTORY",
                "n_matches": 0, "warnings": ["NO_PRIOR_MATCH_HISTORY"]}
    if n < min_matches:
        return {"team_name": team_name, "cutoff_at": cutoff_at.isoformat(),
                "source": "match_results_before_cutoff", "pit_safe": True,
                "available": False, "reason": "INSUFFICIENT_PRIOR_MATCHES",
                "n_matches": n, "min_matches": min_matches,
                "warnings": ["INSUFFICIENT_PRIOR_MATCHES"]}

    gf = [float(_gf_ga(m, team_name)[0]) for m in matches]
    ga = [float(_gf_ga(m, team_name)[1]) for m in matches]

    return {
        "team_name": team_name,
        "cutoff_at": cutoff_at.isoformat(),
        "source": "match_results_before_cutoff",
        "scope": scope,
        "pit_safe": True,
        "available": True,
        "n_matches": n,
        "goals_for_mean": round(statistics.mean(gf), 4),
        "goals_against_mean": round(statistics.mean(ga), 4),
        "goals_for_var": round(statistics.pvariance(gf), 4) if n > 1 else 0.0,
        "goals_against_var": round(statistics.pvariance(ga), 4) if n > 1 else 0.0,
        "warnings": [],
    }


def build_team_variance_asof(
    db,
    team_name: str,
    cutoff_at: datetime | None,
    match_id: int | None = None,
    min_matches: int = 10,
    league: str | None = None,
) -> dict:
    """As-of goal variance from prior matches. Insufficient sample is SAFE but
    UNAVAILABLE (the prob engine may fall back to Poisson) — never UNSAFE."""
    if cutoff_at is None:
        return {"team_name": team_name, "cutoff_at": None, "pit_safe": True,
                "variance_available": False, "fallback_reason": "CUTOFF_AT_MISSING",
                "n_matches": 0}

    matches = _prior_finished_matches(db, team_name, cutoff_at, league)
    if match_id is not None:
        matches = [m for m in matches if m.id != match_id]
    n = len(matches)

    if n < min_matches:
        return {
            "team_name": team_name,
            "cutoff_at": cutoff_at.isoformat(),
            "source": "match_results_before_cutoff",
            "pit_safe": True,
            "variance_available": False,
            "fallback_reason": "INSUFFICIENT_PRIOR_MATCHES_FOR_VARIANCE",
            "n_matches": n,
            "min_matches": min_matches,
        }

    gf = [float(_gf_ga(m, team_name)[0]) for m in matches]
    ga = [float(_gf_ga(m, team_name)[1]) for m in matches]
    return {
        "team_name": team_name,
        "cutoff_at": cutoff_at.isoformat(),
        "source": "match_results_before_cutoff",
        "pit_safe": True,
        "variance_available": True,
        "n_matches": n,
        "goals_for_var": round(statistics.pvariance(gf), 4),
        "goals_against_var": round(statistics.pvariance(ga), 4),
    }
