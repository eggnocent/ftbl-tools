"""
Sofascore Team Statistics scraper.

Mengambil statistik komprehensif tim per season dari Sofascore API:
possession, shots, big chances, passes, defensive stats, clean sheets, xG, dll.

Flow:
  1. Auto-discover season aktif via /unique-tournament/{tid}/seasons
  2. Ambil daftar tim via /unique-tournament/{tid}/season/{sid}/teams
  3. Fetch stats per tim via /team/{tid}/unique-tournament/{tid}/season/{sid}/statistics/overall
"""

import logging
import re
from difflib import SequenceMatcher

from backend.scraper.sofascore_http import make_session, api_get, SofascoreChallengeError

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


# ─── Core (curl_cffi, sync) ───────────────────────────────────────────────────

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


def _season_started(session, tournament_id: int, season_id: int) -> bool:
    """True bila season sudah punya ≥1 event finished/in-progress.

    Sinyal 1-call: /season/{sid}/events/last/0 (SEASON-scoped — tournament-level
    events/last bisa 404 di off-season). Musim belum-mulai balikin 0 event
    (mis. Eerste Divisie 26/27 = 0 ev, Romania 26/27 = 11 ev). Dipakai guard
    fallback: cegah pemilihan musim yang belum kickoff (0 tim berstats).
    """
    d = api_get(session, f"/unique-tournament/{tournament_id}/season/{season_id}/events/last/0")
    return bool(d and d.get("events"))


def _pick_newest_started_season(session, tournament_id: int) -> tuple[int | None, str | None]:
    """Season tahun-tertinggi yang SUDAH mulai (via _season_started).

    Last-resort bila TIDAK ADA yang started (semua off / API aneh): newest by
    year — jangan return kosong (lebih baik musim terbaru daripada gagal total).
    """
    d = api_get(session, f"/unique-tournament/{tournament_id}/seasons")
    seasons = (d or {}).get("seasons", [])
    if not seasons:
        return None, None
    for s in sorted(seasons, key=_season_year, reverse=True):
        if _season_started(session, tournament_id, s["id"]):
            return s["id"], s.get("name", str(s["id"]))
    s = max(seasons, key=_season_year)
    return s["id"], s.get("name", str(s["id"]))


def _scrape(tournament_id: int, session, season_id: int | None = None) -> list[dict]:
    """
    Scrape semua team stats untuk satu liga (season terbaru, atau `season_id`
    eksplisit) via curl_cffi.
    Return list of dict per tim — termasuk 'sofascore_team_name' dan 'sofascore_team_id'.
    Raise SofascoreChallengeError jika API nge-flag (caller harus abort batch).

    `season_id`: override auto-detect. Perlu saat close-season gap (musim lama
    kelar, musim baru belum ada event). Override DIHORMATI apa adanya (tak
    di-guard).

    Guard fallback (2026-07): auto-detect Cara 1b/2 bisa memilih musim yg BELUM
    MULAI (0 tim berstats, false-negative "no coverage"; mis. Eerste Divisie
    26/27 kepilih padahal yg dimaksud 25/26). Musim dari Cara 1b (event
    BERIKUTNYA = masa depan) divalidasi via _season_started; bila belum mulai →
    step-back ke musim tahun-tertinggi yang SUDAH mulai. Cara 1a (event TERAKHIR
    = finished) per definisi sudah mulai → tak divalidasi. Musim yg sudah mulai
    tapi TIPIS (mis. Romania 26/27 baru 1-2 game) TETAP diterima (kebijakan
    "pakai musim berjalan"); guard hanya menolak musim 0-game.
    """
    results: list[dict] = []
    season_name = None
    _manual = season_id is not None       # override eksplisit → jangan guard
    _started_ok = _manual                 # True = tak perlu validasi started

    if season_id is not None:
        logger.info(f"[SofaStats] Tournament {tournament_id} → season (override): id={season_id}")

    # Cara 1a: ambil season dari event TERAKHIR (finished → per definisi started)
    if season_id is None:
        events_data = api_get(session, f"/unique-tournament/{tournament_id}/events/last/0")
        if events_data:
            events = events_data.get("events", [])
            if events:
                s = events[0].get("season", {})
                if s.get("id"):
                    season_id   = s["id"]
                    season_name = s.get("name", str(season_id))
                    _started_ok = True
                    logger.info(f"[SofaStats] Tournament {tournament_id} → season (from last event): {season_name} (id={season_id})")

    # Cara 1b: ambil dari event BERIKUTNYA (masa depan → belum tentu started)
    if not season_id:
        events_data = api_get(session, f"/unique-tournament/{tournament_id}/events/next/0")
        if events_data:
            events = events_data.get("events", [])
            if events:
                s = events[0].get("season", {})
                if s.get("id"):
                    season_id   = s["id"]
                    season_name = s.get("name", str(season_id))
                    # _started_ok tetap False → divalidasi guard di bawah
                    logger.info(f"[SofaStats] Tournament {tournament_id} → season (from next event): {season_name} (id={season_id})")

    # Cara 2: fallback started-aware — musim tahun-tertinggi yang SUDAH mulai
    if not season_id:
        season_id, season_name = _pick_newest_started_season(session, tournament_id)
        if not season_id:
            logger.error(f"[SofaStats] Tidak dapat seasons untuk tournament {tournament_id}")
            return []
        _started_ok = True   # _pick_newest_started_season menjamin started (atau last-resort)
        logger.info(f"[SofaStats] Tournament {tournament_id} → season (fallback started-aware): {season_name} (id={season_id})")

    # Guard: musim dari Cara 1b bisa nyasar ke musim belum-kickoff → step-back
    if not _started_ok and not _season_started(session, tournament_id, season_id):
        new_id, new_name = _pick_newest_started_season(session, tournament_id)
        if new_id and new_id != season_id:
            logger.warning(
                f"[SofaStats] Tournament {tournament_id} → season {season_name} "
                f"(id={season_id}) BELUM mulai (0 event) → step-back ke "
                f"{new_name} (id={new_id})"
            )
            season_id, season_name = new_id, new_name

    # 2. Daftar tim dalam liga ini
    teams_data = api_get(session, f"/unique-tournament/{tournament_id}/season/{season_id}/teams")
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

        stats_data = api_get(
            session,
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

    return results


# ─── Public API ───────────────────────────────────────────────────────────────

def scrape_league_team_stats(league_name: str, session=None, season_id: int | None = None) -> list[dict]:
    """
    Scrape team stats satu liga via curl_cffi. Return list of dict per tim.
    Caller bertanggung jawab untuk fuzzy-match ke TeamStats di DB.

    session: bisa di-share antar liga (batch) agar tidak bikin koneksi baru
    tiap liga. Bila None, buat session sendiri.
    season_id: override auto-detect musim Sofascore (lihat docstring `_scrape`).
    Raise SofascoreChallengeError bila API nge-flag — caller HARUS abort batch.
    """
    from backend.scraper.sofascore import LEAGUES
    tid = LEAGUES.get(league_name)
    if not tid:
        logger.error(f"[SofaStats] League '{league_name}' tidak ada di Sofascore LEAGUES")
        return []
    logger.info(f"[SofaStats] Mulai scrape {league_name} (tournament_id={tid})")
    if session is not None:
        return _scrape(tid, session, season_id=season_id)
    with make_session() as own:
        return _scrape(tid, own, season_id=season_id)
