import requests
import time
import logging
from datetime import datetime, date, timedelta

logger = logging.getLogger(__name__)

BASE_URL = "https://site.api.espn.com/apis/site/v2/sports/soccer"
STANDINGS_URL = "https://site.api.espn.com/apis/v2/sports/soccer"

# ESPN league slugs
LEAGUES = {
    # England
    "Premier League": "eng.1",
    "FA Cup":         "eng.fa",
    "Carabao Cup":    "eng.league_cup",
    # Spain
    "La Liga":        "esp.1",
    # Italy
    "Serie A":        "ita.1",
    # Germany
    "Bundesliga":     "ger.1",
    # France
    "Ligue 1":        "fra.1",
    # Indonesia
    "Liga 1":         "idn.1",
    "Liga 2":         "idn.2",
    # UEFA Club Competitions
    "Champions League": "uefa.champions",
    "Europa League":    "uefa.europa",
    "Conference League":"uefa.europa.conf",
}

# Kompetisi cup/knockout — tidak punya standings tradisional
CUP_LEAGUES = {
    "FA Cup", "Carabao Cup",
    "Champions League", "Europa League", "Conference League",
}

# Pengelompokan per negara (untuk UI)
LEAGUES_BY_COUNTRY = {
    "England":   ["Premier League", "FA Cup", "Carabao Cup"],
    "Spain":     ["La Liga"],
    "Italy":     ["Serie A"],
    "Germany":   ["Bundesliga"],
    "France":    ["Ligue 1"],
    "Indonesia": ["Liga 1", "Liga 2"],
    "UEFA":      ["Champions League", "Europa League", "Conference League"],
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

REQUEST_DELAY = 0.5


def _get(url: str, params: dict | None = None) -> dict | None:
    try:
        resp = requests.get(url, headers=HEADERS, params=params, timeout=10)
        resp.raise_for_status()
        time.sleep(REQUEST_DELAY)
        return resp.json()
    except requests.RequestException as e:
        logger.error(f"ESPN request failed [{url}]: {e}")
        return None


# ─── Fixtures ─────────────────────────────────────────────────────────────────

def scrape_fixtures(league_name: str, days_ahead: int = 14) -> list[dict]:
    """
    Ambil upcoming fixtures dari ESPN untuk satu liga.
    """
    slug = LEAGUES.get(league_name)
    if not slug:
        logger.error(f"League '{league_name}' tidak ditemukan")
        return []

    today = date.today()
    end = today + timedelta(days=days_ahead)
    date_range = f"{today.strftime('%Y%m%d')}-{end.strftime('%Y%m%d')}"

    data = _get(f"{BASE_URL}/{slug}/scoreboard", params={"dates": date_range})
    if not data:
        return []

    results = []
    for event in data.get("events", []):
        parsed = _parse_event(event, league_name)
        if parsed:
            results.append(parsed)

    logger.info(f"ESPN: {len(results)} fixtures dari {league_name}")
    return results


def scrape_past_results(league_name: str, days_back: int = 30) -> list[dict]:
    """
    Ambil hasil pertandingan yang sudah selesai.
    """
    slug = LEAGUES.get(league_name)
    if not slug:
        return []

    today = date.today()
    start = today - timedelta(days=days_back)
    date_range = f"{start.strftime('%Y%m%d')}-{today.strftime('%Y%m%d')}"

    data = _get(f"{BASE_URL}/{slug}/scoreboard", params={"dates": date_range})
    if not data:
        return []

    results = []
    for event in data.get("events", []):
        parsed = _parse_event(event, league_name)
        if parsed and parsed["status"] == "finished":
            results.append(parsed)

    logger.info(f"ESPN: {len(results)} past results dari {league_name}")
    return results


# ─── Standings ────────────────────────────────────────────────────────────────

def scrape_standings(league_name: str) -> list[dict]:
    """
    Ambil klasemen liga dari ESPN.
    """
    slug = LEAGUES.get(league_name)
    if not slug:
        return []

    data = _get(f"{STANDINGS_URL}/{slug}/standings")
    if not data:
        return []

    entries = (
        data.get("children", [{}])[0]
        .get("standings", {})
        .get("entries", [])
    )

    results = []
    for entry in entries:
        team = entry.get("team", {})
        stats = {s["name"]: s.get("value") for s in entry.get("stats", [])}

        results.append({
            "league": league_name,
            "league_id": slug,
            "season": _current_season(league_name),
            "team_name": team.get("displayName", ""),
            "espn_team_id": team.get("id"),
            "position": int(stats.get("rank") or 0),
            "matches_played": int(stats.get("gamesPlayed") or 0),
            "wins": int(stats.get("wins") or 0),
            "draws": int(stats.get("ties") or 0),
            "losses": int(stats.get("losses") or 0),
            "goals_for": int(stats.get("pointsFor") or 0),
            "goals_against": int(stats.get("pointsAgainst") or 0),
            "goal_difference": int(stats.get("pointDifferential") or 0),
            "points": int(stats.get("points") or 0),
        })

    logger.info(f"ESPN: {len(results)} standings dari {league_name}")
    return results


# ─── Team Recent Form ──────────────────────────────────────────────────────────

def scrape_team_recent(league_name: str, team_name: str, days_back: int = 60) -> list[dict]:
    """
    Ambil hasil terbaru tim tertentu dari ESPN.
    """
    past = scrape_past_results(league_name, days_back=days_back)
    return [
        m for m in past
        if m["home_team"] == team_name or m["away_team"] == team_name
    ]


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _parse_event(event: dict, league_name: str) -> dict | None:
    comp = event.get("competitions", [{}])[0]
    competitors = comp.get("competitors", [])

    home = next((t for t in competitors if t.get("homeAway") == "home"), None)
    away = next((t for t in competitors if t.get("homeAway") == "away"), None)

    if not home or not away:
        return None

    home_name = home.get("team", {}).get("displayName", "")
    away_name = away.get("team", {}).get("displayName", "")

    if not home_name or not away_name:
        return None

    date_str = event.get("date", "")
    match_date = _parse_iso(date_str)

    status_state = comp.get("status", {}).get("type", {}).get("state", "")
    status = "finished" if status_state == "post" else "scheduled"

    home_score = None
    away_score = None
    if status == "finished":
        try:
            home_score = int(home.get("score", 0))
            away_score = int(away.get("score", 0))
        except (ValueError, TypeError):
            pass

    return {
        "espn_id": str(event.get("id", "")),
        "home_team": home_name,
        "away_team": away_name,
        "home_team_espn_id": home.get("team", {}).get("id"),
        "away_team_espn_id": away.get("team", {}).get("id"),
        "match_date": match_date,
        "league": league_name,
        "league_id": LEAGUES.get(league_name, ""),
        "season": _current_season(league_name),
        "status": status,
        "home_score": home_score,
        "away_score": away_score,
    }


def _parse_iso(date_str: str) -> datetime | None:
    if not date_str:
        return None
    try:
        return datetime.fromisoformat(date_str.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _current_season(league_name: str = "") -> str:
    now = datetime.utcnow()
    # Liga Indonesia pakai kalender tahun, bukan split musim Eropa
    if league_name in ("Liga 1", "Liga 2"):
        return str(now.year)
    if now.month >= 7:
        return f"{now.year}-{now.year + 1}"
    return f"{now.year - 1}-{now.year}"
