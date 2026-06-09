"""
Sofascore National Team Stats Scraper
Menggunakan curl_cffi (TLS impersonation) untuk bypass Cloudflare.

Flow:
1. Search team ID dari nama tim (via /search/teams)
2. Ambil last events untuk temukan tournament + season ID yang relevan
3. Fetch team statistics: /team/{id}/unique-tournament/{tid}/season/{sid}/statistics/overall
4. Simpan ke TeamStats via routes.py helper atau langsung ke DB

Usage:
    from backend.scraper.sofascore_nt_stats import scrape_nt_stats_for_competition
    results = scrape_nt_stats_for_competition("UEFA WC Qualifiers", team_names=["Portugal", "Turkey"])
"""

import logging
import time
from curl_cffi.requests import Session

from backend.scraper.sofascore_http import SofascoreChallengeError

logger = logging.getLogger(__name__)

_API_BASE = "https://api.sofascore.com/api/v1"
_HEADERS = {
    "Referer":    "https://www.sofascore.com/",
    "Accept":     "application/json, text/plain, */*",
    "Origin":     "https://www.sofascore.com",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
}
_REQUEST_DELAY = 0.8   # detik antar request (rate limit)
_TIMEOUT       = 15    # timeout per request

# Keyword untuk mencocokkan nama tournament Sofascore ke competition kita.
# Sofascore memakai nama seperti "World Cup Qual. UEFA", "UEFA Nations League", dll.
_COMPETITION_KEYWORDS: dict[str, list[str]] = {
    "FIFA World Cup":           ["fifa world cup", "world cup 2026", "world cup"],
    "UEFA WC Qualifiers":       ["world cup qual", "wc qual. uefa", "world cup qualification, uefa"],
    "CONMEBOL WC Qualifiers":   ["world cup qual", "south american", "conmebol"],
    "CONCACAF WC Qualifiers":   ["world cup qual", "concacaf"],
    "AFC WC Qualifiers":        ["world cup qual", "afc"],
    "CAF WC Qualifiers":        ["world cup qual", "africa", "caf"],
    "UEFA Nations League":      ["nations league", "uefa nations"],
    "CONCACAF Nations League":  ["nations league", "concacaf nations"],
    "FIFA Friendlies":          ["friendly", "int. friendly"],
    "Copa America":             ["copa america"],
    "EURO":                     ["euro 20", "european championship"],
    "Africa Cup of Nations":    ["afcon", "africa cup", "cup of nations"],
    "AFC Asian Cup":            ["asian cup"],
}


def _get(session: Session, endpoint: str) -> dict | None:
    """Single GET request ke Sofascore API via curl_cffi.

    Raise SofascoreChallengeError bila API balas 403 challenge (IP ter-flag) —
    caller harus hentikan batch, jangan lanjut nembak.
    """
    url = f"{_API_BASE}/{endpoint}"
    try:
        resp = session.get(url, headers=_HEADERS, timeout=_TIMEOUT)
        time.sleep(_REQUEST_DELAY)
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 403:
            reason = ""
            try:
                reason = ((resp.json() or {}).get("error") or {}).get("reason", "")
            except Exception:
                pass
            if reason == "challenge" or not reason:
                raise SofascoreChallengeError(f"403 challenge pada {endpoint} (NT) — IP ter-flag")
        logger.debug(f"Sofascore NT [{resp.status_code}] {endpoint}")
        return None
    except SofascoreChallengeError:
        raise
    except Exception as e:
        logger.warning(f"Sofascore NT request failed [{endpoint}]: {e}")
        return None


def search_team_id(session: Session, team_name: str, cache: dict | None = None) -> int | None:
    """
    Cari Sofascore team ID dari nama tim.
    Prioritas: national team (national=True), sport=Football, nama paling mirip.

    cache: {"ids": {name: id_or_None}} — hindari search ulang tim yang sama
    lintas kompetisi dalam satu run nt/all.
    """
    if cache is not None and team_name in cache.get("ids", {}):
        return cache["ids"][team_name]

    resp = _get(session, f"search/teams?q={team_name}")
    if not resp:
        if cache is not None:
            cache.setdefault("ids", {})[team_name] = None
        return None

    results = resp.get("results", [])
    candidates = []
    for r in results:
        entity = r.get("entity", {})
        if entity.get("sport", {}).get("slug") != "football":
            continue
        candidates.append(entity)

    if not candidates:
        if cache is not None:
            cache.setdefault("ids", {})[team_name] = None
        return None

    import re
    _YOUTH = re.compile(r'\bU\d{2}\b|\bU-\d{2}\b|under.?\d{2}', re.IGNORECASE)

    # Prioritas: national team senior (bukan youth)
    nt_candidates = [c for c in candidates if c.get("national") is True]
    senior = [c for c in nt_candidates if not _YOUTH.search(c.get("name", ""))]
    pool = senior if senior else (nt_candidates if nt_candidates else candidates)

    name_lower = team_name.lower()
    _id = None
    # Pilih yang namanya paling mirip (case-insensitive)
    for c in pool:
        if c.get("name", "").lower() == name_lower:
            _id = c["id"]
            break
    # Fallback: partial match
    if _id is None:
        for c in pool:
            cname = c.get("name", "").lower()
            if name_lower in cname or cname in name_lower:
                _id = c["id"]
                break
    # Fallback: pertama dari senior pool
    if _id is None:
        _id = pool[0]["id"]

    if cache is not None:
        cache.setdefault("ids", {})[team_name] = _id
    return _id


def get_team_tournament_season(
    session: Session,
    team_id: int,
    competition_name: str,
    cache: dict | None = None,
) -> tuple[int, int] | None:
    """
    Temukan (tournament_id, season_id) untuk kompetisi yang diminta.
    Cek last events (2 halaman) + next events (1 halaman).
    Untuk FIFA World Cup yang belum mulai, fallback ke WC Qualifiers tim tersebut.
    Returns None jika tidak ditemukan.

    cache: {"events": {team_id: [events]}} — event list tim SAMA untuk semua
    kompetisi, jadi fetch sekali per tim per run (bukan per kompetisi).
    """
    keywords = _COMPETITION_KEYWORDS.get(competition_name, [])
    if not keywords:
        logger.warning(f"No keywords for competition: {competition_name}")
        return None

    # Event list per tim — reuse dari cache bila sudah pernah di-fetch
    if cache is not None and team_id in cache.get("events", {}):
        all_events = cache["events"][team_id]
    else:
        all_events = []
        for page in range(2):
            resp = _get(session, f"team/{team_id}/events/last/{page}")
            if resp:
                all_events.extend(resp.get("events", []))
        resp = _get(session, f"team/{team_id}/events/next/0")
        if resp:
            all_events.extend(resp.get("events", []))
        if cache is not None:
            cache.setdefault("events", {})[team_id] = all_events

    for event in all_events:
        ut = event.get("tournament", {}).get("uniqueTournament", {})
        tname = (ut.get("name") or "").lower()
        tid = ut.get("id")
        sid = event.get("season", {}).get("id")
        if tid and sid and any(kw in tname for kw in keywords):
            return (tid, sid)

    # Fallback: FIFA World Cup belum mulai → pakai stats WC Qualifiers
    if competition_name == "FIFA World Cup":
        fallback_keywords = ["world cup qual", "wc qual"]
        for event in all_events:
            ut = event.get("tournament", {}).get("uniqueTournament", {})
            tname = (ut.get("name") or "").lower()
            tid = ut.get("id")
            sid = event.get("season", {}).get("id")
            if tid and sid and any(kw in tname for kw in fallback_keywords):
                logger.info(
                    f"[NT Stats] FIFA WC belum mulai — pakai WC Qualifiers stats "
                    f"(TID={tid} SID={sid})"
                )
                return (tid, sid)

    return None


def fetch_team_stats(
    session: Session,
    team_id: int,
    tournament_id: int,
    season_id: int,
) -> dict | None:
    """
    Fetch team statistics untuk satu tournament/season.
    Returns raw stats dict dari Sofascore, atau None.
    """
    resp = _get(
        session,
        f"team/{team_id}/unique-tournament/{tournament_id}/season/{season_id}/statistics/overall",
    )
    if not resp:
        return None
    return resp.get("statistics")


def scrape_nt_stats_for_competition(
    competition_name: str,
    team_names: list[str],
    cache: dict | None = None,
) -> dict[str, dict]:
    """
    Scrape Sofascore team stats untuk daftar tim dalam satu kompetisi NT.

    Args:
        competition_name: nama kompetisi (harus ada di _COMPETITION_KEYWORDS)
        team_names: list nama tim dari ESPN (e.g. ["Portugal", "Türkiye", "Romania"])
        cache: dict bersama lintas-kompetisi dalam satu run nt/all — memoize
            team_id (search) + event list per tim agar tim yang main di banyak
            kompetisi (Spain, France, dll.) tidak di-search/fetch-events berulang.

    Returns:
        {team_name: {stats_dict}} — siap disimpan ke TeamStats
    """
    results: dict[str, dict] = {}

    with Session(impersonate="chrome124") as session:
        for team_name in team_names:
            try:
                # 1. Cari team ID (memoized)
                team_id = search_team_id(session, team_name, cache=cache)
                if not team_id:
                    logger.warning(f"[NT Stats] Team ID tidak ditemukan: {team_name}")
                    continue
                logger.info(f"[NT Stats] {team_name} → ID={team_id}")

                # 2. Cari tournament + season ID (event list memoized per tim)
                ts = get_team_tournament_season(session, team_id, competition_name, cache=cache)
                if not ts:
                    logger.warning(
                        f"[NT Stats] Tournament '{competition_name}' tidak ditemukan "
                        f"di last events {team_name}"
                    )
                    continue
                tournament_id, season_id = ts
                logger.info(
                    f"[NT Stats] {team_name} → TID={tournament_id} SID={season_id}"
                )

                # 3. Fetch stats
                raw = fetch_team_stats(session, team_id, tournament_id, season_id)
                if not raw:
                    logger.warning(f"[NT Stats] Stats kosong untuk {team_name}")
                    continue

                matches = raw.get("matches", 0) or 1  # hindari div/0

                # 4. Normalisasi ke format yang dipakai kolom TeamStats
                avg_gf = round(raw.get("goalsScored",   0) / matches, 3)
                avg_ga = round(raw.get("goalsConceded", 0) / matches, 3)
                results[team_name] = {
                    # Core — dipakai _apply_goals_fallback() sebagai proxy xG
                    "avg_goals_for":        avg_gf,
                    "avg_goals_against":    avg_ga,
                    "matches_played":       matches,
                    # xG proxy — pakai avg gol karena Sofascore NT tidak expose xG
                    "xg_per_match":         avg_gf,
                    "xga_per_match":        avg_ga,
                    # Shooting
                    "avg_shots_on_target":  round(raw.get("shotsOnTarget", 0) / matches, 2),
                    "sc_big_chances_pm":    round(raw.get("bigChances", 0)    / matches, 2),
                    "sc_shots_off_target_pm": round(raw.get("shotsOffTarget", 0) / matches, 2),
                    "sc_blocked_shots_pm":  round(raw.get("blockedScoringAttempt", 0) / matches, 2),
                    # avg_shots = on_target + off_target + blocked — dipakai GAP model
                    # (tanpa ini GAP fallback ke xg*11 yang terlalu inflasi untuk NT)
                    "avg_shots": round(
                        (raw.get("shotsOnTarget", 0) + raw.get("shotsOffTarget", 0) + raw.get("blockedScoringAttempt", 0)) / matches, 2
                    ),
                    # Possession + passes
                    "avg_possession":       round(raw.get("averageBallPossession", 0), 1),
                    "sc_own_half_passes_pm":   round(raw.get("accurateOwnHalfPasses", 0)          / matches, 2),
                    "sc_own_half_passes_pct":  round(raw.get("accurateOwnHalfPassesPercentage", 0), 1),
                    "sc_opp_half_passes_pm":   round(raw.get("accurateOppositionHalfPasses", 0)   / matches, 2),
                    "sc_opp_half_passes_pct":  round(raw.get("accurateOppositionHalfPassesPercentage", 0), 1),
                    "sc_long_balls_pm":        round(raw.get("accurateLongBalls", 0)              / matches, 2),
                    "sc_long_balls_pct":       round(raw.get("accurateLongBallsPercentage", 0), 1),
                    "sc_crosses_pm":           round(raw.get("accurateCrosses", 0)                / matches, 2),
                    "sc_crosses_pct":          round(raw.get("accurateCrossesPercentage", 0), 1),
                    # Duels
                    "sc_duels_won_pct":        round(raw.get("duelsWonPercentage", 0), 1),
                    "sc_aerial_duels_won_pct": round(raw.get("aerialDuelsWonPercentage", 0), 1),
                    "sc_ground_duels_won_pct": round(raw.get("groundDuelsWonPercentage", 0), 1),
                    # Defensive
                    "sc_saves_pm":             round(raw.get("saves", 0)        / matches, 2),
                    "sc_ball_recovery_pm":     round(raw.get("ballRecovery", 0) / matches, 2),
                    "sc_possession_lost_pm":   round(raw.get("possessionLost", 0) / matches, 2),
                    "sc_offsides_pm":          round(raw.get("offsides", 0)     / matches, 2),
                    # Errors & set pieces
                    "sc_errors_leading_to_goal": raw.get("errorsLeadingToGoal"),
                    "sc_errors_leading_to_shot": raw.get("errorsLeadingToShot"),
                    "sc_penalty_goals":          raw.get("penaltyGoals"),
                    "sc_penalties_taken":        raw.get("penaltiesTaken"),
                    "sc_free_kick_goals":        raw.get("freeKickGoals"),
                    "sc_hit_woodwork":           raw.get("hitWoodwork"),
                    "sc_fast_breaks":            raw.get("fastBreaks"),
                    "sc_fast_break_goals":       raw.get("fastBreakGoals"),
                    "sc_goals_inside_box":       raw.get("goalsFromInsideTheBox"),
                    "sc_goals_outside_box":      raw.get("goalsFromOutsideTheBox"),
                    "sc_shots_inside_box":       raw.get("shotsFromInsideTheBox"),
                    "sc_shots_outside_box":      raw.get("shotsFromOutsideTheBox"),
                    "sc_headed_goals":           raw.get("headedGoals"),
                    "sc_left_foot_goals":        raw.get("leftFootGoals"),
                    "sc_right_foot_goals":       raw.get("rightFootGoals"),
                    "sc_avg_rating":             round(raw.get("avgRating", 0), 3),
                    # Metadata
                    "sofascore_team_id":         team_id,
                    "tournament_id":             tournament_id,
                    "season_id":                 season_id,
                }
                logger.info(
                    f"[NT Stats] ✓ {team_name}: "
                    f"gf={results[team_name]['avg_goals_for']:.2f} "
                    f"ga={results[team_name]['avg_goals_against']:.2f} "
                    f"shots_ot={results[team_name]['avg_shots_on_target']:.1f}/match "
                    f"poss={results[team_name]['avg_possession']:.0f}% "
                    f"({matches} matches)"
                )

            except SofascoreChallengeError:
                logger.error(
                    f"[NT Stats] ABORT — IP ter-flag Sofascore di '{team_name}'. "
                    f"Propagate untuk stop seluruh batch. Coba lagi nanti (30 menit+)."
                )
                raise  # propagate → hentikan SELURUH batch NT
            except Exception as e:
                logger.error(f"[NT Stats] Error scraping {team_name}: {e}", exc_info=True)
                continue

    logger.info(
        f"[NT Stats] Done: {len(results)}/{len(team_names)} tim berhasil "
        f"({competition_name})"
    )
    return results
