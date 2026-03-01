"""
API-Football via RapidAPI — https://rapidapi.com/api-sports/api/api-football
Free tier: 100 requests/hari.

Dipakai sebagai fallback jika The Odds API quota habis.
Set RAPIDAPI_KEY di file .env sebelum menggunakan.
"""

import os
import logging
import requests
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

BASE_URL = "https://api-football-v1.p.rapidapi.com/v3"

LEAGUE_MAP = {
    "Premier League": 39,
    "La Liga":        140,
    "Serie A":        135,
    "Bundesliga":     78,
    "Ligue 1":        61,
}

SEASON = 2025


def _get_headers() -> dict | None:
    key = os.getenv("RAPIDAPI_KEY", "")
    if not key or key == "your_rapidapi_key_here":
        logger.warning("RAPIDAPI_KEY tidak diset di .env")
        return None
    return {
        "X-RapidAPI-Key":  key,
        "X-RapidAPI-Host": "api-football-v1.p.rapidapi.com",
    }


def _get(endpoint: str, params: dict) -> dict | None:
    headers = _get_headers()
    if not headers:
        return None
    try:
        resp = requests.get(
            f"{BASE_URL}/{endpoint}",
            headers=headers,
            params=params,
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()
    except requests.RequestException as e:
        logger.error(f"API-Football request error [{endpoint}]: {e}")
        return None


def fetch_odds(league: str, next_n: int = 20) -> list[dict]:
    """
    Fetch odds untuk upcoming matches di satu liga.
    Return list of dict per match (format sama dengan odds_api.py).
    """
    league_id = LEAGUE_MAP.get(league)
    if not league_id:
        logger.error(f"League '{league}' tidak ada di API-Football LEAGUE_MAP")
        return []

    data = _get("odds", {
        "league":  league_id,
        "season":  SEASON,
        "next":    next_n,
        "bookmaker": 6,  # Bet365
    })

    if not data or not data.get("response"):
        logger.warning(f"API-Football: tidak ada data odds untuk {league}")
        return []

    results = []
    for item in data["response"]:
        fixture  = item.get("fixture", {})
        teams    = fixture.get("teams", {})
        home_team = teams.get("home", {}).get("name", "")
        away_team = teams.get("away", {}).get("name", "")

        commence_ts = fixture.get("timestamp")
        commence_dt = datetime.fromtimestamp(commence_ts, tz=timezone.utc) if commence_ts else None

        bookmakers_data = []
        for bk in item.get("bookmakers", []):
            bk_name = bk.get("name", "")
            for bet in bk.get("bets", []):
                bet_name = bet.get("name", "")
                values   = {v["value"]: v["odd"] for v in bet.get("values", [])}

                entry = {
                    "bookmaker":      bk_name,
                    "market":         None,
                    "home_odds":      None,
                    "draw_odds":      None,
                    "away_odds":      None,
                    "handicap_line":  None,
                    "over_under_line":None,
                }

                if bet_name == "Match Winner":
                    entry["market"]    = "h2h"
                    entry["home_odds"] = _f(values.get("Home"))
                    entry["draw_odds"] = _f(values.get("Draw"))
                    entry["away_odds"] = _f(values.get("Away"))

                elif bet_name == "Asian Handicap":
                    entry["market"] = "spreads"
                    # Ambil home handicap line
                    for v in bet.get("values", []):
                        if "Home" in v["value"]:
                            try:
                                line = float(v["value"].split()[-1])
                                entry["handicap_line"] = line
                                entry["home_odds"] = _f(v["odd"])
                            except Exception:
                                pass
                        elif "Away" in v["value"]:
                            entry["away_odds"] = _f(v["odd"])

                elif "Over/Under" in bet_name:
                    entry["market"] = "totals"
                    try:
                        line = float(bet_name.split()[-1])
                        entry["over_under_line"] = line
                    except Exception:
                        pass
                    entry["home_odds"] = _f(values.get("Over"))
                    entry["away_odds"] = _f(values.get("Under"))

                if entry["market"]:
                    bookmakers_data.append(entry)

        if bookmakers_data:
            results.append({
                "home_team":     home_team,
                "away_team":     away_team,
                "commence_time": commence_dt,
                "bookmakers":    bookmakers_data,
                "source":        "api_football",
            })

    logger.info(f"API-Football: {len(results)} events dengan odds untuk {league}")
    return results


def _f(val) -> float | None:
    try:
        return float(val)
    except (TypeError, ValueError):
        return None
