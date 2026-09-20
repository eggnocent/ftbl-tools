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

from backend.core.league_seasons import (
    canonical_season_from_name,
    current_season,
)
from domestic_competitions import DOMESTIC_CUP_NAMES
from backend.scraper.sofascore_http import api_get, make_session

logger = logging.getLogger(__name__)

# Liga tanpa standings tradisional (format knockout/cup). Domestic names share
# the same provider-neutral registry as ESPN and prediction.
CUP_LEAGUES = set(DOMESTIC_CUP_NAMES) | {
    "Champions League", "Europa League", "Conference League",
}


def _current_season(league_name: str = "") -> str:
    """Compatibility wrapper around the shared provider-neutral registry."""
    return current_season(league_name)


def _provider_season(league_name: str, provider_season: dict | None) -> str:
    provider_season = provider_season or {}
    label = str(
        provider_season.get("name")
        or provider_season.get("year")
        or ""
    )
    return canonical_season_from_name(league_name, label) or _current_season(league_name)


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
    regulation_home_score = regulation_away_score = None
    result_period_status = "UNKNOWN"
    if status in ("finished", "live"):
        home_scores = event.get("homeScore", {})
        away_scores = event.get("awayScore", {})
        home_score = home_scores.get("current")
        away_score = away_scores.get("current")
        # `normaltime` is the provider's explicit 90-minute score.  Never
        # reinterpret `current` as regulation when a cup continued through ET
        # or penalties.
        if status == "finished":
            regulation_home_score = home_scores.get("normaltime")
            regulation_away_score = away_scores.get("normaltime")
            if regulation_home_score is not None and regulation_away_score is not None:
                if home_scores.get("penalties") is not None or away_scores.get("penalties") is not None:
                    result_period_status = "PENALTIES"
                elif any(
                    scores.get(key) is not None
                    for scores in (home_scores, away_scores)
                    for key in ("extra1", "extra2", "overtime")
                ):
                    result_period_status = "EXTRA_TIME"
                else:
                    result_period_status = "REGULATION_90"

    season = _provider_season(league_name, event.get("season"))
    round_info = event.get("roundInfo") or {}
    stage_info = event.get("stage") or {}
    if isinstance(stage_info, dict):
        stage_name = stage_info.get("name") or stage_info.get("slug")
        stage_id = stage_info.get("id")
    else:
        stage_name = stage_info
        stage_id = None

    return {
        # Sofascore event ID disimpan di kolom sofascore_id (key "espn_id" untuk kompatibilitas _upsert_fixtures)
        "espn_id":    str(event.get("id", "")),
        "provider":   "sofascore",
        "home_team":  home_name,
        "away_team":  away_name,
        "match_date": match_date,
        "league":     league_name,
        "league_id":  league_id_str,
        "season":     season,
        "status":     status,
        "home_score": home_score,
        "away_score": away_score,
        "competition_context": {
            "source": "sofascore_fixture",
            "provider_match_id": str(event.get("id", "")),
            "stage_name": stage_name,
            "stage_id": stage_id,
            "round_name": round_info.get("name") or round_info.get("slug"),
            "round_number": round_info.get("round"),
            "matchday_number": round_info.get("round"),
            "leg_number": (
                event.get("cupMatchInRound") or round_info.get("leg")
                or (2 if event.get("previousLegEventId") else None)
            ),
            "provider_tie_id": event.get("tieId") or event.get("seriesId"),
            "previous_leg_event_id": event.get("previousLegEventId"),
            "twoLegged": event.get("twoLegged"),
            "neutral_site": event.get("neutralGround") if isinstance(event.get("neutralGround"), bool) else None,
            "regulation_home_score": regulation_home_score,
            "regulation_away_score": regulation_away_score,
            "result_period_status": result_period_status,
            "venue_name": (event.get("venue") or {}).get("name"),
            "venue_city": ((event.get("venue") or {}).get("city") or {}).get("name"),
            "venue_country": ((event.get("venue") or {}).get("country") or {}).get("name"),
        },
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


def _scrape_standings_session(session, league_names: list[str]) -> list[dict]:
    """Ambil standings dari Sofascore untuk list liga lewat satu session HTTP.

    Dulu memakai browser Playwright (`_make_browser_context`/`_api_get`); kedua
    helper itu sudah diganti `sofascore_http` (chrome124 impersonation, tanpa
    browser), sehingga fungsi ini sempat ImportError saat dipakai — alasan
    standings 9 liga Tier B tak pernah ter-scrape walau "scraper sudah ada".
    """
    from backend.scraper.sofascore import LEAGUES

    results: list[dict] = []
    for league_name in league_names:
        tid = LEAGUES.get(league_name)
        if not tid:
            continue
        # Ambil season aktif
        season_data = api_get(session, f"/unique-tournament/{tid}/seasons")
        if not season_data or not season_data.get("seasons"):
            logger.warning(f"[SofascoreStandings] No seasons for {league_name}")
            continue
        season = season_data["seasons"][0]
        sid = season["id"]
        season_key = _provider_season(league_name, season)

        data = api_get(session, f"/unique-tournament/{tid}/season/{sid}/standings/total")
        if not data:
            logger.warning(f"[SofascoreStandings] No standings for {league_name}")
            continue

        for group in data.get("standings", []):
            for row in group.get("rows", []):
                team = row.get("team", {})
                results.append({
                    "league":          league_name,
                    "league_id":       str(tid),
                    "season":          season_key,
                    "team_name":       team.get("name", ""),
                    "position":        row.get("position", 0),
                    "matches_played":  row.get("matches", 0),
                    "wins":            row.get("wins", 0),
                    "draws":           row.get("draws", 0),
                    "losses":          row.get("losses", 0),
                    "goals_for":       row.get("scoresFor", 0),
                    "goals_against":   row.get("scoresAgainst", 0),
                    "goal_difference": row.get("scoreDiff", row.get("scoreDiffFormatted", 0)),
                    "points":          row.get("points", 0),
                })

        logger.info(f"[SofascoreStandings] {league_name}: {len([r for r in results if r['league'] == league_name])} teams")
    return results


def scrape_standings(league_name: str) -> list[dict]:
    """Ambil standings dari Sofascore untuk satu liga."""
    session = make_session()
    try:
        results = _scrape_standings_session(session, [league_name])
    finally:
        session.close()
    logger.info(f"[SofascoreStandings] {len(results)} rows dari {league_name}")
    return results


def scrape_all_standings(league_names: list[str] | None = None) -> list[dict]:
    """Ambil standings semua liga (atau subset) dalam satu session HTTP."""
    from backend.scraper.sofascore import LEAGUES
    targets = league_names or [l for l in LEAGUES if l not in CUP_LEAGUES]
    session = make_session()
    try:
        results = _scrape_standings_session(session, targets)
    finally:
        session.close()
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
