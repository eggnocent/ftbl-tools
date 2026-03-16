"""
FotMob team stats scraper — HTTP only, no Cloudflare blocking.

Provides per-team season stats: xG, xGA, goals, home/away split.
Called from routes._save_team_stats() as replacement for FBref (which is
blocked by Cloudflare in headless environments).

Data source:
  GET https://www.fotmob.com/api/leagues?id={id}&ccode=INT
  → data['table'][0]['data']['table']['xg']   — xG + xGA + played + scores
  → data['table'][0]['data']['table']['all']   — overall played + scores
  → data['table'][0]['data']['table']['home']  — home played + scores
  → data['table'][0]['data']['table']['away']  — away played + scores
"""
import logging
import requests
from datetime import datetime

logger = logging.getLogger(__name__)

_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0"

# ─── FotMob league IDs ────────────────────────────────────────────────────────
# Only leagues confirmed to return xG data via the API.
LEAGUES: dict[str, int] = {
    "Premier League":       47,
    "La Liga":              87,
    "Serie A":              55,
    "Bundesliga":           54,
    "Ligue 1":              53,
    "Championship":         48,
    "League One":           108,
    "League Two":           109,
    "Primeira Liga":        61,
    "Eredivisie":           57,
    "Süper Lig":            71,
    "Scottish Premiership": 64,
    "Champions League":     42,
    "Europa League":        73,
    # Second divisions
    "Serie B":              86,
    "Ligue 2":              110,
    "2. Bundesliga":        146,
    "La Liga 2":            140,
    "Eerste Divisie":       111,
    # Belgian Pro League — xG not confirmed but goals data present
    "Pro League":           40,
    # Hungarian NB I — xG not available but goals data is present
    "Hungarian NB I":       212,
    # Conference League
    "Conference League":    10216,
}


# ─── Public API ───────────────────────────────────────────────────────────────

def scrape_fotmob_team_stats(league_name: str) -> list[dict]:
    """
    Scrape season-level team stats from FotMob for *league_name*.

    Returns a list of dicts with keys matching TeamStats ORM columns.
    Empty list on error or unsupported league.
    """
    league_id = LEAGUES.get(league_name)
    if not league_id:
        logger.debug("FotMob: league '%s' not in LEAGUES dict", league_name)
        return []

    try:
        r = requests.get(
            "https://www.fotmob.com/api/leagues",
            params={"id": league_id, "ccode": "INT"},
            headers={"User-Agent": _UA},
            timeout=15,
        )
        r.raise_for_status()
    except requests.RequestException as exc:
        logger.error("FotMob: request failed for %s: %s", league_name, exc)
        return []

    try:
        data = r.json()
        inner_table = data["table"][0]["data"]["table"]
    except (KeyError, IndexError, TypeError) as exc:
        logger.error("FotMob: unexpected table structure for %s: %s", league_name, exc)
        return []

    season = _get_current_season()

    # ── Build lookup maps per table type ─────────────────────────────────────
    all_map  = _parse_table(inner_table.get("all",  []))  # team_id → row
    home_map = _parse_table(inner_table.get("home", []))
    away_map = _parse_table(inner_table.get("away", []))
    xg_map   = _parse_xg_table(inner_table.get("xg", []))  # team_id → xg row

    all_team_ids = set(all_map) | set(xg_map)

    results: list[dict] = []
    for tid in all_team_ids:
        row     = all_map.get(tid, {})
        home_r  = home_map.get(tid, {})
        away_r  = away_map.get(tid, {})
        xg_row  = xg_map.get(tid, {})

        name = row.get("name") or xg_row.get("name")
        if not name:
            continue

        mp  = row.get("played")
        gf, ga = _parse_scores(row.get("scoresStr", ""))

        xg_total  = xg_row.get("xg")
        xga_total = xg_row.get("xgConceded")
        xg_mp     = xg_row.get("played") or mp  # xg table has its own played count

        # home split
        h_played = home_r.get("played")
        h_gf, h_ga = _parse_scores(home_r.get("scoresStr", ""))

        # away split
        a_played = away_r.get("played")
        a_gf, a_ga = _parse_scores(away_r.get("scoresStr", ""))

        results.append({
            "team_name":         name,
            "league":            league_name,
            "league_id":         str(league_id),
            "season":            season,
            "matches_played":    mp,
            "goals_for":         gf,
            "goals_against":     ga,
            "xg":                round(xg_total, 3) if xg_total is not None else None,
            "xga":               round(xga_total, 3) if xga_total is not None else None,
            "xg_per_match":      _per(xg_total,  xg_mp),
            "xga_per_match":     _per(xga_total, xg_mp),
            "avg_goals_for":     _per(gf,  mp),
            "avg_goals_against": _per(ga,  mp),
            # home split (goals only — FotMob table doesn't split xG by venue)
            "gf_home_pm":        _per(h_gf, h_played),
            "ga_home_pm":        _per(h_ga, h_played),
            "xg_home_pm":        None,
            "xga_home_pm":       None,
            # away split
            "gf_away_pm":        _per(a_gf, a_played),
            "ga_away_pm":        _per(a_ga, a_played),
            "xg_away_pm":        None,
            "xga_away_pm":       None,
        })

    logger.info("FotMob: scraped %d teams for %s", len(results), league_name)
    return results


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _parse_table(rows: list) -> dict[int, dict]:
    """Index table rows by team id."""
    out: dict[int, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        tid = row.get("id") or row.get("teamId")
        if tid is not None:
            out[tid] = row
    return out


def _parse_xg_table(rows: list) -> dict[int, dict]:
    """Index xG table rows by teamId (uses different key from regular table)."""
    out: dict[int, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        tid = row.get("teamId") or row.get("id")
        if tid is not None:
            out[tid] = row
    return out


def _parse_scores(scores_str: str) -> tuple[int | None, int | None]:
    """Parse 'GF-GA' string → (gf, ga). Returns (None, None) on failure."""
    if not scores_str or "-" not in scores_str:
        return None, None
    try:
        parts = scores_str.split("-")
        return int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return None, None


def _per(value, mp, decimals: int = 3) -> float | None:
    """value / mp rounded to decimals, or None if either is falsy."""
    if value is None or not mp:
        return None
    try:
        return round(float(value) / int(mp), decimals)
    except (ZeroDivisionError, TypeError, ValueError):
        return None


def _get_current_season() -> str:
    now = datetime.utcnow()
    if now.month >= 7:
        return f"{now.year}-{now.year + 1}"
    return f"{now.year - 1}-{now.year}"
