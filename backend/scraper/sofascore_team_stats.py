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

from backend.scraper.sofascore_http import (
    make_session, api_get, api_get_detailed, OUTCOME_ABSENT, OUTCOME_OK,
    SofascoreChallengeError,
)
from backend.scraper.sofascore_team_stats_fallback import (
    aggregate_team_stats_from_ssc,
)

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


def _season_event_count(session, tournament_id: int, season_id: int) -> int:
    """Jumlah event finished/in-progress di season (page-0, jenuh di ~30).

    Sinyal 1-call SEASON-scoped: /season/{sid}/events/last/0 (tournament-level
    events/last sering 404 di off-season). 0 = belum kickoff; kecil = thin;
    ~30 (page penuh) = musim matang, tetapi jumlah event tidak lagi menjadi
    syarat untuk memilih musim terbaru.
    """
    d = api_get(session, f"/unique-tournament/{tournament_id}/season/{season_id}/events/last/0")
    return len((d or {}).get("events", []))


def _event_has_result(event: dict) -> bool:
    """Apakah event ini sudah menghasilkan angka yang bisa masuk statistik musim.

    Diturunkan dari PROPERTI DATA (ada skor numerik), bukan dari daftar nama
    status yang harus diingat manusia — kelas bug yang sama dengan
    `_XGA_LEAGUES` dan pemetaan status ESPN. Terverifikasi di API: event
    `finished` mengirim `homeScore.current`, sedangkan `notstarted` dan
    `postponed` sama-sama mengirim `{}`.
    """
    for side in ("homeScore", "awayScore"):
        value = (event.get(side) or {}).get("current")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return False
    return True


def _season_participant_evidence(
    session,
    tournament_id: int,
    season_id: int,
) -> tuple[set[str], set[str], bool]:
    """Enumerate exact-season participants independently from the roster.

    A 404 from the team-statistics endpoint is only proof that that endpoint has
    no row.  It is not proof that the club did not participate.  This second
    source walks both historical and scheduled event feeds; any incomplete
    enumeration fails closed and leaves every 404 unresolved.

    Return `(participant_ids, played_ids, complete)`. `played_ids` hanya memuat
    tim yang punya event BER-HASIL: peserta yang laganya baru dijadwalkan atau
    ditunda memang belum bisa punya baris statistik musim, jadi 404-nya bukan
    lubang coverage melainkan sampel nol.
    """
    participant_ids: set[str] = set()
    played_ids: set[str] = set()
    complete = True
    for direction in ("last", "next"):
        page = 0
        while page < 100:
            payload, outcome = api_get_detailed(
                session,
                f"/unique-tournament/{int(tournament_id)}/season/"
                f"{int(season_id)}/events/{direction}/{page}",
            )
            if outcome == OUTCOME_ABSENT:
                # 404 di HALAMAN PERTAMA = feed-nya memang tak ada → tak bisa
                # membuktikan apa pun, gagal tertutup. 404 di halaman
                # BERIKUTNYA = akhir paginasi: halaman sebelumnya sudah terbaca
                # utuh, dan provider memang menandai ujung dengan 404.
                #
                # Terukur di Liga DIMAYOR 2026: `next/0..3` masing-masing 30
                # event dan SEMUANYA mengirim `hasNextPage: true`, lalu `next/4`
                # 404. Menganggap itu "feed hilang" membuat enumerasi liga mana
                # pun yang jumlah eventnya kelipatan 30 selalu gagal tertutup —
                # dan setiap 404 statistik tim ikut tak pernah bisa dijelaskan.
                if page == 0:
                    complete = False
                break
            if outcome != OUTCOME_OK or payload is None:
                complete = False
                break
            events = payload.get("events", [])
            for event in events:
                has_result = _event_has_result(event)
                for side in ("homeTeam", "awayTeam"):
                    team_id = (event.get(side) or {}).get("id")
                    if team_id not in (None, ""):
                        participant_ids.add(str(team_id))
                        if has_result:
                            played_ids.add(str(team_id))
            if not payload.get("hasNextPage", False):
                break
            page += 1
        else:
            complete = False
    return participant_ids, played_ids, complete


def _pick_reporting_season(session, tournament_id: int) -> tuple[int | None, str | None]:
    """Pilih musim terbaru yang sudah memiliki minimal satu event.

    Statistik musim awal tetap berguna untuk ingestion dan shadow evaluation.
    Pengamanan point-in-time ditangani oleh cutoff snapshot/evaluasi, bukan
    dengan mengganti musim terbaru secara diam-diam ke musim lama.
    """
    d = api_get(session, f"/unique-tournament/{tournament_id}/seasons")
    seasons = (d or {}).get("seasons", [])
    if not seasons:
        return None, None
    for s in sorted(seasons, key=_season_year, reverse=True):
        ec = _season_event_count(session, tournament_id, s["id"])
        if ec >= 1:
            return s["id"], s.get("name", str(s["id"]))
    s = max(seasons, key=_season_year)
    return s["id"], s.get("name", str(s["id"]))


def discover_league_seasons(league_name: str, session=None) -> list[dict]:
    """Return every Sofascore season with its canonical local season key.

    Historical ingestion must select a provider season explicitly.  This small
    discovery API deliberately does *not* apply the "latest started" policy
    used by normal current-season scraping.
    """
    from backend.scraper.espn import canonical_season_from_name
    from backend.scraper.sofascore import LEAGUES

    tournament_id = LEAGUES.get(league_name)
    if not tournament_id:
        return []

    def _read(active_session) -> list[dict]:
        payload = api_get(active_session, f"/unique-tournament/{tournament_id}/seasons") or {}
        result = []
        for item in payload.get("seasons", []):
            season_id = item.get("id")
            if season_id is None:
                continue
            name = str(item.get("name") or season_id)
            result.append({
                "sofascore_season_id": int(season_id),
                "sofascore_season_name": name,
                "season": canonical_season_from_name(league_name, name),
            })
        return sorted(result, key=lambda item: _season_year({
            "id": item["sofascore_season_id"],
            "name": item["sofascore_season_name"],
        }), reverse=True)

    if session is not None:
        return _read(session)
    with make_session() as own:
        return _read(own)


def resolve_league_season_id(
    league_name: str,
    season: str,
    session=None,
) -> int | None:
    """Resolve one canonical season key to exactly one Sofascore season ID."""
    matches = [
        item for item in discover_league_seasons(league_name, session=session)
        if item.get("season") == season
    ]
    return matches[0]["sofascore_season_id"] if len(matches) == 1 else None


def discover_league_season_teams(
    league_name: str,
    season_id: int,
    session=None,
) -> list[dict]:
    """Read the provider roster for one explicit historical season."""
    from backend.scraper.sofascore import LEAGUES

    tournament_id = LEAGUES.get(league_name)
    if not tournament_id:
        return []

    def _read(active_session) -> list[dict]:
        payload = api_get(
            active_session,
            f"/unique-tournament/{tournament_id}/season/{int(season_id)}/teams",
        ) or {}
        return [
            {"sofascore_team_id": int(team["id"]), "sofascore_team_name": str(team.get("name") or "")}
            for team in payload.get("teams", [])
            if team.get("id") is not None and team.get("name")
        ]

    if session is not None:
        return _read(session)
    with make_session() as own:
        return _read(own)


def _scrape(tournament_id: int, session, season_id: int | None = None) -> list[dict]:
    """
    Scrape semua team stats untuk satu liga (season terbaru, atau `season_id`
    eksplisit) via curl_cffi.
    Return list of dict per tim — termasuk 'sofascore_team_name' dan 'sofascore_team_id'.
    Raise SofascoreChallengeError jika API nge-flag (caller harus abort batch).

    `season_id`: override auto-detect. Perlu saat close-season gap (musim lama
    kelar, musim baru belum ada event). Override DIHORMATI apa adanya (tak
    di-gate kematangan).

    Season detection memilih musim tahun-tertinggi yang sudah kickoff. Musim
    tanpa event dilewati; tidak ada lagi ambang minimum event yang membuat
    musim terbaru diam-diam diganti musim lama.
    """
    results: list[dict] = []
    season_name = None

    if season_id is not None:
        # Override eksplisit (backfill snapshot) — dihormati apa adanya.
        logger.info(f"[SofaStats] Tournament {tournament_id} → season (override): id={season_id}")
    else:
        season_id, season_name = _pick_reporting_season(session, tournament_id)
        if not season_id:
            logger.error(f"[SofaStats] Tidak dapat seasons untuk tournament {tournament_id}")
            return []
        logger.info(f"[SofaStats] Tournament {tournament_id} → season (latest-started): {season_name} (id={season_id})")

    # 2. Daftar tim dalam liga ini
    try:
        teams_data = api_get(session, f"/unique-tournament/{tournament_id}/season/{season_id}/teams")
    except SofascoreChallengeError:
        teams_data = None
    if not teams_data:
        logger.warning("[SofaStats] Tidak dapat daftar tim; fallback ke agregasi match stats")
        return aggregate_team_stats_from_ssc(tournament_id, int(season_id))

    teams = teams_data.get("teams", [])
    logger.info(f"[SofaStats] {len(teams)} tim ditemukan")

    # Tim yang tak menghasilkan baris stats dipisah menurut SEBABNYA. 404 hanya
    # membuktikan endpoint statistik tim tidak memiliki row; status peserta
    # kompetisi baru ditentukan lewat enumerasi event musim yang independen.
    absent_teams: list[dict] = []        # 404 → endpoint stats tidak punya row
    unavailable_teams: list[dict] = []   # gagal dapat jawaban → data hilang

    # 3. Stats per tim
    # Coba endpoint per-tim untuk tim pertama. Jika kena challenge, fallback ke
    # agregasi match stats via ssc browser bridge.
    probed_stats: dict[int, tuple[dict | None, str]] = {}
    first_team = next((t for t in teams if t.get("id")), None)
    if first_team:
        try:
            first_team_id = int(first_team["id"])
            probed_stats[first_team_id] = api_get_detailed(
                session,
                f"/team/{first_team_id}/unique-tournament/{tournament_id}/season/{season_id}/statistics/overall"
            )
        except SofascoreChallengeError:
            logger.warning(
                f"[SofaStats] Endpoint per-tim kena challenge; fallback ke agregasi match stats"
            )
            return aggregate_team_stats_from_ssc(tournament_id, int(season_id))

    for team in teams:
        team_id   = team.get("id")
        team_name = team.get("name", "")
        if not team_id:
            continue

        if team_id in probed_stats:
            stats_data, outcome = probed_stats.pop(team_id)
        else:
            try:
                stats_data, outcome = api_get_detailed(
                    session,
                    f"/team/{team_id}/unique-tournament/{tournament_id}/season/{season_id}/statistics/overall"
                )
            except SofascoreChallengeError:
                logger.warning(
                    f"[SofaStats] Endpoint per-tim kena challenge untuk {team_name}; fallback ke agregasi match stats"
                )
                return aggregate_team_stats_from_ssc(tournament_id, int(season_id))
        if not stats_data:
            record = {"sofascore_team_id": team_id, "sofascore_team_name": team_name}
            # 200 ber-body kosong ikut ke UNAVAILABLE: itu bukan pernyataan
            # ketiadaan dari provider, jadi arah gagalnya harus ke alarm.
            if outcome == OUTCOME_ABSENT:
                absent_teams.append(record)
                logger.info(
                    f"[SofaStats] Lewati {team_name} — provider: tak ada statistik "
                    f"musim ini (404); verifikasi partisipasi menyusul"
                )
            else:
                unavailable_teams.append(record)
                logger.warning(
                    f"[SofaStats] Gagal {team_name} — jawaban tak didapat ({outcome})"
                )
            continue

        s = stats_data.get("statistics", {})
        # A roster entry is not evidence that the club played this competition.
        # Keeping a zero here is essential for historical coverage: forcing it
        # to one used to manufacture a one-match baseline for stale/relegated
        # provider roster entries.
        mp = max(int(s.get("matches") or 0), 0)

        entry = {
                    "sofascore_team_id":   team_id,
                    "sofascore_team_name": team_name,
                    "season_name":         season_name,
                    "provider_season_id":  int(season_id),

                    # ─ Basic counts ─
                    "matches_played":         mp,
                    "goals_for":              s.get("goalsScored"),
                    "goals_against":          s.get("goalsConceded"),
                    "avg_goals_for":          _div(s.get("goalsScored"),   mp),
                    "avg_goals_against":      _div(s.get("goalsConceded"), mp),

                    # Sofascore kini mengekspos xG di endpoint season-level.
                    # xGA hanya diisi jika provider mengirim field eksplisit;
                    # fallback xGA yang aman tetap berasal dari event statistics.
                    "sc_xg_per_match":        _div(s.get("expectedGoals"), mp),
                    "sc_xga_per_match":       _div(
                        s.get("expectedGoalsAgainst")
                        or s.get("expectedGoalsConceded"),
                        mp,
                    ),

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

        }

        results.append(entry)
        logger.info(
            f"[SofaStats] ✓ {team_name} ({mp}mp): "
            f"poss={s.get('averageBallPossession')}% "
            f"shots={_div(s.get('shots'), mp)} "
            f"bigChance={_div(s.get('bigChances'), mp)} "
            f"rating={s.get('avgRating')}"
        )

    expected_team_count = sum(1 for team in teams if team.get("id"))
    absent_names = [t["sofascore_team_name"] for t in absent_teams]
    unavailable_names = [t["sofascore_team_name"] for t in unavailable_teams]
    participant_ids: set[str] = set()
    played_ids: set[str] = set()
    participation_evidence_complete = True
    if absent_teams:
        participant_ids, played_ids, participation_evidence_complete = (
            _season_participant_evidence(
                session,
                tournament_id,
                int(season_id),
            )
        )
    verified_nonparticipants = [
        team for team in absent_teams
        if participation_evidence_complete
        and str(team["sofascore_team_id"]) not in participant_ids
    ]
    # Peserta yang BELUM memainkan satu laga pun (pembuka ditunda, jadwal
    # mulai belakangan) tak mungkin punya baris statistik musim: 404-nya
    # adalah sampel nol, bukan data hilang. Dipisah dari
    # `verified_nonparticipant` supaya tetap jujur — klub ini MEMANG peserta.
    verified_zero_played = [
        team for team in absent_teams
        if participation_evidence_complete
        and team not in verified_nonparticipants
        and str(team["sofascore_team_id"]) not in played_ids
    ]
    unresolved_absent = [
        team for team in absent_teams
        if team not in verified_nonparticipants and team not in verified_zero_played
    ]
    verified_nonparticipant_names = [
        team["sofascore_team_name"] for team in verified_nonparticipants
    ]
    verified_zero_played_names = [
        team["sofascore_team_name"] for team in verified_zero_played
    ]
    unresolved_absent_names = [
        team["sofascore_team_name"] for team in unresolved_absent
    ]
    if absent_teams or unavailable_teams:
        logger.info(
            f"[SofaStats] roster={expected_team_count} ok={len(results)} "
            f"absent={len(absent_teams)}{absent_names or ''} "
            f"verified_nonparticipant={len(verified_nonparticipants)} "
            f"verified_zero_played={len(verified_zero_played)}"
            f"{verified_zero_played_names or ''} "
            f"unresolved_absent={len(unresolved_absent)} "
            f"unavailable={len(unavailable_teams)}{unavailable_names or ''}"
        )
    for result in results:
        result["_expected_team_count"] = expected_team_count
        result["_absent_team_count"] = len(absent_teams)
        result["_unavailable_team_count"] = len(unavailable_teams)
        result["_absent_team_names"] = absent_names
        result["_unavailable_team_names"] = unavailable_names
        result["_participation_evidence_complete"] = participation_evidence_complete
        result["_verified_nonparticipant_count"] = len(verified_nonparticipants)
        result["_verified_nonparticipant_team_names"] = verified_nonparticipant_names
        result["_verified_zero_played_count"] = len(verified_zero_played)
        result["_verified_zero_played_team_names"] = verified_zero_played_names
        result["_unresolved_absent_count"] = len(unresolved_absent)
        result["_unresolved_absent_team_names"] = unresolved_absent_names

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
