"""
The Odds API scraper — https://the-odds-api.com
Free tier: 500 requests/bulan.

Markets yang diambil:
  h2h     → 1X2 (Home/Draw/Away)
  spreads → Asian/EU Handicap
  totals  → Over/Under

Set ODDS_API_KEY di file .env sebelum menggunakan.
"""

import os
import logging
import requests
from datetime import datetime

logger = logging.getLogger(__name__)

BASE_URL = "https://api.the-odds-api.com/v4"

LEAGUE_MAP = {
    "Premier League": "soccer_epl",
    "La Liga":        "soccer_spain_la_liga",
    "Serie A":        "soccer_italy_serie_a",
    "Bundesliga":     "soccer_germany_bundesliga",
    "Ligue 1":        "soccer_france_ligue_one",
}

# Bookmaker prioritas (EU region)
PRIORITY_BOOKMAKERS = ["bet365", "pinnacle", "unibet", "betway", "williamhill", "1xbet"]


def _get_api_key() -> str | None:
    key = os.getenv("ODDS_API_KEY", "")
    if not key or key == "your_odds_api_key_here":
        logger.warning("ODDS_API_KEY tidak diset di .env")
        return None
    return key


def fetch_odds(league: str) -> list[dict]:
    """
    Fetch pre-match odds untuk satu liga.
    Return list of dict per match dengan struktur:
    {
        "home_team": str,
        "away_team": str,
        "commence_time": datetime,
        "bookmakers": [
            {
                "bookmaker": str,
                "market": "h2h"|"spreads"|"totals",
                "home_odds": float,
                "draw_odds": float | None,
                "away_odds": float | None,
                "handicap_line": float | None,
                "over_under_line": float | None,
            }
        ]
    }
    """
    api_key = _get_api_key()
    if not api_key:
        return []

    sport_key = LEAGUE_MAP.get(league)
    if not sport_key:
        logger.error(f"League '{league}' tidak ada di LEAGUE_MAP odds_api")
        return []

    params = {
        "apiKey":    api_key,
        "regions":   "eu",
        "markets":   "h2h,spreads,totals",
        "oddsFormat":"decimal",
        "dateFormat":"iso",
    }

    try:
        resp = requests.get(
            f"{BASE_URL}/sports/{sport_key}/odds",
            params=params,
            timeout=15,
        )
        # Log sisa quota
        remaining = resp.headers.get("x-requests-remaining", "?")
        used = resp.headers.get("x-requests-used", "?")
        logger.info(f"The Odds API [{league}]: quota used={used}, remaining={remaining}")

        resp.raise_for_status()
        events = resp.json()
    except requests.RequestException as e:
        logger.error(f"The Odds API request error [{league}]: {e}")
        return []

    results = []
    for event in events:
        home_team = event.get("home_team", "")
        away_team = event.get("away_team", "")
        commence  = event.get("commence_time")
        try:
            commence_dt = datetime.fromisoformat(commence.replace("Z", "+00:00"))
        except Exception:
            commence_dt = None

        bookmakers_data = []
        for bk in event.get("bookmakers", []):
            bk_key  = bk.get("key", "")
            bk_name = bk.get("title", bk_key)

            for mkt in bk.get("markets", []):
                mkt_key = mkt.get("key")
                outcomes = {o["name"]: o["price"] for o in mkt.get("outcomes", [])}

                entry = {
                    "bookmaker":      bk_name,
                    "market":         mkt_key,
                    "home_odds":      None,
                    "draw_odds":      None,
                    "away_odds":      None,
                    "handicap_line":  None,
                    "over_under_line":None,
                }

                if mkt_key == "h2h":
                    entry["home_odds"] = outcomes.get(home_team)
                    entry["draw_odds"] = outcomes.get("Draw")
                    entry["away_odds"] = outcomes.get(away_team)

                elif mkt_key == "spreads":
                    # spreads: Over = home team handicap
                    for o in mkt.get("outcomes", []):
                        if o["name"] == home_team:
                            entry["home_odds"]    = o["price"]
                            entry["handicap_line"]= o.get("point")
                        elif o["name"] == away_team:
                            entry["away_odds"] = o["price"]

                elif mkt_key == "totals":
                    for o in mkt.get("outcomes", []):
                        if o["name"] == "Over":
                            entry["home_odds"]        = o["price"]
                            entry["over_under_line"]  = o.get("point")
                        elif o["name"] == "Under":
                            entry["away_odds"] = o["price"]

                bookmakers_data.append(entry)

        results.append({
            "home_team":     home_team,
            "away_team":     away_team,
            "commence_time": commence_dt,
            "bookmakers":    bookmakers_data,
            "source":        "the_odds_api",
        })

    logger.info(f"The Odds API: {len(results)} events untuk {league}")
    return results


def get_consensus_odds(league: str) -> dict:
    """
    Return dict {(home_team, away_team): {market: avg_odds}}.
    Average odds dari semua bookmaker per market.
    """
    events = fetch_odds(league)
    consensus = {}

    for ev in events:
        key = (ev["home_team"], ev["away_team"])
        markets: dict[str, list] = {}

        for bk in ev["bookmakers"]:
            mkt = bk["market"]
            if mkt not in markets:
                markets[mkt] = []
            markets[mkt].append(bk)

        # Average per market
        summary = {}
        for mkt, entries in markets.items():
            home_list = [e["home_odds"] for e in entries if e["home_odds"]]
            draw_list = [e["draw_odds"] for e in entries if e["draw_odds"]]
            away_list = [e["away_odds"] for e in entries if e["away_odds"]]
            line_list = [e.get("handicap_line") or e.get("over_under_line") for e in entries if e.get("handicap_line") or e.get("over_under_line")]

            summary[mkt] = {
                "home_odds": round(sum(home_list)/len(home_list), 3) if home_list else None,
                "draw_odds": round(sum(draw_list)/len(draw_list), 3) if draw_list else None,
                "away_odds": round(sum(away_list)/len(away_list), 3) if away_list else None,
                "line":      round(sum(line_list)/len(line_list), 2) if line_list else None,
                "bookmaker_count": len(entries),
            }
        consensus[key] = summary

    return consensus
