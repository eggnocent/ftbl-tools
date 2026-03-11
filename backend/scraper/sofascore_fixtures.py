"""
Sofascore Fixtures scraper.

Ambil jadwal upcoming + hasil pertandingan dari Sofascore API.
Reuse _make_browser_context + _api_get dari sofascore.py (bypass Cloudflare).

Keunggulan vs ESPN:
- sofascore_event_id langsung tersedia (tidak perlu cari via lineup dulu)
- Lebih banyak liga bisa ditambahkan hanya dengan menambah tournament ID di LEAGUES
"""

import asyncio
import logging
from datetime import datetime, date, timedelta

logger = logging.getLogger(__name__)

# Liga tanpa standings tradisional (format knockout/cup)
CUP_LEAGUES = {
    "FA Cup", "Carabao Cup",
    "Copa del Rey",
    "DFB-Pokal",
    "Coupe de France",
    "KNVB Cup",
    "Taça de Portugal",
    "Turkish Cup",
    "Scottish Cup", "Scottish League Cup",
    "Belgian Cup",
    "Russian Cup", "Greek Cup", "ÖFB Cup", "Swiss Cup", "Croatian Cup",
    "Coppa Italia",
    "Copa do Brasil", "Copa Argentina", "US Open Cup",
    "Emperor's Cup", "Korean FA Cup", "King's Cup",
    "Danish Cup", "Swedish Cup", "Norwegian Cup",
    "Polish Cup", "Czech Cup", "Romanian Cup", "Serbian Cup",
    "UAE League Cup", "Amir Cup", "Hazfi Cup",
    "Chinese FA Cup",
    "Australia Cup",
    "Thai League Cup",
    "Copa Colombia", "Copa Chile", "Copa Uruguay",
    "Egypt Cup", "Throne Cup",
    "Champions League", "Europa League", "Conference League",
}


def _current_season(league_name: str = "") -> str:
    now = datetime.utcnow()
    if league_name in ("Liga 1", "Liga 2"):
        return str(now.year)
    return f"{now.year}-{now.year + 1}" if now.month >= 7 else f"{now.year - 1}-{now.year}"


def _parse_status(event: dict) -> str:
    t = event.get("status", {}).get("type", "")
    if t == "finished":
        return "finished"
    if t == "inprogress":
        return "live"
    return "scheduled"


def _parse_event(event: dict, league_name: str, league_id_str: str) -> dict | None:
    home_name = event.get("homeTeam", {}).get("name", "")
    away_name = event.get("awayTeam", {}).get("name", "")
    if not home_name or not away_name:
        return None

    ts = event.get("startTimestamp")
    match_date = datetime.utcfromtimestamp(ts) if ts else None

    status = _parse_status(event)

    home_score = away_score = None
    if status in ("finished", "live"):
        home_score = event.get("homeScore", {}).get("current")
        away_score = event.get("awayScore", {}).get("current")

    # Season: Sofascore year = start year (misal 2024 → "2024-2025")
    season_year_raw = event.get("season", {}).get("year")
    try:
        season_year = int(season_year_raw) if season_year_raw is not None else None
    except (ValueError, TypeError):
        season_year = None
    if league_name in ("Liga 1", "Liga 2"):
        season = str(season_year) if season_year else _current_season(league_name)
    else:
        season = f"{season_year}-{season_year + 1}" if season_year else _current_season(league_name)

    return {
        # Sofascore event ID disimpan di kolom sofascore_id (key "espn_id" untuk kompatibilitas _upsert_fixtures)
        "espn_id":    str(event.get("id", "")),
        "home_team":  home_name,
        "away_team":  away_name,
        "match_date": match_date,
        "league":     league_name,
        "league_id":  league_id_str,
        "season":     season,
        "status":     status,
        "home_score": home_score,
        "away_score": away_score,
    }


async def _scrape_async(
    league_names: list[str],
    start_date: date,
    end_date: date,
    finished_only: bool = False,
) -> list[dict]:
    """
    Ambil semua events dalam rentang tanggal.
    Satu browser session, loop per tanggal — efisien untuk banyak liga sekaligus.
    """
    from playwright.async_api import async_playwright
    from backend.scraper.sofascore import _make_browser_context, _api_get, LEAGUES

    # Map tournament_id → (league_name, league_id_str)
    target: dict[int, tuple[str, str]] = {
        LEAGUES[ln]: (ln, str(LEAGUES[ln]))
        for ln in league_names
        if ln in LEAGUES
    }
    if not target:
        logger.warning("[SofascoreFixtures] Tidak ada league valid")
        return []

    results: list[dict] = []

    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            current = start_date
            while current <= end_date:
                date_str = current.strftime("%Y-%m-%d")
                data = await _api_get(context, f"/sport/football/scheduled-events/{date_str}")
                if data:
                    day_count = 0
                    for event in data.get("events", []):
                        tid = (
                            event.get("tournament", {})
                            .get("uniqueTournament", {})
                            .get("id")
                        )
                        if tid not in target:
                            continue
                        league_name, league_id_str = target[tid]
                        parsed = _parse_event(event, league_name, league_id_str)
                        if not parsed:
                            continue
                        if finished_only and parsed["status"] != "finished":
                            continue
                        results.append(parsed)
                        day_count += 1
                    if day_count:
                        logger.info(f"[SofascoreFixtures] {date_str}: {day_count} matches")
                else:
                    logger.warning(f"[SofascoreFixtures] No data for {date_str}")

                await asyncio.sleep(0.5)
                current += timedelta(days=1)
        finally:
            await browser.close()

    return results


def scrape_fixtures(league_name: str, days_ahead: int = 14) -> list[dict]:
    """Ambil upcoming fixtures dari Sofascore untuk satu liga."""
    today = date.today()
    results = asyncio.run(_scrape_async([league_name], today, today + timedelta(days=days_ahead)))
    logger.info(f"[SofascoreFixtures] {len(results)} fixtures dari {league_name}")
    return results


def scrape_past_results(league_name: str, days_back: int = 60) -> list[dict]:
    """Ambil hasil pertandingan selesai dari Sofascore untuk satu liga."""
    today = date.today()
    results = asyncio.run(
        _scrape_async(
            [league_name],
            today - timedelta(days=days_back),
            today - timedelta(days=1),
            finished_only=True,
        )
    )
    logger.info(f"[SofascoreFixtures] {len(results)} past results dari {league_name}")
    return results


async def _scrape_standings_async(league_names: list[str]) -> list[dict]:
    """Ambil standings dari Sofascore untuk list liga. Satu browser session."""
    from playwright.async_api import async_playwright
    from backend.scraper.sofascore import _make_browser_context, _api_get, LEAGUES

    results: list[dict] = []

    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            for league_name in league_names:
                tid = LEAGUES.get(league_name)
                if not tid:
                    continue
                # Ambil season aktif
                season_data = await _api_get(context, f"/unique-tournament/{tid}/seasons")
                if not season_data or not season_data.get("seasons"):
                    logger.warning(f"[SofascoreStandings] No seasons for {league_name}")
                    continue
                season = season_data["seasons"][0]
                sid = season["id"]
                season_year_raw = season.get("year")
                try:
                    season_year = int(season_year_raw) if season_year_raw is not None else None
                except (ValueError, TypeError):
                    season_year = None

                data = await _api_get(context, f"/unique-tournament/{tid}/season/{sid}/standings/total")
                if not data:
                    logger.warning(f"[SofascoreStandings] No standings for {league_name}")
                    await asyncio.sleep(0.3)
                    continue

                for group in data.get("standings", []):
                    for row in group.get("rows", []):
                        team = row.get("team", {})
                        results.append({
                            "league":          league_name,
                            "league_id":       str(tid),
                            "season":          f"{season_year}-{season_year + 1}" if season_year and league_name not in ("Liga 1", "Liga 2") else str(season_year or ""),
                            "team_name":       team.get("name", ""),
                            "espn_team_id":    str(team.get("id", "")),
                            "position":        row.get("position", 0),
                            "matches_played":  row.get("matches", 0),
                            "wins":            row.get("wins", 0),
                            "draws":           row.get("draws", 0),
                            "losses":          row.get("losses", 0),
                            "goals_for":       row.get("scoresFor", 0),
                            "goals_against":   row.get("scoresAgainst", 0),
                            "goal_difference": row.get("scoreDiffFormatted", 0),
                            "points":          row.get("points", 0),
                        })

                logger.info(f"[SofascoreStandings] {league_name}: {len([r for r in results if r['league'] == league_name])} teams")
                await asyncio.sleep(0.3)
        finally:
            await browser.close()

    return results


def scrape_standings(league_name: str) -> list[dict]:
    """Ambil standings dari Sofascore untuk satu liga."""
    results = asyncio.run(_scrape_standings_async([league_name]))
    logger.info(f"[SofascoreStandings] {len(results)} rows dari {league_name}")
    return results


def scrape_all_standings(league_names: list[str] | None = None) -> list[dict]:
    """Ambil standings semua liga (atau subset) dalam satu browser session."""
    from backend.scraper.sofascore import LEAGUES
    targets = league_names or [l for l in LEAGUES if l not in CUP_LEAGUES]
    results = asyncio.run(_scrape_standings_async(targets))
    logger.info(f"[SofascoreStandings] Total {len(results)} rows dari {len(targets)} liga")
    return results


def scrape_all(days_ahead: int = 14, days_back: int = 60) -> list[dict]:
    """
    Ambil semua fixtures + past results dari semua liga dalam SATU browser session.
    Lebih efisien untuk scheduler (vs per-league loop yang buka banyak browser).
    """
    from backend.scraper.sofascore import LEAGUES

    today = date.today()
    all_leagues = list(LEAGUES.keys())
    results = asyncio.run(
        _scrape_async(
            all_leagues,
            today - timedelta(days=days_back),
            today + timedelta(days=days_ahead),
        )
    )
    logger.info(f"[SofascoreFixtures] Total {len(results)} matches dari semua liga")
    return results
