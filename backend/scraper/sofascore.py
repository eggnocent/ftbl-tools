"""
Sofascore scraper via Playwright.
Menggunakan browser context untuk bypass Cloudflare, lalu ambil data dari
api.sofascore.com menggunakan context.request (cookies dibagi dengan browser).
"""

import asyncio
import json
import logging
from datetime import datetime
from difflib import SequenceMatcher

logger = logging.getLogger(__name__)

# Sofascore tournament IDs
LEAGUES = {
    "Premier League": 17,
    "La Liga":        8,
    "Serie A":        23,
    "Bundesliga":     35,
    "Ligue 1":        34,
    "Liga 1":         762,
}
REVERSE_LEAGUES = {v: k for k, v in LEAGUES.items()}

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"
)
API_BASE = "https://api.sofascore.com/api/v1"


# ─── Playwright helpers ────────────────────────────────────────────────────────

async def _make_browser_context(playwright):
    """Launch Firefox dan visit sofascore.com untuk dapat CF clearance cookies."""
    browser = await playwright.firefox.launch(headless=True)
    context = await browser.new_context(
        user_agent=USER_AGENT,
        viewport={"width": 1280, "height": 720},
        locale="en-US",
    )
    page = await context.new_page()
    try:
        await page.goto("https://www.sofascore.com/", wait_until="load", timeout=45000)
    except Exception as e:
        logger.warning(f"Homepage load timeout (non-critical): {e}")
    finally:
        await page.close()
    return browser, context


async def _api_get(context, path: str) -> dict | None:
    """API request via Playwright context.request (CF cookies sudah ada)."""
    url = f"{API_BASE}{path}"
    try:
        resp = await context.request.get(
            url,
            headers={
                "Referer": "https://www.sofascore.com/",
                "Accept": "application/json, text/plain, */*",
                "Origin": "https://www.sofascore.com",
            },
        )
        if resp.status == 200:
            return await resp.json()
        logger.warning(f"Sofascore API {path} → {resp.status}")
    except Exception as e:
        logger.warning(f"Sofascore API request failed [{path}]: {e}")
    return None


def _fuzzy(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


# ─── Event ID Finder ──────────────────────────────────────────────────────────

async def _find_event_id_async(home_team: str, away_team: str, match_date: datetime) -> int | None:
    """Cari Sofascore event ID berdasarkan nama tim + tanggal."""
    from playwright.async_api import async_playwright

    date_str = match_date.strftime("%Y-%m-%d")

    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            data = await _api_get(context, f"/sport/football/scheduled-events/{date_str}")
        finally:
            await browser.close()

    if not data:
        logger.warning(f"[Sofascore] Tidak dapat data scheduled events untuk {date_str}")
        return None

    best_score = 0.0
    best_id = None
    for event in data.get("events", []):
        h = event.get("homeTeam", {}).get("name", "")
        a = event.get("awayTeam", {}).get("name", "")
        score = (_fuzzy(home_team, h) + _fuzzy(away_team, a)) / 2
        if score > best_score:
            best_score = score
            best_id = event.get("id")

    if best_score >= 0.65 and best_id:
        logger.info(f"[Sofascore] Match ditemukan (score={best_score:.2f}): event_id={best_id}")
        return best_id

    logger.warning(
        f"[Sofascore] Match tidak ditemukan untuk {home_team} vs {away_team} "
        f"pada {date_str} (best_score={best_score:.2f})"
    )
    return None


def find_event_id(home_team: str, away_team: str, match_date: datetime) -> int | None:
    """Sync wrapper untuk _find_event_id_async."""
    return asyncio.run(_find_event_id_async(home_team, away_team, match_date))


# ─── Match Data Scraper ────────────────────────────────────────────────────────

async def _scrape_match_data_async(event_id: int) -> dict:
    """
    Scrape lineups, statistics, H2H dari Sofascore via Playwright.
    Returns dict dengan keys: lineups, statistics, h2h.
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            lineups_raw   = await _api_get(context, f"/event/{event_id}/lineups")
            # statistics: coba /0 (period ALL) dulu, fallback tanpa suffix
            stats_raw     = (await _api_get(context, f"/event/{event_id}/statistics/0")
                             or await _api_get(context, f"/event/{event_id}/statistics"))
            # h2h: aggregate summary + match events (events bisa 404 untuk match lama)
            h2h_agg       = await _api_get(context, f"/event/{event_id}/h2h")
            h2h_events    = await _api_get(context, f"/event/{event_id}/h2h/events")
            incidents_raw = await _api_get(context, f"/event/{event_id}/incidents")
        finally:
            await browser.close()

    return {
        "lineups":    _parse_lineups(lineups_raw or {}),
        "statistics": _parse_statistics(stats_raw or {}),
        "h2h":        _parse_h2h(h2h_agg or {}, h2h_events or {}),
        "incidents":  _parse_incidents(incidents_raw or {}),
    }


def scrape_match_data(event_id: int) -> dict:
    """Sync wrapper untuk _scrape_match_data_async."""
    return asyncio.run(_scrape_match_data_async(event_id))


# ─── Data Parsers ──────────────────────────────────────────────────────────────

def _parse_lineups(data: dict) -> dict:
    """Parse lineup response → {home: {formation, starting, missing}, away: {...}}"""
    result = {}
    for side in ("home", "away"):
        side_data = data.get(side, {})
        players = side_data.get("players", [])

        starting = []
        bench = []
        for p in players:
            player = p.get("player", {})
            entry = {
                "name":     player.get("name", ""),
                "position": p.get("position", player.get("position", "")),
                "number":   p.get("shirtNumber"),
            }
            # Rating hanya ada untuk pertandingan yang sudah selesai
            rating = (p.get("statistics") or {}).get("rating")
            if rating:
                entry["rating"] = round(float(rating), 1)

            if p.get("substitute", False):
                bench.append(entry)
            else:
                starting.append(entry)

        missing = []
        for mp in side_data.get("missingPlayers", []):
            player = mp.get("player", {})
            missing.append({
                "name":   player.get("name", ""),
                "type":   mp.get("type", "unknown"),    # injury / suspension / doubt
                "reason": mp.get("participationStatus", ""),
            })

        result[side] = {
            "formation": side_data.get("formation"),
            "starting":  starting,
            "bench":     bench,
            "missing":   missing,
            "manager":   (side_data.get("supportStaff") or [{}])[0].get("name") if side_data.get("supportStaff") else None,
        }
    return result


def _parse_statistics(data: dict) -> dict:
    """Parse statistics response → flat dict {home_possession, away_shots, ...}"""
    stats = {}
    stat_map = {
        "Ball possession":      "possession",
        "Total shots":          "shots",
        "Shots on target":      "shots_on_target",
        "Corner kicks":         "corners",
        "Yellow cards":         "yellow_cards",
        "Red cards":            "red_cards",
        "Expected goals":       "xg",
        "Big chances":          "big_chances",
        "Tackles":              "tackles",
        "Fouls":                "fouls",
        "Total passes":         "passes",
        "Accurate passes (%)":  "pass_accuracy",
    }

    for group in data.get("statistics", []):
        if group.get("period") != "ALL":
            continue
        for g in group.get("groups", []):
            for item in g.get("statisticsItems", []):
                key = stat_map.get(item.get("name", ""))
                if not key:
                    continue
                stats[f"home_{key}"] = _parse_stat_val(item.get("homeValue") or item.get("home"))
                stats[f"away_{key}"] = _parse_stat_val(item.get("awayValue") or item.get("away"))
    return stats


def _parse_h2h(agg_data: dict, events_data: dict) -> dict:
    """
    Parse H2H data:
    - agg_data: dari /h2h → {teamDuel: {homeWins, awayWins, draws}}
    - events_data: dari /h2h/events → {events: [...]} (bisa kosong untuk match lama)
    """
    team_duel = agg_data.get("teamDuel", {})
    result = {
        "home_wins": team_duel.get("homeWins", 0),
        "away_wins": team_duel.get("awayWins", 0),
        "draws":     team_duel.get("draws", 0),
        "events":    [],
    }
    for event in events_data.get("events", [])[:10]:
        home = event.get("homeTeam", {}).get("name", "")
        away = event.get("awayTeam", {}).get("name", "")
        h_score = event.get("homeScore", {}).get("current")
        a_score = event.get("awayScore", {}).get("current")
        ts = event.get("startTimestamp")
        result["events"].append({
            "home_team":   home,
            "away_team":   away,
            "home_score":  h_score,
            "away_score":  a_score,
            "match_date":  datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else None,
            "competition": event.get("tournament", {}).get("name", ""),
        })
    return result


def _parse_incidents(data: dict) -> dict:
    """Parse incidents → goals, red_cards list."""
    goals = []
    reds = []
    for inc in data.get("incidents", []):
        inc_type = inc.get("incidentType", "")
        if inc_type == "goal":
            goals.append({
                "team":   "home" if inc.get("isHome") else "away",
                "player": (inc.get("player") or {}).get("name", ""),
                "minute": inc.get("time"),
            })
        elif inc_type == "card" and inc.get("incidentClass") == "red":
            reds.append({
                "team":   "home" if inc.get("isHome") else "away",
                "player": (inc.get("player") or {}).get("name", ""),
                "minute": inc.get("time"),
            })
    return {"goals": goals, "red_cards": reds}


def _parse_stat_val(val):
    if val is None:
        return None
    try:
        v = str(val).replace("%", "").strip()
        f = float(v)
        return int(f) if f == int(f) else f
    except (ValueError, TypeError):
        return None
