"""
WhoScored + FotMob team feature extractor.

Dua jalur berbeda untuk club vs national team:
  Club  → ws_cache JSON (team-level per-game stats, all categories)
  NT    → PlayerStats DB (player-level WhoScored, aggregated per team)

Untuk keduanya, FotMob player percentiles tersedia sebagai quality layer.

Output: dict per sisi (home/away) yang bisa langsung masuk prompt formatter
dan sebagai signal λ-adjustment.

TIDAK ada LLM call, TIDAK ada DB write ke Prediction/best_bet.
"""
from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_WS_CACHE_DIR = Path(__file__).parents[2] / "ws_cache"

# NT leagues yang ada player data WhoScored-nya
_NT_PLAYER_LEAGUES = {
    "FIFA World Cup",
    "UEFA WC Qualifiers",
    "CONCACAF WC Qualifiers",
    "AFC WC Qualifiers",
    "CAF WC Qualifiers",
    "CONMEBOL WC Qualifiers",
    "UEFA Nations League",
    "International Friendlies",
    "Copa America",
    "Africa Cup of Nations",
    "Asian Cup",
}

# Map ESPN league_id → ws_cache file key
_LEAGUE_CACHE_MAP: dict[str, str] = {
    "eng.1": "eng.1",
    "ger.1": "ger.1",
    "esp.1": "esp.1",
    "ita.1": "ita.1",
    "fra.1": "fra.1",
    "eng.2": "eng.2",
    "ger.2": "ger.2",
    "esp.2": "esp.2",
    "ita.2": "ita.2",
    "fra.2": "fra.2",
    "ned.1": "ned.1",
    "por.1": "por.1",
    "idn.1": "idn.1",
    "aut.1": "aut.1",
}


# ── Cache-file loader ─────────────────────────────────────────────────────────

@lru_cache(maxsize=10)
def _load_ws_cache(cache_key: str, season: str) -> list[dict]:
    """
    Load ws_cache JSON for a league+season. Handles two formats:
      A) {root}/whoscored_detailed_*.json → {raw_records: [...]} (processed output)
      B) ws_cache/{key}_{season}.json → flat dict keyed by scope_cat_subf_rate_mode
         each value has 'teams' list with raw metric columns
    """
    # Format A: root-level processed files
    root = _WS_CACHE_DIR.parent
    season_token = season.replace("-", "_") if season else ""
    pattern = (
        f"whoscored_detailed*{season_token}*.json"
        if season_token
        else "whoscored_detailed*.json"
    )
    root_candidates = list(root.glob(pattern))
    for path in root_candidates:
        try:
            data = json.loads(path.read_text())
            if isinstance(data, dict) and "raw_records" in data:
                meta = data.get("meta", {})
                meta_league_id = meta.get("competition_id", "")
                if meta_league_id == cache_key or not cache_key:
                    return data["raw_records"]
        except Exception as e:
            logger.debug(f"[ws-features] root file parse error {path}: {e}")

    # Format B: ws_cache flat dict
    candidates = [
        _WS_CACHE_DIR / f"{cache_key}_{season}.json",
        _WS_CACHE_DIR / f"backtest_{cache_key}_{season}.json",
    ]
    for path in candidates:
        if path.exists():
            try:
                data = json.loads(path.read_text())
                if isinstance(data, dict) and "raw_records" in data:
                    return data["raw_records"]
                if isinstance(data, list):
                    return data
                # Format B: flat dict {scope_cat_subf_rate: {status, teams, ...}}
                if isinstance(data, dict):
                    return _convert_raw_cache_to_records(data)
            except Exception as e:
                logger.warning(f"[ws-features] failed loading {path}: {e}")
    return []


def _convert_raw_cache_to_records(flat: dict) -> list[dict]:
    """
    Convert raw ws_cache flat format (keyed by scope_cat_subf_rate_mode)
    into the same list-of-records format used by whoscored_detailed JSON.
    """
    # Normalised-metric name mapping from raw WhoScored column names
    _NORM: dict[str, str] = {
        "tackleTotalAttempted":   "total_attempted_tackles",
        "tackleWonTotal":         "tackles_total",
        "challengeLost":          "dribbled_past",
        "interceptionAll":        "interceptions_total",
        "foulsCommitted":         "fouls_committed",
        "wasFouled":              "fouled",
        "yellowCard":             "yellow_cards",
        "redCard":                "red_cards",
        "offsideProvoked":        "caught_offside",
        "clearanceTotal":         "clearances_total",
        "blockedScoringAttempt":  "shots_blocked",
        "keeperSaves":            "saves_total",
        "keeperSaveInsideBox":    "saves_penalty_area",
        "keeperSavesOutBox":      "saves_out_box",
        "savedFromSetPiece":      "saves_six_yard_box",
        "totalScoringAtt":        "shots_total",
        "ontargetScoringAtt":     "shotOnTarget",
        "blockedScoringAtt":      "shotBlocked",
        "goals":                  "goals_total",
        "dribble":                "dribbles_successful",
        "totalContest":           "dribbles_total",
        "lostContest":            "dribbles_unsuccessful",
        "dispossessed":           "dispossessed",
        "aerialWon":              "aerial_won",
        "aerialLost":             "aerial_lost",
        "totalAerialDuel":        "aerial_total",
        "totalPass":              "passes_total",
        "accuratePass":           "accurate_short_passes",
        "inaccuratePass":         "inaccurate_short_passes",
        "accurateLongBalls":      "accurate_long_balls",
        "inaccurateLongBalls":    "inaccurate_long_balls",
        "totalKeyPasses":         "key_passes_total",
        "assistTotal":            "assists_total",
    }

    records = []
    for combo_key, entry in flat.items():
        if not isinstance(entry, dict) or entry.get("status") != "OK":
            continue
        scope    = entry.get("scope", "Overall")
        cat      = entry.get("category", "")
        cat_grp  = entry.get("category_group", "")
        subf     = entry.get("subfilter", "default")
        rate     = entry.get("rate_mode", "per_game")
        teams    = entry.get("teams") or []

        for t in teams:
            tname = t.get("teamName") or t.get("name") or ""
            apps  = t.get("apps")
            rating = t.get("rating")

            # Build normalised metrics — only the columns that aren't metadata
            _skip = {
                "name","teamId","teamName","teamRegionName","seasonId","seasonName",
                "tournamentId","isOpta","tournamentRegionId","tournamentRegionCode",
                "tournamentRegionName","regionCode","tournamentName","rating",
                "ranking","apps","minsPlayed",
            }
            metrics_raw: dict = {k: v for k, v in t.items() if k not in _skip and v is not None}
            metrics_norm: dict = {_NORM.get(k, k): v for k, v in metrics_raw.items()}

            # Basic derived metrics
            derived: dict = {}
            atk = metrics_norm.get("total_attempted_tackles")
            won = metrics_norm.get("tackles_total")
            if atk and atk > 0:
                derived["tackle_success_proxy"] = round(won / atk, 3) if won else 0
            aw = metrics_norm.get("aerial_won", 0)
            al = metrics_norm.get("aerial_lost", 0)
            if aw + al > 0:
                derived["aerial_win_rate"] = round(aw / (aw + al), 3)
            drib_ok = metrics_norm.get("dribbles_successful", 0)
            drib_tot = metrics_norm.get("dribbles_total", 0)
            if drib_tot > 0:
                derived["dribble_success_rate"] = round(drib_ok / drib_tot, 3)
            lb_ok = metrics_norm.get("accurate_long_balls", 0)
            lb_bad = metrics_norm.get("inaccurate_long_balls", 0)
            if lb_ok + lb_bad > 0:
                derived["long_ball_accuracy"] = round(lb_ok / (lb_ok + lb_bad), 3)
                derived["long_balls_total"] = lb_ok + lb_bad

            records.append({
                "source":           "whoscored",
                "scraped_at":       entry.get("scraped_at", ""),
                "scope":            scope,
                "category_group":   cat_grp,
                "category":         cat,
                "subfilter":        subf,
                "rate_mode":        rate,
                "team_id":          t.get("teamId"),
                "team_name":        tname,
                "apps":             apps,
                "metrics_raw":      metrics_raw,
                "metrics_normalized": metrics_norm,
                "derived":          derived,
                "rating":           rating,
                "parse_status":     "OK",
            })

    return records


def _get_cache_records(league_id: str, season: str) -> list[dict]:
    """Return ws_cache records for a league, trying multiple key variants."""
    key = _LEAGUE_CACHE_MAP.get(league_id, league_id)
    records = _load_ws_cache(key, season)
    if not records:
        # Try without mapping (raw league_id)
        records = _load_ws_cache(league_id, season)
    return records


# ── Club team feature extractor ───────────────────────────────────────────────

def _extract_club_features(records: list[dict], team_name: str) -> dict[str, dict]:
    """
    Pivot ws_cache records for a specific team into:
      {scope: {metric_key: value}}
    scope = 'Overall' | 'Home' | 'Away'
    Only per_game rate_mode is used for comparability.
    """
    result: dict[str, dict] = {"Overall": {}, "Home": {}, "Away": {}}

    # Fuzzy team name match (lowercase strip)
    _tn = team_name.strip().lower()

    for r in records:
        rtn = (r.get("team_name") or "").strip().lower()
        if rtn != _tn:
            continue
        if r.get("rate_mode") != "per_game":
            continue
        scope = r.get("scope", "Overall")
        if scope not in result:
            continue

        cat = r.get("category", "")
        subf = r.get("subfilter", "default")

        # Flat-merge normalized metrics into scope dict with category prefix
        for k, v in (r.get("metrics_normalized") or {}).items():
            if v is not None:
                result[scope][f"{cat}__{k}"] = v

        # Merge derived metrics
        for k, v in (r.get("derived") or {}).items():
            if v is not None:
                result[scope][f"{cat}__derived__{k}"] = v

        # Top-level rating per category
        if r.get("rating") is not None:
            result[scope][f"{cat}__ws_rating"] = r["rating"]

    return result


def _summarize_club_features(raw: dict[str, dict]) -> dict:
    """
    Compress raw pivot into a clean summary dict for the prompt and λ-adjustment.
    Returns a flat dict with keys meaningful to the prediction pipeline.
    """
    ov = raw.get("Overall", {})
    hm = raw.get("Home", {})
    aw = raw.get("Away", {})

    def g(d: dict, key: str, default=None):
        return d.get(key, default)

    return {
        # Attack
        "shots_pg":           g(ov, "shots__shots_total"),
        "shots_on_tgt_pg":    g(ov, "shots__shotOnTarget"),
        "shots_home_pg":      g(hm, "shots__shots_total"),
        "shots_away_pg":      g(aw, "shots__shots_total"),
        "goals_pg":           g(ov, "goals__goals_total"),
        "goals_home_pg":      g(hm, "goals__goals_total"),
        "goals_away_pg":      g(aw, "goals__goals_total"),
        "dribbles_pg":        g(ov, "dribbles__dribbles_successful"),
        "dribble_succ_rate":  g(ov, "dribbles__derived__dribble_success_rate"),
        "box_shot_rate":      g(ov, "shots__derived__box_shot_rate"),
        "key_passes_pg":      g(ov, "key-passes__key_passes_total"),
        "assists_pg":         g(ov, "assists__assists_total"),
        # Set piece
        "sp_goals_pct":       g(ov, "goals__goalSetPiece"),
        # Open play
        "op_goals_pct":       g(ov, "goals__goalOpenPlay"),
        # Defense
        "tackles_pg":         g(ov, "tackles__tackles_total"),
        "tackle_succ_rate":   g(ov, "tackles__derived__tackle_success_proxy"),
        "tackles_home_pg":    g(hm, "tackles__tackles_total"),
        "tackles_away_pg":    g(aw, "tackles__tackles_total"),
        "interceptions_pg":   g(ov, "interception__interceptions_total"),
        "clearances_pg":      g(ov, "clearances__clearances_total"),
        "blocks_pg":          g(ov, "blocks__shots_blocked"),
        "saves_pg":           g(ov, "saves__saves_total"),
        "dribbled_past_pg":   g(ov, "tackles__dribbled_past"),
        # Aerial
        "aerial_won_pg":      g(ov, "aerial__aerial_won"),
        "aerial_win_rate":    g(ov, "aerial__derived__aerial_win_rate"),
        # Passing
        "passes_pg":          g(ov, "passes__passes_total"),
        "short_pass_acc":     g(ov, "passes__derived__short_pass_accuracy"),
        "long_ball_acc":      g(ov, "passes__derived__long_ball_accuracy"),
        "long_balls_pg":      g(ov, "passes__derived__long_balls_total"),
        # Discipline
        "fouls_pg":           g(ov, "fouls__fouls_committed"),
        "yellow_cards_pg":    g(ov, "cards__yellow_cards"),
        # Possession quality proxy (dispossessed + turnovers)
        "dispossessed_pg":    g(ov, "possession-loss__dispossessed"),
        "poss_loss_pg":       g(ov, "possession-loss__derived__possession_loss_total"),
        # Ratings
        "ws_attack_rating":   g(ov, "shots__ws_rating"),
        "ws_defense_rating":  g(ov, "tackles__ws_rating"),
        "ws_passing_rating":  g(ov, "passes__ws_rating"),
    }


def get_club_team_features(
    team_name: str,
    league_id: str,
    season: str,
) -> Optional[dict]:
    """
    Return summarized WhoScored features for a club team.
    Returns None if no cache data available.
    """
    records = _get_cache_records(league_id, season)
    if not records:
        return None

    raw = _extract_club_features(records, team_name)
    if not any(raw[s] for s in raw):
        # Try case-insensitive partial match
        all_teams = {r.get("team_name", "") for r in records}
        tn_lower = team_name.strip().lower()
        match = next((t for t in all_teams if tn_lower in t.lower() or t.lower() in tn_lower), None)
        if match and match != team_name:
            raw = _extract_club_features(records, match)

    summary = _summarize_club_features(raw)
    non_null = sum(1 for v in summary.values() if v is not None)
    if non_null < 3:
        return None

    return {
        "source": "whoscored_detailed",
        "team": team_name,
        "league": league_id,
        "season": season,
        "features_available": non_null,
        **summary,
    }


# ── NT team feature extractor ─────────────────────────────────────────────────

# Priority order for NT data sources — specific tournament first
_NT_PRIORITY_LEAGUES: list[list[str]] = [
    ["FIFA World Cup"],
    ["UEFA WC Qualifiers", "CONCACAF WC Qualifiers", "AFC WC Qualifiers",
     "CAF WC Qualifiers", "CONMEBOL WC Qualifiers"],
    ["Copa America", "Africa Cup of Nations", "Asian Cup", "UEFA Nations League"],
    ["International Friendlies"],
]


def _query_nt_rows(db, team_name: str, leagues: list[str]):
    """Query PlayerStats for a team in specific leagues."""
    from backend.models.database import PlayerStats
    return db.query(PlayerStats).filter(
        PlayerStats.source == "whoscored",
        PlayerStats.team_name == team_name,
        PlayerStats.league.in_(leagues),
    ).all()


def _fuzzy_nt_name(db, team_name: str, leagues: list[str]) -> Optional[str]:
    """Find closest team name in NT leagues via substring match."""
    from backend.models.database import PlayerStats
    all_teams = db.query(PlayerStats.team_name).filter(
        PlayerStats.source == "whoscored",
        PlayerStats.league.in_(leagues),
    ).distinct().all()
    tn_low = team_name.strip().lower()
    return next(
        (t[0] for t in all_teams if tn_low in t[0].lower() or t[0].lower() in tn_low),
        None
    )


def get_nt_team_features(
    team_name: str,
    db=None,
    preferred_league: str | None = None,
) -> Optional[dict]:
    """
    Aggregate WhoScored player-level stats for a national team.

    Priority: specific tournament (e.g. WC) → qualifiers → continentals → friendlies.
    If preferred_league given, that tier is tried first.
    Returns None if no data found anywhere.
    """
    if db is None:
        from backend.models.database import SessionLocal
        _db = SessionLocal()
        _close = True
    else:
        _db = db
        _close = False

    try:
        from backend.models.database import PlayerStats

        # Build tier list — inject preferred_league as tier-0 if given
        tiers = _NT_PRIORITY_LEAGUES[:]
        if preferred_league:
            tiers = [[preferred_league]] + tiers

        rows: list = []
        source_league: str = ""
        for tier_leagues in tiers:
            rows = _query_nt_rows(_db, team_name, tier_leagues)
            if rows:
                source_league = rows[0].league
                break

        if not rows:
            # Fuzzy match across all NT leagues
            all_nt_leagues = [l for tier in _NT_PRIORITY_LEAGUES for l in tier]
            match_name = _fuzzy_nt_name(_db, team_name, all_nt_leagues)
            if match_name:
                for tier_leagues in _NT_PRIORITY_LEAGUES:
                    rows = _query_nt_rows(_db, match_name, tier_leagues)
                    if rows:
                        source_league = rows[0].league
                        break

        if not rows:
            return None

        # n_team_matches = max appearances of any single player = best proxy for team match count
        # (sum of all player apps would double-count per player)
        n_team_matches = max((r.appearances or 0) for r in rows) if rows else 1
        n_team_matches = max(n_team_matches, 1)  # guard zero

        total_mins = sum(r.minutes or 0 for r in rows)
        total_apps = sum(r.appearances or 0 for r in rows)

        # Stats that exist at team level: sum then divide by match count
        goals   = sum(r.goals or 0 for r in rows)
        assists = sum(r.assists or 0 for r in rows)
        shots   = sum(r.shots_total or 0 for r in rows)

        xg_rows = [r for r in rows if r.xg_total is not None and r.xg_total > 0]
        team_xg_total = sum(r.xg_total for r in xg_rows)
        team_xa_total = sum(r.xa_total or 0 for r in xg_rows)

        # Defensive aggregates (per player per game → weight by appearances)
        tackles_rows  = [r for r in rows if r.tackles_pg is not None]
        intc_rows     = [r for r in rows if r.interceptions_pg is not None]
        aerials_rows  = [r for r in rows if r.aerial_won_pg is not None]
        passes_rows   = [r for r in rows if r.passes_pg is not None]
        kp_rows       = [r for r in rows if r.key_passes_pg is not None]
        pass_acc_rows = [r for r in rows if r.pass_accuracy is not None and (r.appearances or 0) > 0]

        def _weighted_avg(stat_rows, attr: str) -> Optional[float]:
            total_w = sum(r.appearances or 1 for r in stat_rows)
            if not total_w:
                return None
            return sum((getattr(r, attr) or 0) * (r.appearances or 1) for r in stat_rows) / total_w

        team_tackles_pg   = _weighted_avg(tackles_rows, "tackles_pg")
        team_intc_pg      = _weighted_avg(intc_rows, "interceptions_pg")
        team_aerials_pg   = _weighted_avg(aerials_rows, "aerial_won_pg")
        team_passes_pg    = _weighted_avg(passes_rows, "passes_pg")
        team_kp_pg        = _weighted_avg(kp_rows, "key_passes_pg")
        team_pass_acc     = _weighted_avg(pass_acc_rows, "pass_accuracy")

        # Rating: weighted by minutes played
        rating_rows = [r for r in rows if r.avg_rating is not None and (r.minutes or 0) > 0]
        if rating_rows:
            avg_rating = (
                sum(r.avg_rating * (r.minutes or 45) for r in rating_rows)
                / sum(r.minutes or 45 for r in rating_rows)
            )
        else:
            avg_rating = None

        # Key player identification: top players by (goals + assists + xg)
        def _player_score(r):
            return (r.goals or 0) + (r.assists or 0) + (r.xg_total or 0)

        top_players = sorted(rows, key=_player_score, reverse=True)[:5]
        key_players = [
            {
                "name":    p.player_name,
                "pos":     p.position,
                "goals":   p.goals,
                "assists": p.assists,
                "xg":      p.xg_total,
                "rating":  p.avg_rating,
                "apps":    p.appearances,
            }
            for p in top_players
            if _player_score(p) > 0 or (p.avg_rating or 0) > 7.0
        ]

        # If no players qualify by score (data too early), use highest-rated players
        if not key_players:
            top_rated = sorted(
                [r for r in rows if r.avg_rating is not None],
                key=lambda r: r.avg_rating or 0, reverse=True
            )[:4]
            key_players = [
                {
                    "name":    p.player_name,
                    "pos":     p.position,
                    "goals":   p.goals,
                    "assists": p.assists,
                    "xg":      p.xg_total,
                    "rating":  p.avg_rating,
                    "apps":    p.appearances,
                }
                for p in top_rated
            ]

        has_match_data = goals > 0 or shots > 0 or total_mins > 0

        return {
            "source":           "whoscored_nt_players",
            "source_league":    source_league,
            "team":             team_name,
            "player_count":     len(rows),
            "squad_count":      len(rows),   # all registered players
            "total_apps":       total_apps,
            "n_team_matches":   n_team_matches,
            "total_mins":       total_mins,
            "has_match_data":   has_match_data,
            # Per-team-match rates
            "goals_pm":         round(goals / n_team_matches, 3) if has_match_data else None,
            "assists_pm":       round(assists / n_team_matches, 3) if has_match_data else None,
            "shots_pm":         round(shots / n_team_matches, 3) if shots > 0 else None,
            "xg_pm":            round(team_xg_total / n_team_matches, 3) if xg_rows else None,
            "xa_pm":            round(team_xa_total / n_team_matches, 3) if xg_rows else None,
            # Backward-compat aliases
            "goals_pg":         round(goals / n_team_matches, 3) if has_match_data else None,
            "assists_pg":       round(assists / n_team_matches, 3) if has_match_data else None,
            "shots_pg":         round(shots / n_team_matches, 3) if shots > 0 else None,
            "xg_pg":            round(team_xg_total / n_team_matches, 3) if xg_rows else None,
            "xa_pg":            round(team_xa_total / n_team_matches, 3) if xg_rows else None,
            # Weighted avg per-player stats (team-level proxy)
            "tackles_pg":       round(team_tackles_pg, 3) if team_tackles_pg is not None else None,
            "interceptions_pg": round(team_intc_pg, 3) if team_intc_pg is not None else None,
            "aerial_won_pg":    round(team_aerials_pg, 3) if team_aerials_pg is not None else None,
            "passes_pg":        round(team_passes_pg, 1) if team_passes_pg is not None else None,
            "key_passes_pg":    round(team_kp_pg, 3) if team_kp_pg is not None else None,
            "pass_accuracy":    round(team_pass_acc, 1) if team_pass_acc is not None else None,
            # Team quality
            "avg_team_rating":  round(avg_rating, 3) if avg_rating else None,
            "key_players":      key_players,
        }

    finally:
        if _close:
            _db.close()


# ── FotMob quality layer ──────────────────────────────────────────────────────

def get_fotmob_team_quality(team_name: str, db=None) -> Optional[dict]:
    """
    Extract team-level quality signals from FotMob player percentiles.
    Aggregates key percentiles across GK + outfield separately.
    """
    if db is None:
        from backend.models.database import SessionLocal
        _db = SessionLocal()
        _close = True
    else:
        _db = db
        _close = False

    try:
        from backend.models.database import PlayerStats

        rows = _db.query(PlayerStats).filter(
            PlayerStats.source == "fotmob",
            PlayerStats.team_name == team_name,
            PlayerStats.season_stats_json.isnot(None),
        ).all()

        if not rows:
            return None

        gk_rows = [r for r in rows if (r.position or "").upper() in ("G", "GK", "GOALKEEPER")]
        out_rows = [r for r in rows if r not in gk_rows]

        def _avg_percentile(player_rows, stat_key):
            vals = []
            for r in player_rows:
                try:
                    ss = json.loads(r.season_stats_json)
                    entry = ss.get(stat_key, {})
                    pct = entry.get("percentile")
                    if pct is not None:
                        vals.append(float(pct))
                except Exception:
                    pass
            return round(sum(vals) / len(vals), 1) if vals else None

        # Outfield: shooting, defending, attacking
        avg_fg_pct    = _avg_percentile(out_rows, "fg_percentage")
        avg_shot_pct  = _avg_percentile(out_rows, "shots")
        avg_def_pct   = _avg_percentile(out_rows, "tackles_won")
        avg_key_pass  = _avg_percentile(out_rows, "key_passes")
        avg_xg_pct    = _avg_percentile(out_rows, "expected_goals")
        # GK: saves
        avg_save_pct  = _avg_percentile(gk_rows, "save_percentage")
        avg_saves_pct = _avg_percentile(gk_rows, "saves")

        non_null = sum(1 for v in [avg_fg_pct, avg_shot_pct, avg_def_pct, avg_key_pass, avg_xg_pct] if v is not None)
        if non_null == 0:
            return None

        return {
            "source": "fotmob",
            "team": team_name,
            "player_count": len(rows),
            "outfield_count": len(out_rows),
            "gk_count": len(gk_rows),
            # Percentile signals (0-100, higher = better vs league peers)
            "shoot_percentile": avg_fg_pct or avg_shot_pct,
            "defense_percentile": avg_def_pct,
            "playmaking_percentile": avg_key_pass,
            "xg_percentile": avg_xg_pct,
            "gk_save_percentile": avg_save_pct or avg_saves_pct,
        }

    finally:
        if _close:
            _db.close()


# ── H2H extractor ─────────────────────────────────────────────────────────────

def get_h2h_records(home_team: str, away_team: str, db=None, n_last: int = 10,
                    cutoff_at=None) -> list[dict]:
    """Return one canonical, ordered H2H record set for a team pair.

    Exact pair matching is the authoritative fast path.  The fuzzy fallback is
    retained solely for source-name variants, but deliberately does *not* scan
    an arbitrary newest-N global window: old, valid H2H must not disappear as
    the table grows.
    """
    if db is None:
        from backend.models.database import SessionLocal
        _db = SessionLocal()
        _close = True
    else:
        _db = db
        _close = False

    try:
        from backend.models.database import HeadToHead
        from sqlalchemy import or_, and_

        exact_query = _db.query(HeadToHead).filter(
            or_(
                and_(HeadToHead.home_team == home_team, HeadToHead.away_team == away_team),
                and_(HeadToHead.home_team == away_team, HeadToHead.away_team == home_team),
            )
        )
        if cutoff_at is not None:
            # A historical replay cannot infer a date for an undated H2H row.
            exact_query = exact_query.filter(HeadToHead.match_date.is_not(None), HeadToHead.match_date < cutoff_at)
        exact_rows = exact_query.order_by(HeadToHead.match_date.desc()).limit(n_last).all()
        rows = exact_rows

        if not rows:
            # Some providers use a slightly different spelling.  This fallback
            # is intentionally complete rather than a global latest-500 sample.
            from difflib import SequenceMatcher

            def _matches(stored: str | None, requested: str) -> bool:
                """Allow spelling variants, never a match on a shared generic suffix.

                ``Bolton Wanderers`` and ``Wolverhampton Wanderers`` score 0.77
                with a whole-string similarity check.  The only shared token is
                the generic suffix ``Wanderers``, so treating that as an identity
                match injects another club's H2H into both prompt and features.
                A fallback is optional evidence: returning no H2H is safer than
                fabricating a team-pair history.
                """
                import re

                def _tokens(value: str | None) -> set[str]:
                    generic = {
                        "a", "ac", "afc", "as", "cf", "club", "de", "fc",
                        "sc", "the", "town", "united", "city", "wanderers",
                        "rovers", "athletic", "albion", "hotspur",
                    }
                    return {
                        token for token in re.findall(r"[a-z0-9]+", (value or "").lower())
                        if token not in generic
                    }

                stored_text = (stored or "").lower()
                requested_text = requested.lower()
                if stored_text == requested_text:
                    return True
                # Similarity alone may be driven entirely by a suffix such as
                # "United" or "Wanderers".  Demand at least one team-specific
                # token before accepting a fuzzy spelling variant.
                if not (_tokens(stored) & _tokens(requested)):
                    return False
                return SequenceMatcher(None, stored_text, requested_text).ratio() >= 0.70

            candidate_query = _db.query(HeadToHead)
            if cutoff_at is not None:
                candidate_query = candidate_query.filter(HeadToHead.match_date.is_not(None), HeadToHead.match_date < cutoff_at)
            candidates = candidate_query.order_by(HeadToHead.match_date.desc()).all()
            rows = []
            for row in candidates:
                normal = (_matches(row.home_team, home_team)
                          and _matches(row.away_team, away_team))
                reversed_ = (_matches(row.home_team, away_team)
                             and _matches(row.away_team, home_team))
                if normal or reversed_:
                    rows.append(row)
                if len(rows) >= n_last:
                    break

        return [
            {
                "home_team": row.home_team,
                "away_team": row.away_team,
                "match_date": row.match_date,
                "home_score": row.home_score,
                "away_score": row.away_score,
            }
            for row in rows
        ]

    finally:
        if _close:
            _db.close()


def summarise_h2h_records(
    rows: list[dict], home_team: str, away_team: str
) -> Optional[dict]:
    """Build prompt/feature H2H metrics from the selector's exact records."""
    if not rows:
        return None

    home_wins = draws = away_wins = 0
    total_goals = 0
    results_last5 = []

    for row in rows:
        try:
            hs = int(row.get("home_score") or 0)
            as_ = int(row.get("away_score") or 0)
        except (TypeError, ValueError):
            continue
        total_goals += hs + as_

        # Normalise: always track from the requested home-team perspective.
        if row.get("home_team") == home_team:
            if hs > as_:
                home_wins += 1
            elif hs == as_:
                draws += 1
            else:
                away_wins += 1
            results_last5.append(f"{row.get('home_team')} {hs}-{as_} {row.get('away_team')}")
        else:
            if as_ > hs:
                home_wins += 1
            elif hs == as_:
                draws += 1
            else:
                away_wins += 1
            results_last5.append(f"{row.get('away_team')} {as_}-{hs} {row.get('home_team')}")

    n = len(rows)
    if n == 0:
        return None
    return {
        "source": "headtohead",
        "n_matches": n,
        "home_wins": home_wins,
        "draws": draws,
        "away_wins": away_wins,
        "avg_goals": round(total_goals / n, 2),
        "btts_rate": round(sum(
            1 for row in rows
            if (row.get("home_score") or 0) > 0 and (row.get("away_score") or 0) > 0
        ) / n, 2),
        "over25_rate": round(sum(
            1 for row in rows
            if (int(row.get("home_score") or 0) + int(row.get("away_score") or 0)) > 2
        ) / n, 2),
        "last_5": results_last5[:5],
    }


def get_h2h_features(home_team: str, away_team: str, db=None, n_last: int = 10) -> Optional[dict]:
    """Extract last-N H2H features using the canonical pair resolver."""
    return summarise_h2h_records(
        get_h2h_records(home_team, away_team, db=db, n_last=n_last),
        home_team,
        away_team,
    )


# ── Unified entry point ───────────────────────────────────────────────────────

def get_match_ws_features(
    home_team: str,
    away_team: str,
    league: str,
    league_id: str,
    season: str,
    is_nt: bool,
    db=None,
    h2h_records: list[dict] | None = None,
) -> dict:
    """
    Build complete WhoScored/FotMob feature dict for a match.
    Returns:
      home_ws: club features or NT player aggregate
      away_ws: same for away
      home_fm: FotMob quality layer
      away_fm: same for away
      h2h: head-to-head features
    """
    if is_nt:
        # preferred_league = the specific competition (e.g. "FIFA World Cup") for priority sourcing
        home_ws = get_nt_team_features(home_team, db, preferred_league=league)
        away_ws = get_nt_team_features(away_team, db, preferred_league=league)
    else:
        home_ws = get_club_team_features(home_team, league_id, season)
        away_ws = get_club_team_features(away_team, league_id, season)

    home_fm = get_fotmob_team_quality(home_team, db)
    away_fm = get_fotmob_team_quality(away_team, db)
    # PredictionService supplies the same resolved records to market selection
    # and the prompt.  Other callers remain backward-compatible and resolve
    # their own canonical H2H sample here.
    h2h = (
        summarise_h2h_records(h2h_records, home_team, away_team)
        if h2h_records is not None
        else get_h2h_features(home_team, away_team, db)
    )

    return {
        "home_ws": home_ws,
        "away_ws": away_ws,
        "home_fm": home_fm,
        "away_fm": away_fm,
        "h2h": h2h,
        "data_tier": _assess_data_tier(home_ws, away_ws, home_fm, away_fm, h2h),
    }


def _assess_data_tier(home_ws, away_ws, home_fm, away_fm, h2h) -> str:
    """Tier: RICH / PARTIAL / SPARSE based on available data."""
    ws_ok = home_ws is not None and away_ws is not None
    fm_ok = home_fm is not None or away_fm is not None
    h2h_ok = h2h is not None and h2h.get("n_matches", 0) >= 3

    if ws_ok and h2h_ok:
        return "RICH"
    if ws_ok or (fm_ok and h2h_ok):
        return "PARTIAL"
    return "SPARSE"


# ── λ-adjustment signal ───────────────────────────────────────────────────────

def compute_ws_lambda_adjustment(
    home_ws: Optional[dict],
    away_ws: Optional[dict],
    league_avg_shots_pg: float = 14.0,
) -> dict[str, float]:
    """
    Derive multiplicative λ-adjustment factors from WhoScored shots data.

    Factor = (team_shots_pg / league_avg) × (team_goals_pg / league_avg_goals)
    Clipped to [0.6, 1.8] to prevent extreme values.

    For NT (source=whoscored_nt_players), uses goals_pg directly.
    """
    result = {"home_attack_factor": 1.0, "away_attack_factor": 1.0,
              "home_defense_factor": 1.0, "away_defense_factor": 1.0}

    if not home_ws and not away_ws:
        return result

    def _attack_factor(ws: dict) -> float:
        if ws is None:
            return 1.0
        shots = ws.get("shots_pg")
        goals = ws.get("goals_pg")
        if shots:
            raw = shots / league_avg_shots_pg
        elif goals:
            raw = goals / (league_avg_shots_pg * 0.1)  # rough shots→goals ratio
        else:
            return 1.0
        return max(0.6, min(1.8, raw))

    def _defense_factor(ws: dict) -> float:
        """Lower = better defense (concedes fewer). 1.0 = league average."""
        if ws is None:
            return 1.0
        tackles = ws.get("tackles_pg")
        tackle_rate = ws.get("tackle_succ_rate") or ws.get("dribble_succ_rate")
        if tackles and tackle_rate:
            raw = 1.0 / max(0.1, (tackles / 5.0) * (tackle_rate / 0.70))
        else:
            return 1.0
        return max(0.6, min(1.8, raw))

    result["home_attack_factor"] = _attack_factor(home_ws)
    result["away_attack_factor"] = _attack_factor(away_ws)
    result["home_defense_factor"] = _defense_factor(home_ws)
    result["away_defense_factor"] = _defense_factor(away_ws)

    return result
