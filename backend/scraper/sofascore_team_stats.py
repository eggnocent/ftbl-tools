"""
Sofascore Team Statistics scraper.

Mengambil statistik komprehensif tim per season dari Sofascore API:
possession, shots, big chances, passes, defensive stats, clean sheets, xG, dll.

Flow:
  1. Auto-discover season aktif via /unique-tournament/{tid}/seasons
  2. Ambil daftar tim via /unique-tournament/{tid}/season/{sid}/teams
  3. Fetch stats per tim via /team/{tid}/unique-tournament/{tid}/season/{sid}/statistics/overall
"""

import asyncio
import logging
from difflib import SequenceMatcher

logger = logging.getLogger(__name__)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _fuzzy(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


def _div(total, mp, decimals: int = 2):
    """Bagi total season dengan jumlah match. Return None jika tidak valid."""
    if total is None or not mp:
        return None
    try:
        return round(float(total) / float(mp), decimals)
    except (TypeError, ValueError):
        return None


def _pct(numerator, denominator, decimals: int = 1):
    """Hitung persentase. Return None jika tidak valid."""
    if not numerator or not denominator:
        return None
    try:
        return round(float(numerator) / float(denominator) * 100, decimals)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _f(val, decimals: int = 2):
    """Safe float convert."""
    if val is None:
        return None
    try:
        return round(float(val), decimals)
    except (TypeError, ValueError):
        return None


# ─── Async core ───────────────────────────────────────────────────────────────

async def _scrape_async(tournament_id: int) -> list[dict]:
    """
    Scrape semua team stats untuk satu liga (season terbaru).
    Return list of dict per tim — termasuk 'sofascore_team_name' dan 'sofascore_team_id'.
    """
    from playwright.async_api import async_playwright
    from backend.scraper.sofascore import _make_browser_context, _api_get

    results = []

    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            # 1. Cari season aktif
            import re
            season_id = None
            season_name = None

            # Cara 1a: ambil dari event terbaru
            events_data = await _api_get(context, f"/unique-tournament/{tournament_id}/events/last/0")
            if events_data:
                events = events_data.get("events", [])
                if events:
                    s = events[0].get("season", {})
                    if s.get("id"):
                        season_id   = s["id"]
                        season_name = s.get("name", str(season_id))
                        logger.info(f"[SofaStats] Tournament {tournament_id} → season (from last event): {season_name} (id={season_id})")

            # Cara 1b: ambil dari event berikutnya (liga yang sedang berjalan, last/ = 404)
            if not season_id:
                events_data = await _api_get(context, f"/unique-tournament/{tournament_id}/events/next/0")
                if events_data:
                    events = events_data.get("events", [])
                    if events:
                        s = events[0].get("season", {})
                        if s.get("id"):
                            season_id   = s["id"]
                            season_name = s.get("name", str(season_id))
                            logger.info(f"[SofaStats] Tournament {tournament_id} → season (from next event): {season_name} (id={season_id})")

            # Cara 2: fallback ke /seasons, pilih season terbaru berdasarkan tahun
            if not season_id:
                seasons_data = await _api_get(context, f"/unique-tournament/{tournament_id}/seasons")
                if not seasons_data or not seasons_data.get("seasons"):
                    logger.error(f"[SofaStats] Tidak dapat seasons untuk tournament {tournament_id}")
                    return []
                seasons = seasons_data["seasons"]

                def _season_year(s: dict) -> tuple:
                    """Parse tahun mulai season dari nama untuk sorting. Return (year, id) untuk tiebreak."""
                    name = s.get("name", "")
                    # Format "YY/YY" seperti "25/26", "69/70"
                    m = re.search(r"\b(\d{2})/(\d{2})\b", name)
                    if m:
                        y = int(m.group(1))
                        year = (2000 + y) if y <= 50 else (1900 + y)
                        return (year, s["id"])
                    # Format "YYYY" seperti "2026", "2025"
                    m = re.search(r"\b(20\d{2}|19\d{2})\b", name)
                    if m:
                        return (int(m.group(1)), s["id"])
                    return (0, s["id"])

                season = max(seasons, key=_season_year)
                season_id   = season["id"]
                season_name = season.get("name", str(season_id))
                logger.info(f"[SofaStats] Tournament {tournament_id} → season (fallback): {season_name} (id={season_id})")

            # 2. Daftar tim dalam liga ini
            teams_data = await _api_get(context, f"/unique-tournament/{tournament_id}/season/{season_id}/teams")
            if not teams_data:
                logger.error("[SofaStats] Tidak dapat daftar tim")
                return []

            teams = teams_data.get("teams", [])
            logger.info(f"[SofaStats] {len(teams)} tim ditemukan")

            # 3. Stats per tim
            for team in teams:
                team_id   = team.get("id")
                team_name = team.get("name", "")
                if not team_id:
                    continue

                stats_data = await _api_get(
                    context,
                    f"/team/{team_id}/unique-tournament/{tournament_id}/season/{season_id}/statistics/overall"
                )
                if not stats_data:
                    logger.warning(f"[SofaStats] Skip {team_name} — tidak ada stats")
                    continue

                s  = stats_data.get("statistics", {})
                mp = max(int(s.get("matches") or 0), 1)

                entry = {
                    "sofascore_team_id":   team_id,
                    "sofascore_team_name": team_name,
                    "season_name":         season_name,

                    # ─ Basic counts ─
                    "matches_played":         mp,
                    "goals_for":              s.get("goalsScored"),
                    "goals_against":          s.get("goalsConceded"),
                    "avg_goals_for":          _div(s.get("goalsScored"),   mp),
                    "avg_goals_against":      _div(s.get("goalsConceded"), mp),

                    # ─ Ringkasan ─
                    "sc_avg_rating":          _f(s.get("avgRating")),
                    "sc_assists_pm":          _div(s.get("assists"), mp),

                    # ─ Serangan ─
                    "avg_possession":         _f(s.get("averageBallPossession")),
                    "avg_shots":              _div(s.get("shots"),         mp),
                    "avg_shots_on_target":    _div(s.get("shotsOnTarget"), mp),
                    "avg_corners":            _div(s.get("corners"),       mp),
                    "big_chances_created_pm": _div(s.get("bigChancesCreated"), mp),
                    "big_chances_missed_pm":  _div(s.get("bigChancesMissed"),  mp),
                    "dribbles_pm":            _div(s.get("successfulDribbles"), mp),
                    "sc_big_chances_pm":      _div(s.get("bigChances"),         mp),
                    "sc_shots_off_target_pm": _div(s.get("shotsOffTarget"),     mp),
                    "sc_blocked_shots_pm":    _div(s.get("blockedScoringAttempt"), mp),
                    "sc_free_kicks_pm":       _div(s.get("freeKicks"),          mp),
                    "sc_hit_woodwork":        s.get("hitWoodwork"),
                    "sc_fast_breaks":         s.get("fastBreaks"),
                    "sc_fast_break_goals":    s.get("fastBreakGoals"),
                    "sc_penalty_goals":       s.get("penaltyGoals"),
                    "sc_penalties_taken":     s.get("penaltiesTaken"),
                    "sc_free_kick_goals":     s.get("freeKickGoals"),
                    "sc_free_kick_shots":     s.get("freeKickShots"),
                    "sc_goals_inside_box":    s.get("goalsFromInsideTheBox"),
                    "sc_shots_inside_box":    s.get("shotsFromInsideTheBox"),
                    "sc_goals_outside_box":   s.get("goalsFromOutsideTheBox"),
                    "sc_shots_outside_box":   s.get("shotsFromOutsideTheBox"),
                    "sc_left_foot_goals":     s.get("leftFootGoals"),
                    "sc_right_foot_goals":    s.get("rightFootGoals"),
                    "sc_headed_goals":        s.get("headedGoals"),

                    # ─ Umpan ─
                    "accurate_passes_pm":     _div(s.get("accuratePasses"), mp),
                    "accurate_passes_pct":    _f(s.get("accuratePassesPercentage")),
                    "key_passes_pm":          None,  # not available in this endpoint
                    "sc_own_half_passes_pm":  _div(s.get("accurateOwnHalfPasses"),        mp),
                    "sc_own_half_passes_pct": _f(s.get("accurateOwnHalfPassesPercentage")),
                    "sc_opp_half_passes_pm":  _div(s.get("accurateOppositionHalfPasses"), mp),
                    "sc_opp_half_passes_pct": _f(s.get("accurateOppositionHalfPassesPercentage")),
                    "sc_long_balls_pm":       _div(s.get("accurateLongBalls"), mp),
                    "sc_long_balls_pct":      _f(s.get("accurateLongBallsPercentage")),
                    "sc_crosses_pm":          _div(s.get("accurateCrosses"),   mp),
                    "sc_crosses_pct":         _f(s.get("accurateCrossesPercentage")),

                    # ─ Pertahanan ─
                    "tackles_pm":             _div(s.get("tackles"),       mp),
                    "interceptions_pm":       _div(s.get("interceptions"), mp),
                    "clearances_pm":          _div(s.get("clearances"),    mp),
                    "fouls_pm":               _div(s.get("fouls"),         mp),
                    "clean_sheets":           s.get("cleanSheets"),
                    "clean_sheet_pct":        _pct(s.get("cleanSheets"), mp),
                    "sc_saves_pm":            _div(s.get("saves"),         mp),
                    "sc_ball_recovery_pm":    _div(s.get("ballRecovery"),  mp),
                    "sc_errors_leading_to_shot": s.get("errorsLeadingToShot"),
                    "sc_errors_leading_to_goal": s.get("errorsLeadingToGoal"),
                    "sc_penalties_committed":    s.get("penaltiesCommited"),
                    "sc_penalty_goals_conceded": s.get("penaltyGoalsConceded"),
                    "sc_clearances_off_line":    s.get("clearancesOffLine"),
                    "sc_last_man_tackles":       s.get("lastManTackles"),

                    # ─ Disiplin ─
                    "avg_yellow_cards":       _div(s.get("yellowCards"),   mp),
                    "avg_red_cards":          _div(s.get("redCards"),      mp),

                    # ─ Duel & lainnya ─
                    "sc_duels_won_pm":        _div(s.get("duelsWon"),        mp),
                    "sc_duels_won_pct":       _f(s.get("duelsWonPercentage")),
                    "sc_ground_duels_won_pm": _div(s.get("groundDuelsWon"),  mp),
                    "sc_ground_duels_won_pct":_f(s.get("groundDuelsWonPercentage")),
                    "sc_aerial_duels_won_pm": _div(s.get("aerialDuelsWon"),  mp),
                    "sc_aerial_duels_won_pct":_f(s.get("aerialDuelsWonPercentage")),
                    "sc_possession_lost_pm":  _div(s.get("possessionLost"), mp),
                    "sc_throw_ins_pm":        _div(s.get("throwIns"),        mp),
                    "sc_goal_kicks_pm":       _div(s.get("goalKicks"),       mp),
                    "sc_offsides_pm":         _div(s.get("offsides"),        mp),

                    # ─ xG tidak tersedia ─
                    "sc_xg_per_match":        None,
                    "sc_xga_per_match":       None,
                }

                results.append(entry)
                logger.info(
                    f"[SofaStats] ✓ {team_name} ({mp}mp): "
                    f"poss={s.get('averageBallPossession')}% "
                    f"shots={_div(s.get('shots'), mp)} "
                    f"bigChance={_div(s.get('bigChances'), mp)} "
                    f"rating={s.get('avgRating')}"
                )

        finally:
            await browser.close()

    return results


# ─── Public API ───────────────────────────────────────────────────────────────

def scrape_league_team_stats(league_name: str) -> list[dict]:
    """
    Sync wrapper. Return list of dict per tim.
    Caller bertanggung jawab untuk fuzzy-match ke TeamStats di DB.
    """
    from backend.scraper.sofascore import LEAGUES
    tid = LEAGUES.get(league_name)
    if not tid:
        logger.error(f"[SofaStats] League '{league_name}' tidak ada di Sofascore LEAGUES")
        return []
    logger.info(f"[SofaStats] Mulai scrape {league_name} (tournament_id={tid})")
    return asyncio.run(_scrape_async(tid))
