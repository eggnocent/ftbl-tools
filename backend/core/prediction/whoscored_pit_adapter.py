"""
WhoScored PIT Adapter — Phase 30.

Derives team-level stats from WhoScored PlayerStats rows.  Returns a
SAFE status only when the data comes from a completed prior season whose
end date is strictly before the cutoff.

PIT safety rules:
  - PlayerStats has no per-appearance match date, so we cannot apply a strict
    game-level cutoff.  Season-boundary cutoff is used instead:
      - A season string is deemed "complete before cutoff" when the canonical
        season end date is < cutoff_at.
      - Current / in-progress seasons → UNSAFE (partial season aggregate is
        not PIT-safe).
  - A season with an unknown end date → UNSAFE.
  - Insufficient sample (< min_matches appearances) → SAFE_UNAVAILABLE.
  - No WhoScored data for the team → SAFE_UNAVAILABLE.

Stats derivable from WhoScored PlayerStats (player-level → team sum):
  shots_for_pm:    sum(shots_pg × appearances) / total_appearances
  goals_for_pm:    sum(goals × 1) / total_appearances  (already per-match in goals col)
  Note: shots_pg is shots per game played, goals is total; appearances = games played.
  Summed across starting XI.

This adapter is shadow-only and produces no DB writes.
"""
from __future__ import annotations

from datetime import datetime, date

# Canonical season end dates (last day the season can have a completed match).
# "YYYY-YYYY" → European split seasons; "YYYY" → calendar year.
# NT sentinel "NT" → never expires (multi-year pool).
_SPLIT_SEASON_END_MONTH = 6   # June — European seasons end by June
_SPLIT_SEASON_END_DAY   = 30


def _season_end_date(season: str | None) -> date | None:
    """Return the (approximate) last day a season could have a match. None = unknown."""
    if not season or season in ("NT", "NT_PIT"):
        return None  # NT is multi-year, no single end date
    if "-" in season:
        # e.g. "2024-2025" → end June 2025
        parts = season.split("-")
        if len(parts) == 2:
            try:
                end_year = int(parts[1])
                return date(end_year, _SPLIT_SEASON_END_MONTH, _SPLIT_SEASON_END_DAY)
            except ValueError:
                return None
    else:
        # Calendar year e.g. "2025" → end Dec 31
        try:
            return date(int(season), 12, 31)
        except ValueError:
            return None
    return None


def _is_season_complete_before(season: str | None, cutoff_at: datetime) -> bool:
    """True iff the season definitively ended before cutoff_at."""
    end = _season_end_date(season)
    if end is None:
        return False
    return end < cutoff_at.date()


def _derive_team_stats(rows) -> dict:
    """Aggregate player-level WhoScored rows to team-level stats."""
    total_apps = 0
    total_shots = 0.0
    total_goals = 0.0
    total_minutes = 0.0
    for r in rows:
        apps = r.appearances or 0
        if apps == 0:
            continue
        shots_pg = r.shots_pg or 0.0
        goals    = r.goals or 0.0
        minutes  = r.minutes or 0.0
        total_apps    += apps
        total_shots   += float(shots_pg) * apps
        total_goals   += float(goals)
        total_minutes += float(minutes)
    n_matches = total_apps  # approximation: total player-appearances / 11 ≈ n_matches
    # For team-level per-match we normalise differently: use per-player-match stats
    return {
        "total_player_apps":    total_apps,
        "total_goals_sum":      round(total_goals, 3),
        "total_shots_sum":      round(total_shots, 3),
        "goals_for_pm_proxy":   round(total_goals / max(total_apps, 1), 4),
        "shots_for_pm_proxy":   round(total_shots / max(total_apps, 1), 4),
    }


def build_whoscored_team_stats_asof(
    db,
    match_id: int,
    team_name: str,
    cutoff_at: datetime,
    league: str | None = None,
    min_player_apps: int = 30,  # minimum total player-appearances to trust the pool
    min_matches: int = 3,       # minimum implied team matches (total_apps / 11 ≥ min_matches)
) -> dict:
    """
    Team stats derived from WhoScored PlayerStats strictly before cutoff_at.

    Uses season-boundary PIT (not game-level): only completed prior seasons.

    Returns a provenance dict with status SAFE | SAFE_UNAVAILABLE | UNSAFE.
    Never raises — errors are returned as UNSAFE with reason.
    """
    from backend.models.database import PlayerStats

    def _result(status: str, reason: str | None = None, **kwargs) -> dict:
        base = {
            "team_name":         team_name,
            "cutoff_at":         cutoff_at.isoformat(),
            "source":            "WHOSCORED_PIT",
            "status":            status,
            "target_match_excluded": True,  # season-level data; match exclusion irrelevant
            "stats": {
                "goals_for_per_match":    None,
                "goals_against_per_match": None,
                "shots_per_match":        None,
                "shots_against_per_match": None,
                "xg_per_match":           None,
                "xga_per_match":          None,
                "possession":             None,
            },
            "sample_size":      0,
            "reason":           reason,
        }
        base.update(kwargs)
        return base

    try:
        q = db.query(PlayerStats).filter(PlayerStats.source == "whoscored",
                                          PlayerStats.team_name == team_name)
        if league:
            q = q.filter(PlayerStats.league == league)
        all_rows = q.all()
    except Exception as exc:  # noqa: BLE001
        return _result("UNSAFE", f"QUERY_ERROR:{exc}")

    if not all_rows:
        return _result("SAFE_UNAVAILABLE", "NO_WHOSCORED_DATA_FOR_TEAM")

    # Group by season; keep only complete seasons before cutoff
    from collections import defaultdict
    by_season: dict[str | None, list] = defaultdict(list)
    for r in all_rows:
        by_season[r.season].append(r)

    safe_seasons = {
        s: rows
        for s, rows in by_season.items()
        if _is_season_complete_before(s, cutoff_at)
    }

    if not safe_seasons:
        # Check if any season exists but is incomplete (UNSAFE) vs no data at all
        has_any = bool(by_season)
        if has_any:
            return _result("SAFE_UNAVAILABLE",
                           "NO_COMPLETED_SEASON_BEFORE_CUTOFF")
        return _result("SAFE_UNAVAILABLE", "NO_WHOSCORED_DATA_FOR_TEAM")

    # Use the most recent complete season
    def _season_sort_key(s):
        if s is None:
            return date(1900, 1, 1)
        end = _season_end_date(s)
        return end if end else date(1900, 1, 1)

    best_season = max(safe_seasons, key=_season_sort_key)
    best_rows   = safe_seasons[best_season]

    derived = _derive_team_stats(best_rows)
    total_apps = derived["total_player_apps"]
    implied_matches = total_apps / 11.0  # rough: 11 players per match

    if total_apps < min_player_apps:
        return _result("SAFE_UNAVAILABLE",
                       "INSUFFICIENT_PLAYER_APPEARANCES",
                       sample_size=total_apps, season_used=best_season)

    if implied_matches < min_matches:
        return _result("SAFE_UNAVAILABLE",
                       "INSUFFICIENT_IMPLIED_TEAM_MATCHES",
                       sample_size=int(implied_matches), season_used=best_season)

    return {
        "team_name":        team_name,
        "cutoff_at":        cutoff_at.isoformat(),
        "source":           "WHOSCORED_PIT",
        "status":           "SAFE",
        "target_match_excluded": True,
        "season_used":      best_season,
        "sample_size":      int(implied_matches),
        "total_player_apps": total_apps,
        "stats": {
            "goals_for_per_match":    derived["goals_for_pm_proxy"],
            "goals_against_per_match": None,   # not derivable from offensive player stats
            "shots_per_match":        derived["shots_for_pm_proxy"],
            "shots_against_per_match": None,   # not derivable from offensive player stats
            "xg_per_match":           None,    # WhoScored does not expose xG at player level
            "xga_per_match":          None,
            "possession":             None,    # not in PlayerStats
        },
        "reason": None,
    }
