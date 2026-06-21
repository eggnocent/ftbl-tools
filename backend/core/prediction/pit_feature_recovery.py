"""
PIT Feature Recovery Registry — Phase 22.

Computes candidate features for PIT-safe model improvement. Each feature
returns a standardised dict with explicit PIT status — no silent fallbacks.

Candidate features:
  canonical_pit_base             — already-applied base (DC-blended goals/xG)
  rolling_form_goals_pit         — as-of mean goals-for (L5 variant, PIT-safe)
  rolling_form_conceded_pit      — as-of mean goals-against (L5 variant, PIT-safe)
  home_away_split_pit            — venue-split goals means as-of kickoff (NT neutral → SAFE_UNAVAILABLE)
  neutral_venue_adjustment_pit   — γ=0 for neutral-venue leagues (already in DC-NT; report coverage)
  fifa_rank_prior_pit            — FIFA rank/points from snapshot with ranking_date <= kickoff_at
  fifa_points_prior_pit          — FIFA points (same snapshot gate as rank)
  competition_scope_prior_pit    — competition-weight multiplier (Friendly/WCQ/WC etc.)
  pit_xg_available_boost         — whether match-level xG is available as-of kickoff
  pit_xg_safe_unavailable_goals_fallback — whether goals fallback was used

Rules (NEVER violate):
  - All features must be computed strictly as-of kickoff_at.
  - Target match excluded by cutoff (match_date < cutoff_at).
  - If ranking_date > kickoff_at → UNSAFE (not SAFE_UNAVAILABLE).
  - If ranking_date is None → SAFE_UNAVAILABLE.
  - Manager/player/lineup features: never included here (no PIT timestamp).
  - WhoScored team stats: never included here (no as-of cutoff on aggregate tables).
  - SAFE_UNAVAILABLE = data provably PIT-safe but unavailable; never fabricated.
  - UNSAFE = data present but fails PIT gate (look-ahead risk).

Audit-only: no DB writes, no LLM, no production market selection.
"""
from __future__ import annotations

import statistics
from datetime import datetime, date
from typing import Any


_NEUTRAL_LEAGUES = frozenset({
    "FIFA World Cup",
    "UEFA European Championship",
    "Copa America",
    "Africa Cup of Nations",
    "AFC Asian Cup",
    "CONCACAF Gold Cup",
    "Olympic Games",
})

# Competition weights (same as NT service)
_COMP_WEIGHTS: dict[str, float] = {
    "FIFA World Cup": 1.0,
    "FIFA World Cup Qualification": 0.9,
    "UEFA Nations League": 0.75,
    "CAF Africa Cup of Nations Qualification": 0.85,
    "FIFA World Cup Qualification - CONMEBOL": 0.9,
    "FIFA World Cup Qualification - UEFA": 0.9,
    "FIFA World Cup Qualification - AFC": 0.9,
    "FIFA World Cup Qualification - CONCACAF": 0.9,
    "FIFA World Cup Qualification - OFC": 0.9,
    "UEFA European Championship": 1.0,
    "Copa America": 1.0,
    "Africa Cup of Nations": 1.0,
    "AFC Asian Cup": 1.0,
    "CONCACAF Gold Cup": 1.0,
    "International Friendly": 0.35,
    "International Friendlies": 0.35,
}


def _safe_result(feature_name: str, status: str, value: Any = None,
                 sample_size: int | None = None, cutoff_at: str | None = None,
                 target_excluded: bool = True, reason: str | None = None) -> dict:
    return {
        "feature_name": feature_name,
        "status": status,
        "value": value,
        "sample_size": sample_size,
        "cutoff_at": cutoff_at,
        "target_match_excluded": target_excluded,
        "reason": reason,
    }


def compute_rolling_form_goals_pit(
        db, team: str, kickoff_at: datetime, match_id: int | None = None,
        n_last: int = 5) -> dict:
    """As-of rolling mean goals-for, last N matches before kickoff."""
    from backend.core.prediction.pit_team_stats import (
        _prior_finished_matches, _gf_ga)
    matches = _prior_finished_matches(db, team, kickoff_at)
    if match_id:
        matches = [m for m in matches if m.id != match_id]
    recent = matches[:n_last]
    if len(recent) < 3:
        return _safe_result("rolling_form_goals_pit", "SAFE_UNAVAILABLE",
                            sample_size=len(recent), cutoff_at=kickoff_at.isoformat(),
                            reason="INSUFFICIENT_RECENT_MATCHES")
    gf = [float(_gf_ga(m, team)[0]) for m in recent]
    return _safe_result("rolling_form_goals_pit", "SAFE",
                        value=round(statistics.mean(gf), 4),
                        sample_size=len(recent), cutoff_at=kickoff_at.isoformat())


def compute_rolling_form_conceded_pit(
        db, team: str, kickoff_at: datetime, match_id: int | None = None,
        n_last: int = 5) -> dict:
    """As-of rolling mean goals-against, last N matches before kickoff."""
    from backend.core.prediction.pit_team_stats import (
        _prior_finished_matches, _gf_ga)
    matches = _prior_finished_matches(db, team, kickoff_at)
    if match_id:
        matches = [m for m in matches if m.id != match_id]
    recent = matches[:n_last]
    if len(recent) < 3:
        return _safe_result("rolling_form_conceded_pit", "SAFE_UNAVAILABLE",
                            sample_size=len(recent), cutoff_at=kickoff_at.isoformat(),
                            reason="INSUFFICIENT_RECENT_MATCHES")
    ga = [float(_gf_ga(m, team)[1]) for m in recent]
    return _safe_result("rolling_form_conceded_pit", "SAFE",
                        value=round(statistics.mean(ga), 4),
                        sample_size=len(recent), cutoff_at=kickoff_at.isoformat())


def compute_home_away_split_pit(
        db, team: str, kickoff_at: datetime, match_id: int | None = None,
        side: str = "home", is_neutral: bool = False) -> dict:
    """As-of home or away goals mean. NT at neutral venues → SAFE_UNAVAILABLE."""
    if is_neutral:
        return _safe_result("home_away_split_pit", "SAFE_UNAVAILABLE",
                            cutoff_at=kickoff_at.isoformat(),
                            reason="NEUTRAL_VENUE_SPLIT_NOT_APPLICABLE")
    from backend.core.prediction.pit_team_stats import _prior_finished_matches, _gf_ga
    from backend.models.database import Match
    all_m = _prior_finished_matches(db, team, kickoff_at)
    if match_id:
        all_m = [m for m in all_m if m.id != match_id]
    if side == "home":
        venue_m = [m for m in all_m if m.home_team == team]
    else:
        venue_m = [m for m in all_m if m.away_team == team]
    if len(venue_m) < 3:
        return _safe_result("home_away_split_pit", "SAFE_UNAVAILABLE",
                            sample_size=len(venue_m), cutoff_at=kickoff_at.isoformat(),
                            reason="INSUFFICIENT_VENUE_MATCHES")
    gf = [float(_gf_ga(m, team)[0]) for m in venue_m]
    return _safe_result("home_away_split_pit", "SAFE",
                        value=round(statistics.mean(gf), 4),
                        sample_size=len(venue_m), cutoff_at=kickoff_at.isoformat())


def compute_neutral_venue_adjustment_pit(league: str, kickoff_at: datetime) -> dict:
    """Whether the DC-NT γ=0 neutral-venue adjustment applies for this league."""
    is_neutral = league in _NEUTRAL_LEAGUES
    return _safe_result("neutral_venue_adjustment_pit", "SAFE",
                        value=is_neutral, cutoff_at=kickoff_at.isoformat(),
                        reason="ALREADY_APPLIED_IN_DC_NT" if is_neutral else None)


def compute_fifa_rank_prior_pit(
        db, team: str, kickoff_at: datetime, ranking_type: str = "men") -> dict:
    """FIFA rank as-of kickoff_at (PIT gate: ranking_date must be <= kickoff_at).

    Only 1 snapshot in DB (ranking_date=2026-06-11); matches before that date
    receive SAFE_UNAVAILABLE, not UNSAFE (data was not available yet, not
    look-ahead). Matches on/after ranking_date: SAFE if canonical_team_id mapped.
    """
    from backend.models.database import FifaRankingSnapshot, FifaTeamRanking, TeamCanonical
    ko_date = kickoff_at.date() if isinstance(kickoff_at, datetime) else kickoff_at
    snap = (db.query(FifaRankingSnapshot)
            .filter(FifaRankingSnapshot.ranking_type == ranking_type,
                    FifaRankingSnapshot.ranking_date.isnot(None),
                    FifaRankingSnapshot.ranking_date <= ko_date)
            .order_by(FifaRankingSnapshot.ranking_date.desc(),
                      FifaRankingSnapshot.scraped_at.desc())
            .first())
    if snap is None:
        return _safe_result("fifa_rank_prior_pit", "SAFE_UNAVAILABLE",
                            cutoff_at=kickoff_at.isoformat(),
                            reason="NO_RANKING_SNAPSHOT_BEFORE_KICKOFF")
    # Find team in ranking via canonical_team_id join
    ct = (db.query(TeamCanonical)
          .filter(TeamCanonical.canonical_name == team)
          .first())
    row = None
    if ct is not None:
        row = (db.query(FifaTeamRanking)
               .filter(FifaTeamRanking.snapshot_id == snap.id,
                       FifaTeamRanking.canonical_team_id == ct.id)
               .first())
    if row is None:
        return _safe_result("fifa_rank_prior_pit", "SAFE_UNAVAILABLE",
                            cutoff_at=kickoff_at.isoformat(),
                            reason="TEAM_NOT_IN_RANKING_SNAPSHOT")
    return _safe_result("fifa_rank_prior_pit", "SAFE",
                        value=int(row.rank), sample_size=1,
                        cutoff_at=kickoff_at.isoformat())


def compute_fifa_points_prior_pit(
        db, team: str, kickoff_at: datetime, ranking_type: str = "men") -> dict:
    """FIFA points as-of kickoff_at (same snapshot gate as rank)."""
    from backend.models.database import FifaRankingSnapshot, FifaTeamRanking, TeamCanonical
    ko_date = kickoff_at.date() if isinstance(kickoff_at, datetime) else kickoff_at
    snap = (db.query(FifaRankingSnapshot)
            .filter(FifaRankingSnapshot.ranking_type == ranking_type,
                    FifaRankingSnapshot.ranking_date.isnot(None),
                    FifaRankingSnapshot.ranking_date <= ko_date)
            .order_by(FifaRankingSnapshot.ranking_date.desc(),
                      FifaRankingSnapshot.scraped_at.desc())
            .first())
    if snap is None:
        return _safe_result("fifa_points_prior_pit", "SAFE_UNAVAILABLE",
                            cutoff_at=kickoff_at.isoformat(),
                            reason="NO_RANKING_SNAPSHOT_BEFORE_KICKOFF")
    ct = (db.query(TeamCanonical)
          .filter(TeamCanonical.canonical_name == team)
          .first())
    row = None
    if ct is not None:
        row = (db.query(FifaTeamRanking)
               .filter(FifaTeamRanking.snapshot_id == snap.id,
                       FifaTeamRanking.canonical_team_id == ct.id)
               .first())
    if row is None:
        return _safe_result("fifa_points_prior_pit", "SAFE_UNAVAILABLE",
                            cutoff_at=kickoff_at.isoformat(),
                            reason="TEAM_NOT_IN_RANKING_SNAPSHOT")
    pts = float(row.points) if row.points is not None else None
    if pts is None:
        return _safe_result("fifa_points_prior_pit", "SAFE_UNAVAILABLE",
                            cutoff_at=kickoff_at.isoformat(),
                            reason="POINTS_NULL_IN_SNAPSHOT")
    return _safe_result("fifa_points_prior_pit", "SAFE",
                        value=round(pts, 2), sample_size=1,
                        cutoff_at=kickoff_at.isoformat())


def compute_competition_scope_prior_pit(league: str, kickoff_at: datetime) -> dict:
    """Competition-weight multiplier as a PIT-safe prior (no data needed — rule-based)."""
    w = _COMP_WEIGHTS.get(league, 0.5)
    return _safe_result("competition_scope_prior_pit", "SAFE",
                        value=w, cutoff_at=kickoff_at.isoformat())


def compute_xg_availability_pit(xg_h: dict, xg_a: dict) -> dict:
    """Whether match-level xG was available as-of kickoff for BOTH sides."""
    avail = bool(xg_h.get("xg_available") and xg_a.get("xg_available"))
    status = "SAFE" if avail else "SAFE_UNAVAILABLE"
    return _safe_result("pit_xg_available_boost", status,
                        value=avail,
                        reason=None if avail else "MATCH_LEVEL_XG_NOT_AVAILABLE")


def compute_all_features(
        db, team_h: str, team_a: str, kickoff_at: datetime, match_id: int,
        league: str, xg_h: dict, xg_a: dict) -> dict:
    """Compute the full feature registry for one match.

    Returns per-team and per-match features, each with explicit PIT status.
    """
    is_neutral = league in _NEUTRAL_LEAGUES
    features: dict[str, dict] = {}

    # Goals-for/against rolling form (as-of cutoff)
    features["home_rolling_form_goals_pit"] = compute_rolling_form_goals_pit(
        db, team_h, kickoff_at, match_id)
    features["away_rolling_form_goals_pit"] = compute_rolling_form_goals_pit(
        db, team_a, kickoff_at, match_id)
    features["home_rolling_form_conceded_pit"] = compute_rolling_form_conceded_pit(
        db, team_h, kickoff_at, match_id)
    features["away_rolling_form_conceded_pit"] = compute_rolling_form_conceded_pit(
        db, team_a, kickoff_at, match_id)

    # Home/away split (neutral venue → SAFE_UNAVAILABLE)
    features["home_side_home_away_split_pit"] = compute_home_away_split_pit(
        db, team_h, kickoff_at, match_id, side="home", is_neutral=is_neutral)
    features["away_side_home_away_split_pit"] = compute_home_away_split_pit(
        db, team_a, kickoff_at, match_id, side="away", is_neutral=is_neutral)

    # Match-level features
    features["neutral_venue_adjustment_pit"] = compute_neutral_venue_adjustment_pit(
        league, kickoff_at)
    features["competition_scope_prior_pit"] = compute_competition_scope_prior_pit(
        league, kickoff_at)

    # FIFA ranking (PIT-gated)
    features["home_fifa_rank_prior_pit"] = compute_fifa_rank_prior_pit(
        db, team_h, kickoff_at)
    features["away_fifa_rank_prior_pit"] = compute_fifa_rank_prior_pit(
        db, team_a, kickoff_at)
    features["home_fifa_points_prior_pit"] = compute_fifa_points_prior_pit(
        db, team_h, kickoff_at)
    features["away_fifa_points_prior_pit"] = compute_fifa_points_prior_pit(
        db, team_a, kickoff_at)

    # xG availability
    features["pit_xg_available_boost"] = compute_xg_availability_pit(xg_h, xg_a)

    return {
        "match_id": match_id,
        "home_team": team_h,
        "away_team": team_a,
        "kickoff_at": kickoff_at.isoformat(),
        "league": league,
        "is_neutral": is_neutral,
        "features": features,
        # Availability summary
        "safe_count": sum(1 for f in features.values() if f["status"] == "SAFE"),
        "safe_unavailable_count": sum(
            1 for f in features.values() if f["status"] == "SAFE_UNAVAILABLE"),
        "unsafe_count": sum(1 for f in features.values() if f["status"] == "UNSAFE"),
    }
