from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from fastapi.responses import StreamingResponse
from sqlalchemy import func
from sqlalchemy.orm import Session
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

_WIB = ZoneInfo("Asia/Jakarta")

def _now_wib():
    return datetime.now(_WIB).replace(tzinfo=None)
import uuid
import threading
import time
import logging
import queue as _queue_module
from concurrent.futures import ThreadPoolExecutor

from dotenv import load_dotenv
load_dotenv()

from backend.models.database import (
    get_db, Match, TeamStats, HeadToHead, Prediction,
    MatchStatistics, Standing, AccuracyLog, MatchOdds, MatchLineup, PlayerStats
)
from backend.services.odds_service import (
    fetch_and_save_odds, save_odds_from_markets, get_raw_odds, get_odds_summary, detect_value_bets
)
from backend.scraper.fbref import scrape_fixtures, scrape_team_stats, LEAGUES
from backend.scraper.understat import (
    scrape_team_stats as scrape_understat_stats,
    LEAGUES as UNDERSTAT_LEAGUES,
)
from backend.scraper.thestatsdontlie import (
    scrape_xg_stats as scrape_tsdl_xg,
    LEAGUE_URL_MAP as TSDL_LEAGUES,
)
from backend.scraper.fotmob_team_stats import (
    scrape_fotmob_team_stats,
    LEAGUES as FOTMOB_LEAGUES,
)
from backend.scraper.sofascore_team_stats import scrape_league_team_stats as sofascore_team_stats
from backend.scraper.sofascore import (
    LEAGUES as SOFASCORE_LEAGUES,
    scrape_league_fixtures as sofascore_scrape_fixtures,
)
from backend.scraper.espn import (
    scrape_fixtures as espn_scrape_fixtures,
    scrape_past_results as espn_scrape_past,
    scrape_standings as espn_scrape_standings,
    scrape_nt_team_stats as espn_scrape_nt_stats,
    LEAGUES as ESPN_LEAGUES,
    CUP_LEAGUES as ESPN_CUP_LEAGUES,
    NT_COMPETITIONS as ESPN_NT_COMPETITIONS,
    LEAGUES_BY_COUNTRY,
)
from backend.services.llm_service import check_ollama_connection
from backend.services.prediction_service import PredictionService

router = APIRouter()
logger = logging.getLogger(__name__)

from backend.core.config import DEFAULT_MODEL as _DEFAULT_MODEL


# ─── Async predict task store ─────────────────────────────────────────────────

_predict_tasks: dict[str, dict] = {}
_predict_tasks_lock = threading.Lock()
_predict_executor = ThreadPoolExecutor(max_workers=8)
_TASK_TTL = 30 * 60  # 30 menit

# ─── Player stats task store ───────────────────────────────────────────────────

_player_tasks: dict[str, dict] = {}

# ─── Forebet auto task store ───────────────────────────────────────────────────

_forebet_auto_tasks: dict[str, dict] = {}

LEAGUES_BY_CONTINENT = {
    "europe": [
        "Premier League", "Championship", "League One", "League Two",
        "La Liga", "La Liga 2", "Serie A", "Serie B", "Bundesliga", "2. Bundesliga", "Ligue 1", "Ligue 2",
        "Primeira Liga", "Eredivisie", "Süper Lig", "Pro League", "Scottish Premiership",
        "Austrian Bundesliga", "Romanian Superliga", "Danish Superliga", "Eliteserien",
        "Swiss Super League", "Super League", "Allsvenskan", "Fortuna Liga", "Hungarian NB I",
        "Russian Premier League", "Israeli Premier League",
        "Ekstraklasa", "SuperLiga", "HNL",
    ],
    "asia": [
        "Liga 1", "J1 League", "K League 1", "Chinese Super League",
        "ISL", "I-League", "A-League Men",
        "Thai League 1", "Saudi Pro League", "Malaysian Super League",
        "Singaporean Premier League",
    ],
    "americas": [
        "MLS", "Liga MX", "Liga de Expansión MX",
        "Liga Profesional", "Primera Nacional",
        "Brasileirão Série A", "Brasileirão Série B", "Chilean Primera División",
        "Liga BetPlay", "Liga 1 Peru", "Uruguayan Primera",
        "Venezuelan Primera División", "LigaPro Ecuador",
        "Paraguayan Primera División",
    ],
}

# backwards compat
_UEFA_DOMESTIC_LEAGUES = LEAGUES_BY_CONTINENT["europe"]


def _cleanup_old_tasks():
    now = time.time()
    with _predict_tasks_lock:
        expired = [
            tid for tid, t in _predict_tasks.items()
            if t["status"] in ("done", "error") and (now - t["started_at"]) > _TASK_TTL
        ]
        for tid in expired:
            del _predict_tasks[tid]


_PREDICT_TIMEOUT = 25 * 60  # 25 menit max — DeepSeek-R1 generate <think> block (~1000 token) + JSON output


# ─── Sequential Predict Queue ─────────────────────────────────────────────────

_seq_queue: _queue_module.Queue = _queue_module.Queue()
_seq_state: dict = {
    "items": [],       # list of {match_id, status, queued_at, started_at, done_at, error}
    "is_running": False,
}
_seq_lock = threading.Lock()


def _seq_get_item(match_id: int) -> dict | None:
    return next((i for i in _seq_state["items"] if i["match_id"] == match_id), None)


def _seq_snapshot() -> dict:
    with _seq_lock:
        items = list(_seq_state["items"])
    return {
        "items": items,
        "is_running": _seq_state["is_running"],
        "total": len(items),
        "done": sum(1 for i in items if i["status"] == "done"),
        "error_count": sum(1 for i in items if i["status"] == "error"),
        "waiting": sum(1 for i in items if i["status"] == "waiting"),
    }


def _seq_worker():
    """Daemon thread: proses predict queue secara sequential (1 match at a time)."""
    while True:
        match_id = _seq_queue.get()
        try:
            with _seq_lock:
                item = _seq_get_item(match_id)
                if not item or item["status"] != "waiting":
                    continue  # sudah dihapus/cancel
                item["status"] = "processing"
                item["started_at"] = datetime.utcnow().isoformat()
                _seq_state["is_running"] = True

            from backend.models.database import SessionLocal as _SL
            db = _SL()
            try:
                # Auto-detect backtest: match finished → evaluasi vs hasil aktual
                match_obj = db.query(Match).filter(Match.id == match_id).first()
                is_backtest = bool(match_obj and match_obj.status == "finished")
                svc = PredictionService(db=db, model=_DEFAULT_MODEL)
                result = svc.predict_by_match_id(match_id, backtest=is_backtest)
                with _seq_lock:
                    item = _seq_get_item(match_id)
                    if item:
                        item["status"] = "error" if "error" in result else "done"
                        item["done_at"] = datetime.utcnow().isoformat()
                        if "error" in result:
                            item["error"] = result.get("error", "Unknown error")
            except Exception as e:
                logger.error(f"[SeqQueue] predict match {match_id} failed: {e}", exc_info=True)
                with _seq_lock:
                    item = _seq_get_item(match_id)
                    if item:
                        item["status"] = "error"
                        item["error"] = str(e)
                        item["done_at"] = datetime.utcnow().isoformat()
            finally:
                db.close()
        except Exception as e:
            logger.error(f"[SeqQueue] worker unexpected error: {e}", exc_info=True)
        finally:
            _seq_queue.task_done()
            with _seq_lock:
                still_active = any(
                    i["status"] in ("waiting", "processing") for i in _seq_state["items"]
                )
                _seq_state["is_running"] = still_active


_seq_worker_thread = threading.Thread(target=_seq_worker, daemon=True, name="seq-predict-worker")
_seq_worker_thread.start()


def _run_predict_task(task_id: str, match_id: int, model: str, backtest: bool = False, use_llm_turn1: bool = False):
    """Runs in background thread. Creates own DB session."""
    from backend.models.database import SessionLocal
    from concurrent.futures import ThreadPoolExecutor as _Inner, TimeoutError as _Timeout

    db = SessionLocal()

    with _predict_tasks_lock:
        log_queue = _predict_tasks.get(task_id, {}).get("log_queue")

    def _do():
        svc = PredictionService(db=db, model=model, log_queue=log_queue)
        return svc.predict_by_match_id(match_id, backtest=backtest, use_llm_turn1=use_llm_turn1)

    inner = _Inner(max_workers=1)
    try:
        future = inner.submit(_do)
        try:
            result = future.result(timeout=_PREDICT_TIMEOUT)
        except _Timeout:
            result = {"error": f"Ollama timeout setelah {_PREDICT_TIMEOUT // 60} menit. Coba restart Ollama lalu generate ulang."}

        with _predict_tasks_lock:
            if "error" in result:
                _predict_tasks[task_id].update({"status": "error", "error": result["error"]})
            else:
                _predict_tasks[task_id].update({"status": "done", "result": result})
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Predict task {task_id} failed: {e}", exc_info=True)
        with _predict_tasks_lock:
            _predict_tasks[task_id].update({"status": "error", "error": str(e)})
    finally:
        if log_queue:
            log_queue.put(None)  # sentinel — tutup SSE stream
        db.close()
        inner.shutdown(wait=False)  # jangan tunggu thread stuck, biarkan daemon


# ─── Health ───────────────────────────────────────────────────────────────────

@router.get("/health/ollama")
def health_ollama():
    """Cek apakah Ollama berjalan dan model tersedia."""
    import requests as _req
    import os as _os
    host = _os.getenv("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
    try:
        r = _req.get(f"{host}/api/tags", timeout=3)
        models = [m["name"] for m in r.json().get("models", [])]
        return {
            "connected": True,
            "host": host,
            "models": models,
            "model_available": any("deepseek-r1" in m or "mistral" in m for m in models),
        }
    except Exception:
        return {"connected": False, "host": host, "models": [], "model_available": False}


# ─── Matches ──────────────────────────────────────────────────────────────────

@router.get("/matches")
def get_matches(
    league: str | None = None,
    status: str = "scheduled",
    days_ahead: int = 7,
    days_from: int = 0,
    hour_from: int | None = None,
    hour_to: int | None = None,
    db: Session = Depends(get_db),
):
    """Ambil daftar pertandingan upcoming atau finished."""
    from sqlalchemy import extract
    query = db.query(Match)

    if league:
        query = query.filter(Match.league == league)
    if status:
        query = query.filter(Match.status == status)
    if status == "scheduled":
        today = _now_wib().replace(hour=0, minute=0, second=0, microsecond=0)
        start = today + timedelta(days=days_from)
        cutoff = start + timedelta(days=days_ahead)
        query = query.filter(Match.match_date >= start, Match.match_date <= cutoff)
    if hour_from is not None:
        query = query.filter(extract("hour", Match.match_date) >= hour_from)
    if hour_to is not None:
        end_hour = 23 if hour_to >= 24 else hour_to
        query = query.filter(extract("hour", Match.match_date) < end_hour)

    matches = query.order_by(Match.match_date.asc()).all()
    return [_match_to_dict(m) for m in matches]


@router.get("/matches/{match_id}")
def get_match_detail(match_id: int, db: Session = Depends(get_db)):
    """Ambil detail pertandingan beserta prediksi."""
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    predictions = db.query(Prediction).filter(Prediction.match_id == match_id).all()

    backtest = None
    if match.status == "finished" and match.home_score is not None and predictions:
        svc = PredictionService(db=db)
        backtest = svc._evaluate_backtest(match_id, match)

    return {
        **_match_to_dict(match),
        "predictions": [_prediction_to_dict(p) for p in predictions],
        "backtest": backtest,
    }


# ─── Stats ────────────────────────────────────────────────────────────────────

@router.get("/stats")
def get_team_stats(
    league: str | None = None,
    team: str | None = None,
    db: Session = Depends(get_db),
):
    """Ambil statistik tim."""
    query = db.query(TeamStats)
    if league:
        query = query.filter(TeamStats.league == league)
    if team:
        query = query.filter(TeamStats.team_name.ilike(f"%{team}%"))

    stats = query.all()
    result = []
    for s in stats:
        d = _stats_to_dict(s)
        # Hitung form dari match history jika tidak tersedia dari Understat
        if not d.get("form"):
            from backend.services.form_calculator import calculate_form as _calc_form
            from sqlalchemy import or_
            form = _calc_form(s.team_name, s.league, db)
            if not form or form == "N/A":
                # Coba semua liga yang punya finished matches untuk tim ini
                leagues_with_matches = [
                    r[0] for r in db.execute(
                        __import__("sqlalchemy").text(
                            "SELECT DISTINCT league FROM matches "
                            "WHERE status='finished' AND (home_team=:t OR away_team=:t)"
                        ),
                        {"t": s.team_name},
                    ).fetchall()
                ]
                for lg in leagues_with_matches:
                    form = _calc_form(s.team_name, lg, db)
                    if form and form != "N/A":
                        break
            if form and form != "N/A":
                d["form"] = form
        result.append(d)
    return result


# ─── Scraping ─────────────────────────────────────────────────────────────────

@router.post("/scrape/fixtures")
def trigger_scrape_fixtures(
    league: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Trigger scraping fixtures untuk satu liga."""
    if league not in LEAGUES:
        raise HTTPException(
            status_code=400,
            detail=f"League '{league}' not supported. Available: {list(LEAGUES.keys())}",
        )
    background_tasks.add_task(_save_fixtures, league, db)
    return {"message": f"Scraping fixtures for {league} started"}


@router.post("/scrape/stats")
def trigger_scrape_stats(
    league: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Trigger scraping team stats untuk satu liga."""
    if league not in LEAGUES:
        raise HTTPException(
            status_code=400,
            detail=f"League '{league}' not supported. Available: {list(LEAGUES.keys())}",
        )
    background_tasks.add_task(_save_team_stats, league, db)
    return {"message": f"Scraping stats for {league} started"}


@router.post("/scrape/all")
def trigger_scrape_all(background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Scrape semua liga dari FBref (fixtures + stats) — sequential untuk hindari rate limit."""
    def _scrape_all_sequential():
        for league in LEAGUES:
            _save_fixtures(league, db)
            time.sleep(5)
            _save_team_stats(league, db)
            time.sleep(5)
    background_tasks.add_task(_scrape_all_sequential)
    return {"message": f"Scraping all {len(LEAGUES)} leagues started (sequential)"}


# ─── ESPN Scraping ────────────────────────────────────────────────────────────

@router.post("/scrape/espn/fixtures")
def trigger_espn_fixtures(
    league: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Scrape upcoming fixtures dari ESPN."""
    if league not in ESPN_LEAGUES:
        raise HTTPException(
            status_code=400,
            detail=f"League '{league}' tidak tersedia. Pilihan: {list(ESPN_LEAGUES.keys())}",
        )
    background_tasks.add_task(_save_espn_upcoming_only, league, db)
    return {"message": f"ESPN fixture scraping untuk {league} dimulai"}


@router.post("/scrape/espn/standings")
def trigger_espn_standings(
    league: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Scrape klasemen liga dari ESPN."""
    if league not in ESPN_LEAGUES:
        raise HTTPException(
            status_code=400,
            detail=f"League '{league}' tidak tersedia. Pilihan: {list(ESPN_LEAGUES.keys())}",
        )
    background_tasks.add_task(_save_espn_standings, league, db)
    return {"message": f"ESPN standings scraping untuk {league} dimulai"}


@router.post("/scrape/espn/standings/all")
def trigger_espn_standings_all(background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Scrape klasemen semua liga (bukan cup) dari ESPN secara sequential di background."""
    leagues = [lg for lg in ESPN_LEAGUES if lg not in ESPN_CUP_LEAGUES]
    def _run():
        for league in leagues:
            try:
                _save_espn_standings(league, db)
                logger.info(f"[Standings/All] ✓ {league}")
            except Exception as e:
                logger.warning(f"[Standings/All] ✗ {league}: {e}")
    background_tasks.add_task(_run)
    return {"message": f"Scraping standings {len(leagues)} liga dimulai", "leagues": leagues}


@router.post("/scrape/sofascore/fixtures")
def trigger_sofascore_fixtures(
    league: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Scrape upcoming fixtures + past results dari Sofascore untuk satu liga."""
    if league not in SOFASCORE_LEAGUES:
        raise HTTPException(
            status_code=400,
            detail=f"League '{league}' tidak tersedia di Sofascore. Pilihan: {list(SOFASCORE_LEAGUES.keys())}",
        )
    background_tasks.add_task(_save_sofascore_fixtures, league, db)
    return {"message": f"Sofascore fixture scraping untuk {league} dimulai"}


@router.post("/scrape/espn/all")
def trigger_espn_all(background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Scrape fixtures + past results + standings semua liga dari ESPN."""
    def _run_all():
        for league in ESPN_LEAGUES:
            _save_espn_fixtures(league, db)
            if league not in ESPN_CUP_LEAGUES:
                _save_espn_standings(league, db)
        # Otomatis evaluasi akurasi setelah semua fixture diupdate
        svc = PredictionService(db=db)
        svc.check_accuracy()
    background_tasks.add_task(_run_all)
    return {"message": f"ESPN scraping semua {len(ESPN_LEAGUES)} liga dimulai"}


@router.post("/scrape/nt/fixtures")
def trigger_nt_fixtures(
    competition: str,
    days_ahead: int = 14,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
):
    """
    Scrape upcoming fixtures timnas dari ESPN untuk satu kompetisi.
    competition: salah satu dari ESPN_NT_COMPETITIONS keys.
    """
    if competition not in ESPN_NT_COMPETITIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Kompetisi '{competition}' tidak tersedia. Pilihan: {list(ESPN_NT_COMPETITIONS.keys())}",
        )
    def _run():
        _save_espn_upcoming_only(competition, db, days_ahead=days_ahead)
        logger.info(f"[NT Fixtures] {competition}: selesai")
    background_tasks.add_task(_run)
    return {"message": f"NT fixture scraping untuk {competition} dimulai"}


@router.post("/scrape/nt/stats")
def trigger_nt_stats(
    competition: str,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
):
    """
    Scrape team stats timnas dari Sofascore (via curl_cffi) dan simpan ke TeamStats.
    Otomatis ambil semua tim yang ada di fixtures kompetisi ini di DB.
    competition: salah satu dari ESPN_NT_COMPETITIONS keys.
    """
    if competition not in ESPN_NT_COMPETITIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Kompetisi '{competition}' tidak tersedia. Pilihan: {list(ESPN_NT_COMPETITIONS.keys())}",
        )

    def _save_nt_stats():
        from backend.scraper.sofascore_nt_stats import scrape_nt_stats_for_competition

        import re
        _PLACEHOLDER = re.compile(
            r"(winner|place|playoff|round of|group [a-z] |third place|intercontinental|path [a-z]|finalist)",
            re.IGNORECASE,
        )
        # ESPN → Sofascore name overrides for NT teams
        _NT_NAME_MAP: dict[str, str] = {
            "Republic of Ireland":    "Ireland",
            "Bosnia and Herzegovina": "Bosnia & Herzegovina",
            "Ivory Coast":            "Côte d'Ivoire",
            "United States":          "USA",
        }

        # Ambil semua tim yang ada di fixtures kompetisi ini
        matches = db.query(Match).filter(Match.league == competition).all()
        team_names: list[str] = list({
            name
            for m in matches
            for name in (m.home_team, m.away_team)
            if not _PLACEHOLDER.search(name)
        })
        if not team_names:
            logger.warning(f"[NT Stats] Tidak ada fixtures untuk {competition} — scrape fixtures dulu")
            return

        # Terapkan name mapping ESPN → Sofascore
        search_names = [_NT_NAME_MAP.get(n, n) for n in team_names]
        # Simpan mapping balik agar hasil bisa disimpan dengan nama ESPN asli
        name_reverse: dict[str, str] = {_NT_NAME_MAP.get(n, n): n for n in team_names}

        logger.info(f"[NT Stats] Scraping {len(search_names)} tim untuk {competition}")
        raw_stats = scrape_nt_stats_for_competition(competition, search_names)
        # Kembalikan key ke nama ESPN asli
        team_stats = {name_reverse.get(k, k): v for k, v in raw_stats.items()}

        if not team_stats:
            logger.warning(f"[NT Stats] Tidak ada data Sofascore untuk {competition}")
            return

        # Kolom SC yang bisa langsung di-set ke TeamStats
        _SC_COLS = [
            "avg_goals_for", "avg_goals_against", "matches_played",
            "xg_per_match", "xga_per_match",
            "avg_shots_on_target", "avg_possession",
            "sc_big_chances_pm", "sc_shots_off_target_pm", "sc_blocked_shots_pm",
            "sc_own_half_passes_pct", "sc_opp_half_passes_pct",
            "sc_long_balls_pct", "sc_crosses_pm", "sc_crosses_pct",
            "sc_duels_won_pct", "sc_aerial_duels_won_pct", "sc_ground_duels_won_pct",
            "sc_saves_pm", "sc_ball_recovery_pm", "sc_possession_lost_pm", "sc_offsides_pm",
            "sc_errors_leading_to_goal", "sc_errors_leading_to_shot",
            "sc_penalty_goals", "sc_penalties_taken", "sc_free_kick_goals",
            "sc_hit_woodwork", "sc_fast_breaks", "sc_fast_break_goals",
            "sc_goals_inside_box", "sc_goals_outside_box",
            "sc_shots_inside_box", "sc_shots_outside_box",
            "sc_headed_goals", "sc_left_foot_goals", "sc_right_foot_goals",
            "sc_avg_rating",
        ]

        saved = updated = 0
        for team_name, stats in team_stats.items():
            existing = db.query(TeamStats).filter(
                TeamStats.team_name == team_name,
                TeamStats.league == competition,
            ).first()
            if existing:
                for col in _SC_COLS:
                    if stats.get(col) is not None:
                        setattr(existing, col, stats[col])
                updated += 1
            else:
                kwargs = {col: stats.get(col) for col in _SC_COLS if stats.get(col) is not None}
                kwargs["team_name"] = team_name
                kwargs["league"]    = competition
                db.add(TeamStats(**kwargs))
                saved += 1

        db.commit()
        logger.info(f"[NT Stats] {competition}: {saved} baru, {updated} diperbarui dari Sofascore")

    background_tasks.add_task(_save_nt_stats)
    return {"message": f"NT Sofascore stats scraping untuk {competition} dimulai"}


@router.get("/scrape/nt/competitions")
def get_nt_competitions():
    """Daftar kompetisi timnas yang tersedia."""
    return {"competitions": list(ESPN_NT_COMPETITIONS.keys())}


@router.post("/scrape/espn/backfill")
def trigger_espn_backfill(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    days_back: int = 180,
    league: str | None = None,
):
    """
    Backfill historical match results dari ESPN.
    Gunakan sekali untuk mengisi DB dengan data historis yang cukup
    agar form_calculator dan akurasi kalibasi memiliki sampel memadai.
    days_back: berapa hari ke belakang (default 180 = ~half season, max 365).
    league: jika diisi, hanya scrape 1 liga. Kosong = semua liga.
    """
    days_back = min(max(days_back, 7), 365)  # clamp 7-365
    target_leagues = [league] if league and league in ESPN_LEAGUES else list(ESPN_LEAGUES.keys())

    def _run_backfill():
        import time as _t
        total_saved = 0
        for lg in target_leagues:
            try:
                past = espn_scrape_past(lg, days_back=days_back)
                saved = 0
                for f in past:
                    espn_id = f.get("espn_id")
                    existing = db.query(Match).filter(Match.sofascore_id == espn_id).first() if espn_id else None
                    if existing:
                        existing.status = f.get("status", existing.status)
                        existing.home_score = f.get("home_score")
                        existing.away_score = f.get("away_score")
                    else:
                        db.add(Match(
                            sofascore_id=espn_id,
                            home_team=f["home_team"],
                            away_team=f["away_team"],
                            match_date=f.get("match_date"),
                            league=f["league"],
                            league_id=f.get("league_id"),
                            season=f.get("season"),
                            status=f.get("status", "finished"),
                            home_score=f.get("home_score"),
                            away_score=f.get("away_score"),
                        ))
                        saved += 1
                db.commit()
                total_saved += saved
                logger.info(f"[Backfill] {lg}: {len(past)} fetched, {saved} new records saved")
                _t.sleep(1)  # rate limiting
            except Exception as e:
                logger.error(f"[Backfill] {lg} failed: {e}")
        # Evaluasi akurasi dengan data baru
        svc = PredictionService(db=db)
        svc.check_accuracy()
        logger.info(f"[Backfill] Done — {total_saved} new records total across {len(target_leagues)} leagues")

    background_tasks.add_task(_run_backfill)
    return {
        "message": f"Backfill dimulai: {len(target_leagues)} liga, {days_back} hari ke belakang",
        "leagues": target_leagues,
        "days_back": days_back,
    }


@router.get("/standings")
def get_standings(
    league: str | None = None,
    db: Session = Depends(get_db),
):
    """Ambil klasemen liga."""
    query = db.query(Standing)
    if league:
        query = query.filter(Standing.league == league)
    standings = query.order_by(Standing.league, Standing.group_name, Standing.position).all()
    return [
        {
            "league": s.league,
            "group_name": getattr(s, "group_name", None),
            "position": s.position,
            "team_name": s.team_name,
            "matches_played": s.matches_played,
            "wins": s.wins,
            "draws": s.draws,
            "losses": s.losses,
            "goals_for": s.goals_for,
            "goals_against": s.goals_against,
            "goal_difference": s.goal_difference,
            "points": s.points,
        }
        for s in standings
    ]


# ─── Predictions ──────────────────────────────────────────────────────────────

@router.get("/predict/task/{task_id}")
def get_predict_task_status(task_id: str):
    """Poll status prediksi background task."""
    with _predict_tasks_lock:
        task = _predict_tasks.get(task_id)

    if not task:
        raise HTTPException(status_code=404, detail="Task tidak ditemukan atau sudah expired")

    if task["status"] == "processing":
        return {
            "status": "processing",
            "elapsed_seconds": int(time.time() - task["started_at"]),
            "match_id": task["match_id"],
        }
    if task["status"] == "done":
        return {"status": "done", "result": task["result"], "match_id": task["match_id"]}

    return {"status": "error", "error": task["error"], "match_id": task["match_id"]}


@router.get("/predict/task/{task_id}/logs")
def stream_predict_logs(task_id: str):
    """SSE endpoint — stream token Ollama secara realtime ke client."""
    def generate():
        with _predict_tasks_lock:
            task = _predict_tasks.get(task_id)
        if not task:
            yield "data: __DONE__\n\n"
            return

        log_q = task.get("log_queue")
        if not log_q:
            yield "data: __DONE__\n\n"
            return

        while True:
            try:
                msg = log_q.get(timeout=1.0)
                if msg is None:  # sentinel — LLM selesai
                    yield "data: __DONE__\n\n"
                    return
                # Escape newlines agar valid SSE (multi-data lines)
                safe = msg.replace("\n", "\\n")
                yield f"data: {safe}\n\n"
            except _queue_module.Empty:
                with _predict_tasks_lock:
                    t = _predict_tasks.get(task_id)
                if not t or t["status"] in ("done", "error"):
                    yield "data: __DONE__\n\n"
                    return

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/predict/{match_id}")
def predict(match_id: int, model: str = _DEFAULT_MODEL, backtest: bool = False, use_llm_turn1: bool | None = None):
    """
    Submit prediksi sebagai background task.
    backtest=true: izinkan predict finished match, hasil evaluasi disertakan saat done.
    use_llm_turn1: default ikut backtest flag — backtest=True → LLM off, backtest=False → LLM on.
                   Override eksplisit dengan use_llm_turn1=true/false.
    Langsung return task_id, client polling GET /predict/task/{task_id}.
    """
    # Default: LLM on untuk generate normal, off untuk backtest (kecepatan)
    if use_llm_turn1 is None:
        use_llm_turn1 = not backtest
    _cleanup_old_tasks()
    task_id = str(uuid.uuid4())
    with _predict_tasks_lock:
        _predict_tasks[task_id] = {
            "status": "processing",
            "result": None,
            "error": None,
            "started_at": time.time(),
            "match_id": match_id,
            "backtest": backtest,
            "log_queue": _queue_module.Queue(),
        }
    _predict_executor.submit(_run_predict_task, task_id, match_id, model, backtest, use_llm_turn1)
    return {"task_id": task_id, "status": "processing", "backtest": backtest, "use_llm_turn1": use_llm_turn1}


@router.get("/odds/{match_id}")
def get_match_odds(match_id: int, db: Session = Depends(get_db)):
    """Return odds dan value bets untuk satu match."""
    raw   = get_raw_odds(match_id, db)
    summary = get_odds_summary(match_id, db)

    # Value bets dari prediction yang sudah tersimpan
    preds = db.query(Prediction).filter(
        Prediction.match_id == match_id,
        Prediction.is_value_bet == True,  # noqa: E712
    ).all()
    value_bets = [
        {
            "type":          p.prediction_type,
            "value":         p.prediction_value,
            "confidence":    p.confidence,
            "implied_prob":  p.market_implied_prob,
            "edge_pct":      round(p.value_bet_edge * 100, 1) if p.value_bet_edge else None,
        }
        for p in preds
    ]

    return {
        "match_id": match_id,
        "odds":     raw,
        "summary":  summary,
        "value_bets": value_bets,
    }


@router.get("/value-bets")
def get_value_bets(
    status: str = "all",
    min_edge: float = 0.0,
    limit: int = 100,
    db: Session = Depends(get_db),
):
    """Return semua value bets dengan konteks match."""
    from datetime import timedelta

    q = (
        db.query(Prediction, Match)
        .join(Match, Prediction.match_id == Match.id)
        .filter(
            Prediction.is_value_bet == True,  # noqa: E712
            Prediction.value_bet_edge >= min_edge,
        )
    )
    if status == "scheduled":
        q = q.filter(Match.status == "scheduled")
    elif status == "finished":
        q = q.filter(Match.status == "finished")

    rows = (
        q.order_by(Prediction.value_bet_edge.desc())
        .limit(limit)
        .all()
    )

    result = []
    for p, m in rows:
        result.append({
            "match_id":    m.id,
            "home_team":   m.home_team,
            "away_team":   m.away_team,
            "league":      m.league,
            "match_date":  m.match_date.isoformat() if m.match_date else None,
            "status":      m.status,
            "home_score":  m.home_score,
            "away_score":  m.away_score,
            "type":        p.prediction_type,
            "value":       p.prediction_value,
            "confidence":  p.confidence,
            "implied_prob":p.market_implied_prob,
            "edge_pct":    round(p.value_bet_edge * 100, 1) if p.value_bet_edge else None,
            "model_prob":  round((p.confidence or 0) * 100, 1),
        })

    return {"total": len(result), "items": result}


@router.post("/scrape/odds/all")
def scrape_odds_all(
    days_ahead: int = 7,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
):
    """Fetch odds untuk semua scheduled matches dalam X hari ke depan."""
    cutoff  = _now_wib() + timedelta(days=days_ahead)
    matches = db.query(Match).filter(
        Match.status == "scheduled",
        Match.match_date <= cutoff,
    ).all()
    match_ids = [m.id for m in matches]

    def _run_all():
        for mid in match_ids:
            _run_odds_scrape(mid)

    if background_tasks:
        background_tasks.add_task(_run_all)
    else:
        _run_all()

    return {"message": f"Scraping odds untuk {len(match_ids)} matches dimulai"}


@router.post("/scrape/sofascore/stats/all")
def trigger_sofascore_all_stats(background_tasks: BackgroundTasks):
    """Scrape statistik tim dari Sofascore untuk semua liga (background task)."""
    background_tasks.add_task(_save_all_sofascore_stats)
    return {"message": f"Sofascore team stats scraping semua {len(SOFASCORE_LEAGUES)} liga dimulai"}


@router.post("/scrape/sofascore/stats/uefa-feeders")
def trigger_sofascore_uefa_feeders(background_tasks: BackgroundTasks):
    """Scrape statistik tim liga domestik Eropa (feeder UEFA) — lebih cepat dari /all."""
    valid = [l for l in _UEFA_DOMESTIC_LEAGUES if l in SOFASCORE_LEAGUES]
    background_tasks.add_task(_save_uefa_feeder_stats, valid)
    return {"message": f"Scraping {len(valid)} liga domestik UEFA dimulai", "leagues": valid}


@router.get("/scrape/sofascore/stats/continents")
def get_continents_info():
    """Info liga per benua yang tersedia untuk scraping."""
    result = {}
    for continent, leagues in LEAGUES_BY_CONTINENT.items():
        valid = [l for l in leagues if l in SOFASCORE_LEAGUES]
        result[continent] = {"count": len(valid), "leagues": valid}
    return result


@router.post("/scrape/sofascore/stats/continent/{continent}")
def trigger_sofascore_continent_stats(continent: str, background_tasks: BackgroundTasks):
    """Scrape statistik tim untuk semua liga di satu benua."""
    continent = continent.lower()
    if continent not in LEAGUES_BY_CONTINENT:
        raise HTTPException(
            status_code=400,
            detail=f"Benua '{continent}' tidak valid. Pilihan: {list(LEAGUES_BY_CONTINENT.keys())}",
        )
    valid = [l for l in LEAGUES_BY_CONTINENT[continent] if l in SOFASCORE_LEAGUES]
    background_tasks.add_task(_save_uefa_feeder_stats, valid)
    return {"message": f"Scraping {len(valid)} liga ({continent}) dimulai", "leagues": valid}


@router.post("/scrape/sofascore/stats/continents/all")
def trigger_sofascore_all_continents(background_tasks: BackgroundTasks):
    """Scrape statistik tim untuk semua benua (europe + asia + americas)."""
    valid = []
    for leagues in LEAGUES_BY_CONTINENT.values():
        valid.extend([l for l in leagues if l in SOFASCORE_LEAGUES and l not in valid])
    background_tasks.add_task(_save_uefa_feeder_stats, valid)
    return {"message": f"Scraping {len(valid)} liga (semua benua) dimulai", "leagues": valid}


@router.post("/scrape/sofascore/stats/{league}")
def trigger_sofascore_team_stats(
    league: str,
    background_tasks: BackgroundTasks,
):
    """Scrape statistik tim dari Sofascore untuk satu liga (background task)."""
    if league not in SOFASCORE_LEAGUES:
        raise HTTPException(
            status_code=400,
            detail=f"League '{league}' tidak tersedia. Pilihan: {list(SOFASCORE_LEAGUES.keys())}",
        )
    background_tasks.add_task(_save_sofascore_team_stats, league)
    return {"message": f"Sofascore team stats scraping untuk {league} dimulai"}


@router.post("/scrape/sofascore/compute-xg-all")
def compute_xg_all_leagues(db: Session = Depends(get_db)):
    """
    Aggregate xG venue split + var_goals dari MatchStatistics → TeamStats
    untuk semua liga yang sudah punya data di MatchStatistics.
    Tidak scrape apapun — hanya recompute dari data yang sudah ada.
    """
    leagues = [
        row[0] for row in
        db.query(Match.league)
        .join(MatchStatistics, Match.id == MatchStatistics.match_id)
        .filter(MatchStatistics.home_xg.isnot(None))
        .distinct()
        .all()
    ]
    if not leagues:
        return {"message": "Tidak ada MatchStatistics dengan xG di DB", "leagues": [], "teams_updated": 0}

    total = 0
    results = {}
    for league in sorted(leagues):
        n = _compute_venue_xg_from_stats(league, db)
        results[league] = n
        total += n
        logger.info(f"[ComputeXG] {league}: {n} teams updated")

    return {"leagues_processed": len(leagues), "teams_updated": total, "detail": results}


@router.post("/scrape/sofascore/{match_id}")
def scrape_sofascore_match(match_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Scrape lineup, statistik, H2H dari Sofascore untuk satu match."""
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")
    background_tasks.add_task(_run_sofascore_scrape, match_id)
    return {
        "status": "started",
        "match_id": match_id,
        "match": f"{match.home_team} vs {match.away_team}",
    }


@router.get("/scrape/sofascore/{match_id}")
def get_sofascore_lineup(match_id: int, db: Session = Depends(get_db)):
    """Ambil data lineup Sofascore yang sudah discrape untuk satu match."""
    import json as _json
    lineup = db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()
    if not lineup:
        return {"match_id": match_id, "lineup": None}
    return {
        "match_id": match_id,
        "sofascore_event_id": lineup.sofascore_event_id,
        "home_formation": lineup.home_formation,
        "away_formation": lineup.away_formation,
        "home_starting":  _json.loads(lineup.home_starting  or "[]"),
        "away_starting":  _json.loads(lineup.away_starting  or "[]"),
        "home_missing":   _json.loads(lineup.home_missing   or "[]"),
        "away_missing":   _json.loads(lineup.away_missing   or "[]"),
        "home_manager":   lineup.home_manager,
        "away_manager":   lineup.away_manager,
        "h2h":            _json.loads(lineup.h2h_data) if lineup.h2h_data else None,
        "scraped_at":     lineup.scraped_at.isoformat() if lineup.scraped_at else None,
    }


@router.post("/scrape/h2h/{match_id}")
def scrape_h2h_match(match_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Scrape H2H data dari Sofascore untuk satu match (dedicated, terpisah dari lineup)."""
    lineup = db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()
    if not lineup or not lineup.sofascore_event_id:
        raise HTTPException(status_code=400, detail="Scrape lineup dulu untuk mendapatkan sofascore_event_id")
    background_tasks.add_task(_run_h2h_scrape, match_id, lineup.sofascore_event_id)
    return {"status": "started", "match_id": match_id, "event_id": lineup.sofascore_event_id}


def _save_h2h_to_headtohead(h2h_data: dict, db) -> int:
    """Upsert H2H meeting events from parsed Sofascore H2H into HeadToHead table.
    Returns count of rows inserted."""
    from datetime import datetime as _dt
    count = 0
    for ev in h2h_data.get("events", []):
        home = ev.get("home_team", "")
        away = ev.get("away_team", "")
        date_str = ev.get("match_date")
        if not home or not away:
            continue
        match_date = None
        if date_str:
            try:
                match_date = _dt.strptime(date_str, "%Y-%m-%d")
            except ValueError:
                pass
        existing = db.query(HeadToHead).filter(
            HeadToHead.home_team == home,
            HeadToHead.away_team == away,
            HeadToHead.match_date == match_date,
        ).first()
        if not existing:
            db.add(HeadToHead(
                home_team=home,
                away_team=away,
                match_date=match_date,
                home_score=ev.get("home_score"),
                away_score=ev.get("away_score"),
                competition=ev.get("competition"),
            ))
            count += 1
    if count:
        db.commit()
    return count


def _run_h2h_scrape(match_id: int, event_id: int):
    """Background task: scrape H2H → update h2h_data di MatchLineup."""
    import json as _json
    from backend.models.database import SessionLocal
    from backend.scraper.sofascore import scrape_h2h

    db = SessionLocal()
    try:
        logger.info(f"[H2H] Scraping H2H untuk match {match_id} (event {event_id})...")
        h2h = scrape_h2h(event_id)
        events_count = len(h2h.get("events", []))
        home_form_count = len(h2h.get("home_form", []))
        away_form_count = len(h2h.get("away_form", []))
        logger.info(f"[H2H] Hasil: {h2h.get('home_wins')}W-{h2h.get('draws')}D-{h2h.get('away_wins')}L, events={events_count}, home_form={home_form_count}, away_form={away_form_count}")

        lineup = db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()
        if not lineup:
            logger.warning(f"[H2H] Lineup tidak ditemukan untuk match {match_id}")
            return
        lineup.h2h_data = _json.dumps(h2h, ensure_ascii=False)
        db.commit()
        logger.info(f"[H2H] Saved h2h_data untuk match {match_id}")

        # Populate HeadToHead table for prediction_service
        inserted = _save_h2h_to_headtohead(h2h, db)
        logger.info(f"[H2H] HeadToHead table: {inserted} rows inserted")
    except Exception as e:
        logger.error(f"[H2H] Error scraping H2H match {match_id}: {e}", exc_info=True)
    finally:
        db.close()


def _run_sofascore_scrape(match_id: int):
    """Background task: find Sofascore event ID → scrape → simpan ke MatchLineup."""
    import json as _json
    from backend.models.database import SessionLocal
    from backend.scraper.sofascore import find_and_scrape

    db = SessionLocal()
    try:
        match = db.query(Match).filter(Match.id == match_id).first()
        if not match or not match.match_date:
            logger.warning(f"[Sofascore] Match {match_id} tidak ditemukan atau tidak punya tanggal")
            return

        # Cek cache event_id di MatchLineup
        cached_lineup = db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()
        cached_event_id = cached_lineup.sofascore_event_id if cached_lineup else None

        if not cached_event_id:
            logger.info(f"[Sofascore] Mencari event ID untuk {match.home_team} vs {match.away_team}...")

        # Satu browser session: cari event ID + scrape data sekaligus (menghindari ECONNRESET)
        # Pass tournament_id agar missing players bisa di-enrich dengan season stats
        tournament_id = SOFASCORE_LEAGUES.get(match.league)
        event_id, data = find_and_scrape(
            match.home_team, match.away_team, match.match_date,
            known_event_id=cached_event_id,
            tournament_id=tournament_id,
        )

        if not event_id:
            logger.warning(f"[Sofascore] Event ID tidak ditemukan untuk match {match_id}")
            return

        logger.info(f"[Sofascore] Scraping selesai untuk event {event_id}...")

        lineups = data.get("lineups", {})
        home_l  = lineups.get("home", {})
        away_l  = lineups.get("away", {})

        # 3. Upsert ke MatchLineup
        lineup = db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()
        if not lineup:
            lineup = MatchLineup(match_id=match_id)
            db.add(lineup)

        lineup.sofascore_event_id = event_id
        lineup.home_formation = home_l.get("formation")
        lineup.away_formation = away_l.get("formation")
        lineup.home_starting  = _json.dumps(home_l.get("starting", []),  ensure_ascii=False)
        lineup.away_starting  = _json.dumps(away_l.get("starting", []),  ensure_ascii=False)
        lineup.home_missing   = _json.dumps(home_l.get("missing",  []),  ensure_ascii=False)
        lineup.away_missing   = _json.dumps(away_l.get("missing",  []),  ensure_ascii=False)
        lineup.home_manager   = home_l.get("manager")
        lineup.away_manager   = away_l.get("manager")
        lineup.h2h_data       = _json.dumps(data.get("h2h", {}), ensure_ascii=False)
        lineup.scraped_at     = datetime.utcnow()
        db.commit()

        # Populate HeadToHead table for prediction_service
        h2h_inserted = _save_h2h_to_headtohead(data.get("h2h", {}), db)
        if h2h_inserted:
            logger.info(f"[Sofascore] HeadToHead table: {h2h_inserted} H2H rows inserted for match {match_id}")

        home_xi_count  = len(home_l.get("starting", []))
        away_xi_count  = len(away_l.get("starting", []))
        home_miss      = len(home_l.get("missing", []))
        away_miss      = len(away_l.get("missing", []))
        logger.info(
            f"[Sofascore] Saved: {match.home_team} {home_l.get('formation')} "
            f"(XI:{home_xi_count}, absen:{home_miss}) vs "
            f"{match.away_team} {away_l.get('formation')} "
            f"(XI:{away_xi_count}, absen:{away_miss})"
        )

        # Fallback FotMob: jika Sofascore belum punya lineup (terlalu awal)
        if not home_l.get("formation") and not away_l.get("formation"):
            logger.info(f"[Sofascore] Lineup kosong → fallback ke FotMob last starting lineup...")
            try:
                from backend.scraper.fotmob import get_last_lineup
                fb_home, fb_away = get_last_lineup(match.home_team, match.away_team)
                if fb_home or fb_away:
                    if fb_home and fb_home.get("starting"):
                        lineup.home_formation = fb_home.get("formation")
                        lineup.home_starting  = _json.dumps(fb_home["starting"], ensure_ascii=False)
                    if fb_away and fb_away.get("starting"):
                        lineup.away_formation = fb_away.get("formation")
                        lineup.away_starting  = _json.dumps(fb_away["starting"], ensure_ascii=False)
                    db.commit()
                    logger.info(
                        f"[FotMob] Fallback saved: "
                        f"{match.home_team} [{lineup.home_formation}] | "
                        f"{match.away_team} [{lineup.away_formation}]"
                    )
                else:
                    logger.info(f"[FotMob] Lineup juga tidak tersedia di FotMob")
            except Exception as e:
                logger.warning(f"[FotMob] Fallback gagal: {e}")

        # Simpan MatchStatistics (termasuk xG) dari match yang baru selesai
        stat_data = data.get("statistics", {})
        if stat_data:
            ms = db.query(MatchStatistics).filter(MatchStatistics.match_id == match_id).first()
            if not ms:
                ms = MatchStatistics(match_id=match_id)
                db.add(ms)
            ms.home_possession      = stat_data.get("home_possession")
            ms.away_possession      = stat_data.get("away_possession")
            ms.home_shots           = stat_data.get("home_shots")
            ms.away_shots           = stat_data.get("away_shots")
            ms.home_shots_on_target = stat_data.get("home_shots_on_target")
            ms.away_shots_on_target = stat_data.get("away_shots_on_target")
            ms.home_corners         = stat_data.get("home_corners")
            ms.away_corners         = stat_data.get("away_corners")
            ms.home_yellow_cards    = stat_data.get("home_yellow_cards")
            ms.away_yellow_cards    = stat_data.get("away_yellow_cards")
            ms.home_red_cards       = stat_data.get("home_red_cards")
            ms.away_red_cards       = stat_data.get("away_red_cards")
            ms.home_passes          = stat_data.get("home_passes")
            ms.away_passes          = stat_data.get("away_passes")
            ms.home_pass_accuracy   = stat_data.get("home_pass_accuracy")
            ms.away_pass_accuracy   = stat_data.get("away_pass_accuracy")
            ms.home_tackles         = stat_data.get("home_tackles")
            ms.away_tackles         = stat_data.get("away_tackles")
            ms.home_fouls           = stat_data.get("home_fouls")
            ms.away_fouls           = stat_data.get("away_fouls")
            ms.home_xg              = stat_data.get("home_xg")
            ms.away_xg              = stat_data.get("away_xg")
            db.commit()
            logger.info(
                f"[Sofascore] MatchStatistics saved for match {match_id} "
                f"(xG: {stat_data.get('home_xg')} - {stat_data.get('away_xg')})"
            )

        # Simpan odds yang di-fetch dalam sesi yang sama
        odds_markets = data.get("odds", [])
        if odds_markets:
            saved_odds = save_odds_from_markets(match_id, odds_markets, db)
            if saved_odds:
                detect_value_bets(match_id, db)
            logger.info(f"[Sofascore] Odds saved: {saved_odds} markets untuk match {match_id}")
        else:
            logger.info(f"[Sofascore] Tidak ada odds yang di-fetch untuk match {match_id}")

    except Exception as e:
        logger.error(f"[Sofascore] Error scraping match {match_id}: {e}", exc_info=True)
    finally:
        db.close()


# ─── Forebet Scraper ──────────────────────────────────────────────────────────

from pydantic import BaseModel

class ForebetUrlBody(BaseModel):
    url: str

class WhoScoredUrlBody(BaseModel):
    url: str


@router.post("/scrape/forebet/auto")
def scrape_forebet_auto(
    days_ahead: int = 0,
    days_from: int = 0,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
):
    """
    Auto-discover Forebet URLs untuk upcoming matches dan langsung scrape datanya.
    Scrape halaman tanggal Forebet, fuzzy-match ke fixtures ESPN di DB,
    simpan forebet_url + forebet_data per match yang cocok.
    days_from=0 → hari ini, days_from=1 → besok.
    """
    today = _now_wib().date()
    dates = [str(today + timedelta(days=days_from + i)) for i in range(days_ahead + 1)]

    task_id = str(uuid.uuid4())
    _forebet_auto_tasks[task_id] = {
        "status":     "processing",
        "started_at": time.time(),
        "dates":      dates,
        "total":      0,
        "matched":    0,
        "scraped":    0,
        "failed":     0,
        "details":    [],
    }
    background_tasks.add_task(_run_forebet_auto, task_id, dates)
    return {"task_id": task_id, "status": "processing", "dates": dates}


@router.get("/scrape/forebet/auto/task/{task_id}")
def get_forebet_auto_task(task_id: str):
    """Poll status forebet auto-scrape."""
    task = _forebet_auto_tasks.get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task tidak ditemukan")
    return task


@router.post("/scrape/forebet/{match_id}")
def scrape_forebet_match(
    match_id: int,
    body: ForebetUrlBody,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Scrape prediksi Forebet untuk satu match (background task)."""
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")

    # Simpan URL ke DB langsung
    match.forebet_url = body.url
    db.commit()

    background_tasks.add_task(_run_forebet_scrape, match_id, body.url)
    return {
        "status":   "started",
        "match_id": match_id,
        "match":    f"{match.home_team} vs {match.away_team}",
        "url":      body.url,
    }


@router.get("/scrape/forebet/{match_id}")
def get_forebet_data(match_id: int, db: Session = Depends(get_db)):
    """Ambil data Forebet yang sudah discrape untuk satu match."""
    import json as _json
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")
    return {
        "match_id":     match_id,
        "forebet_url":  match.forebet_url,
        "forebet_data": _json.loads(match.forebet_data) if match.forebet_data else None,
    }


def _run_forebet_scrape(match_id: int, url: str):
    """Background task: scrape Forebet → simpan ke Match.forebet_data."""
    import json as _json
    from backend.models.database import SessionLocal
    from backend.scraper.forebet import scrape_forebet

    db = SessionLocal()
    try:
        logger.info(f"[Forebet] Scraping match {match_id}: {url}")
        data = scrape_forebet(url)

        if "error" in data:
            logger.error(f"[Forebet] Scrape error match {match_id}: {data['error']}")
            return

        match = db.query(Match).filter(Match.id == match_id).first()
        if match:
            match.forebet_url  = url
            match.forebet_data = _json.dumps(data, ensure_ascii=False)
            db.commit()
            logger.info(f"[Forebet] Saved match {match_id}: prob={data.get('prob_home')}/{data.get('prob_draw')}/{data.get('prob_away')}")
    except Exception as e:
        logger.error(f"[Forebet] Error match {match_id}: {e}", exc_info=True)
    finally:
        db.close()


def _run_forebet_auto(task_id: str, dates: list[str]):
    """
    Background task: single browser session — discover + scrape semua match sekaligus.
    """
    import json as _json
    import asyncio
    from rapidfuzz import fuzz
    from backend.models.database import SessionLocal
    from backend.scraper.forebet import _auto_scrape_async

    # Nama lama/alternatif di Forebet → nama ESPN di DB
    _FOREBET_ALIASES: dict[str, str] = {
        # ── India (ISL) ────────────────────────────────────────────────────────
        "minerva punjab":      "punjab fc",
        "minerva punjab fc":   "punjab fc",
        "goa":                 "fc goa",
        "mumbai":              "mumbai city fc",
        "chennaiyin":          "chennaiyin fc",
        "bengaluru":           "bengaluru fc",
        "kerala blasters":     "kerala blasters fc",
        "east bengal":         "sc east bengal",
        "neufc":               "northeast united fc",
        "northeast united":    "northeast united fc",
        "mohammedan":          "mohammedan sc",
        "jamshedpur":          "jamshedpur fc",
        # ── Bundesliga ─────────────────────────────────────────────────────────
        "union berlin":        "1. fc union berlin",
        "hamburger sv":        "hamburg sv",
        "borussia m'gladbach": "borussia mönchengladbach",
        "köln":                "köln",
        "st pauli":            "st. pauli",
        "heidenheim":          "1. fc heidenheim 1846",
        "hoffenheim":          "tsg hoffenheim",
        "stuttgart":           "vfb stuttgart",
        "freiburg":            "sc freiburg",
        "wolfsburg":           "vfl wolfsburg",
        "augsburg":            "fc augsburg",
        # ── Premier League ─────────────────────────────────────────────────────
        "man utd":             "manchester united",
        "man city":            "manchester city",
        "tottenham":           "tottenham hotspur",
        "wolves":              "wolverhampton wanderers",
        "newcastle":           "newcastle united",
        "west ham":            "west ham united",
        "nottm forest":        "nottingham forest",
        "sheffield utd":       "sheffield united",
        "afc bournemouth":     "bournemouth",
        "brighton":            "brighton & hove albion",
        "leicester":           "leicester city",
        "luton":               "luton town",
        # ── La Liga ────────────────────────────────────────────────────────────
        "atletico madrid":     "atlético madrid",
        "alaves":              "alavés",
        "betis":               "real betis",
        "celta vigo":          "celta vigo",
        "sociedad":            "real sociedad",
        "athletic bilbao":     "athletic club",
        # ── Serie A ────────────────────────────────────────────────────────────
        "inter":               "internazionale",
        "inter milan":         "internazionale",
        "roma":                "as roma",
        "verona":              "hellas verona",
        "parma":               "parma",
        # ── Ligue 1 ────────────────────────────────────────────────────────────
        "paris sg":            "paris saint-germain",
        "psg":                 "paris saint-germain",
        "paris saint germain": "paris saint-germain",
        "marseille":           "marseille",
        "lyon":                "lyon",
        "rennes":              "stade rennais",
        "monaco":              "as monaco",
        "le havre":            "le havre ac",
        # ── Eredivisie ─────────────────────────────────────────────────────────
        "ajax":                "ajax amsterdam",
        "psv":                 "psv eindhoven",
        "feyenoord":           "feyenoord rotterdam",
        "az":                  "az alkmaar",
        # ── Argentina ──────────────────────────────────────────────────────────
        "ca aldosivi":         "aldosivi",
        "ca huracán":          "huracán",
        "ca huracan":          "huracán",
        "ca independiente":    "independiente",
        "ca tigre":            "tigre",
        "ca san lorenzo":      "san lorenzo",
        "ca river plate":      "river plate",
        "ca boca juniors":     "boca juniors",
        "ca racing club":      "racing club",
        "ca lanus":            "lanús",
        "ca rosario central":  "rosario central",
        "ca talleres":         "talleres (córdoba)",
        # ── Austrian Bundesliga ────────────────────────────────────────────────
        "sturm graz":          "sk sturm graz",
        "rapid wien":          "rapid vienna",
        "austria wien":        "austria vienna",
        "hartberg":            "tsv hartberg",
        "scr altach":          "sc rheindorf altach",
        "wsg tirol":           "wsg swarovski tirol",
        "sv ried":             "sv josko ried",
        "wolfsberger ac":      "wolfsberger",
        "blau weiss linz":     "fc blau-weiß linz",
        # ── 2. Bundesliga ──────────────────────────────────────────────────────
        "darmstadt":           "sv darmstadt 98",
        "paderborn":           "sc paderborn 07",
        "hertha":              "hertha berlin",
        "bochum":              "vfl bochum",
        "nürnberg":            "1. fc nürnberg",
        "braunschweig":        "tsv eintracht braunschweig",
        "greuther fürth":      "spvgg greuther fürth",
        "magdeburg":           "1. fc magdeburg",
        "sv elversberg":       "sv 07 elversberg",
        # ── Brazilian Serie A ──────────────────────────────────────────────────
        "rb bragantino":       "red bull bragantino",
        "atlético pr":         "athletico-pr",
        "atletico pr":         "athletico-pr",
        "atlético mineiro":    "atlético-mg",
        "atletico mineiro":    "atlético-mg",
        "mirassol sp":         "mirassol",
        "chapecoense sc":      "chapecoense",
        "remo pa":             "remo",
        # ── MLS ───────────────────────────────────────────────────────────────
        "los angeles fc":      "lafc",
        "los angeles galaxy":  "la galaxy",
        "saint louis city":    "st. louis city sc",
        "new york red bulls":  "red bull new york",
        "montreal impact":     "cf montréal",
        "san diego":           "san diego fc",
        "dc united":           "d.c. united",
        "chicago fire":        "chicago fire fc",
        "seattle sounders":    "seattle sounders fc",
        "houston dynamo":      "houston dynamo fc",
        "atlanta united":      "atlanta united fc",
        # ── Championship ──────────────────────────────────────────────────────
        "qpr":                 "queens park rangers",
        "west bromwich":       "west bromwich albion",
        "wrexham fc":          "wrexham",
        # ── Süper Lig ──────────────────────────────────────────────────────────
        "basaksehir":          "istanbul basaksehir",
        "kasımpasa sk":        "kasimpasa",
        "kasimpasa sk":        "kasimpasa",
        "fenerbahçe":          "fenerbahce",
        "beşiktaş":            "besiktas",
        "gaziantep":           "gaziantep fk",
        # ── Serie B ───────────────────────────────────────────────────────────
        "fc südtirol":         "suditrol",
        "fc sudtirol":         "suditrol",
        "padova calcio":       "padova",
        "carrarese calcio":    "carrarese",
        "mantova fc":          "mantova",
        "as bari":             "bari",
        # ── La Liga 2 ─────────────────────────────────────────────────────────
        "cd castellon":        "castellón",
        "albacete balompie":   "albacete",
        "real sociedad b":     "real sociedad ii",
        "málaga cf":           "málaga",
        "ud almería":          "almería",
        "cadiz":               "cádiz",
        "leganes":             "leganés",
        # ── Danish Superliga ───────────────────────────────────────────────────
        "agf aarhus":          "agf",
        "sonderjyske":         "sønderjyske fodbold",
        "midtjylland":         "fc midtjylland",
        "brøndby":             "brøndby if",
        "odense bk":           "odense boldklub",
        "silkeborg":           "silkeborg if",
        "vejle bk":            "vejle boldklub",
        "københavn":           "f.c. københavn",
        "kobenhavn":           "f.c. københavn",
        "fc copenhagen":       "f.c. københavn",
        # ── Scottish Premiership ───────────────────────────────────────────────
        "hearts":              "heart of midlothian",
        "falkirk fc":          "falkirk",
        # ── Pro League (Belgium) ───────────────────────────────────────────────
        "union saint-gilloise":"union st.-gilloise",
        "sint-truiden":        "sint-truidense",
        "gent":                "kaa gent",
        "standard liège":      "standard liege",
        "standard liege":      "standard liege",
        "westerlo":            "kvc westerlo",
        "royal antwerp":       "antwerp",
        "sporting charleroi":  "royal charleroi sc",
        "cercle brugge":       "cercle brugge ksv",
        "zulte waregem":       "zulte-waregem",
        # ── J League (Japan) ───────────────────────────────────────────────────
        "tokyo verdy":         "tokyo verdy 1969",
        "yokohama marinos":    "yokohama f. marinos",
        "jef united chiba":    "jef united ichihara-chiba",
        "sanfrecce":           "sanfrecce hiroshima",
        "mito hollyhock":      "mito hollyhock",
        # ── Primeira Liga (Portugal) ───────────────────────────────────────────
        "porto":               "fc porto",
        "sl benfica":          "benfica",
        "sporting braga":      "braga",
        "gd estoril":          "estoril",
        "vitória":             "vitória de guimaraes",
        "vitoria":             "vitória de guimaraes",
        "fc alverca":          "alverca",
        "estrela amadora":     "estrela",
        "nacional madeira":    "c.d. nacional",
        "moreirense fc":       "moreirense",
        "casa pia ac":         "casa pia",
        "cd tondela":          "tondela",
        "fc famalicão":        "fc famalicao",
        # ── Russian Premier League ─────────────────────────────────────────────
        "fk krasnodar":        "krasnodar",
        "zenit":               "zenit st petersburg",
        "dynamo moscow":       "dinamo moscow",
        "fk rostov":           "rostov",
        "fk orenburg":         "gazovik orenburg",
        "fk nizhny novgorod":  "nizhny novgorod",
        "pfc sochi":           "sochi",
        "fc dynamo makhachkala":"dynamo makhachkala",
        "akron togliatti":     "akron tolyatti",
        # ── Ligue 2 ────────────────────────────────────────────────────────────
        "red star":            "red star fc 93",
        "reims":               "stade de reims",
        "clermont":            "clermont foot",
        "as nancy":            "as nancy lorraine",
        "saint-etienne":       "saint-étienne",
        "sc bastia":           "bastia",
        "amiens":              "sc amiens",
        "le mans fc":          "le mans",
        # ── Eliteserien (Norway) ───────────────────────────────────────────────
        "valerenga":           "vålerenga",
        "sarpsborg 08":        "sarpsborg fk",
        "brann":               "sk brann",
        "rosenborg bk":        "rosenborg",
        "aalesund fk":         "aalesund",
        # ── Super League (Greece) ──────────────────────────────────────────────
        "paok":                "paok salonika",
        "olympiacos fc":       "olympiacos",
        "aek":                 "aek athens",
        "aris salonica":       "aris",
        "atromitos fc":        "atromitos",
        "ofi creta":           "ofi crete",
        "ae larisa":           "larissa fc",
        "panserraikos":        "panserraikos fc",
        # ── Brazilian Serie B ──────────────────────────────────────────────────
        "novorizontino sp":    "novorizontino",
        "crb al":              "crb",
        "avai fc":             "avaí",
        "atlético go":         "atlético goianiense",
        "atletico go":         "atlético goianiense",
        "vila nova fc":        "vila nova",
        "athletic club mg":    "athletic",
        "botafogo sp":         "botafogo-sp",
        # ── Chinese Super League ───────────────────────────────────────────────
        "chengdu qianbao":     "chengdu rongcheng",
        "shandong luneng":     "shandong taishan",
        "henan jianye":        "henan songshan longmen",
        "shenyang city":       "liaoning tieren",
        "dalian zhixing":      "dalian yingbo",
        "zhejiang fc":         "zhejiang professional fc",
        "shanghai sipg":       "shanghai port",
        "qingdao jonoon":      "qingdao hainiu",
        "tianjin teda":        "tianjin jinmen tiger",
        "chongqing tongliang": "chongqing tonglianglong",
        # ── Colombian Primera A ────────────────────────────────────────────────
        "junior barranquilla": "atlético junior",
        "atlético bucaramanga":"bucaramanga",
        "atletico bucaramanga":"bucaramanga",
        "rionegro águilas":    "águilas doradas",
        "rionegro aguilas":    "águilas doradas",
        "llaneros fc (col)":   "llaneros",
        "fortaleza (col)":     "fortaleza ceif",
        "ind santa fe":        "independiente santa fe",
        "ind medellin":        "independiente medellín",
        "independiente medellin": "independiente medellín",
        # ── Chilean Primera División ───────────────────────────────────────────
        "o higgins":           "o'higgins",
        # ── Uruguayan Primera ──────────────────────────────────────────────────
        "racing club (uru)":   "racing (montevideo)",
        "cd maldonado":        "deportivo maldonado",
        "ca torque":           "montevideo city torque",
        "montevideo wanderers":"wanderers",
        "danubio fc":          "danubio",
        "ca progreso":         "progreso",
        "albion fc (uru)":     "albion fc",
        "liverpool (uru)":     "liverpool",
        "nacional (uru)":      "nacional",
        "juventud lp":         "juventud",
        "ca cerro":            "cerro",
        # ── Paraguayan Primera División ────────────────────────────────────────
        "olimpia asunción":    "club olimpia",
        "olimpia asuncion":    "club olimpia",
        "nacional asunción":   "nacional",
        "nacional asuncion":   "nacional",
        "club rubio ñu":       "rubio ñú",
        "sportivo trinidense": "trinidense",
        "cs san lorenzo":      "sportivo san lorenzo",
        "club guaraní":        "guarani",
        "club guarani":        "guarani",
        # ── Venezuelan Primera División ────────────────────────────────────────
        "ucv fc":              "universidad central",
        "puerto cabello":      "academia puerto cabello",
        "rayo zuliano":        "deportivo rayo zuliano",
        "estudiantes fc":      "estudiantes de mérida",
        "caracas":             "caracas fc",
        "deportivo tachira":   "deportivo táchira",
        "metropolitanos":      "metropolitanos fc",
        "trujillanos fc":      "trujillanos",
        # ── Costa Rican Primera División ───────────────────────────────────────
        "cs cartaginés":       "cartagines",
        "cs cartaginês":       "cartagines",
        "cs herediano":        "herediano",
        "ld alajuelense":      "alajuelense",
        "sporting (crc)":      "sporting san josé",
        "guadalupe fc":        "guadalupe",
        "pérez zeledón":       "perez zeledon",
        "perez zeledon":       "perez zeledon",
        # ── Salvadoran Primera División ────────────────────────────────────────
        "inter f.a":           "internacional formando atletas",
        "cd águila":           "aguila",
        "cd aguila":           "aguila",
        "isidro metapán":      "metapan",
        "isidro metapan":      "metapan",
        "platense (slv)":      "c.d. platense",
        # ── Colombian Primera B ────────────────────────────────────────────────
        "envigado fc":         "envigado",
        "patriotas boyacá":    "patriotas",
        "patriotas boyaca":    "patriotas",
        "tigres fc (col)":     "tigres",
        "boca juniors cali":   "boca juniors de cali",
        # ── Argentine Primera Nacional ─────────────────────────────────────────
        "ca acassuso":         "acassuso",
        "colon santa fe":      "colón (santa fe)",
        "racing de cordoba":   "racing (córdoba)",
        "godoy cruz":          "godoy cruz antonio tomba",
        "mitre sde":           "mitre (santiago del estero)",
        "ciudad bolivar":      "ciudad de bolívar",
        "central norte salta": "central norte",
        "estudiantes bsas":    "estudiantes (buenos aires)",
        "gimnasia jujuy":      "gimnasia y esgrima (jujuy)",
        "san martin san juan":  "san martín (san juan)",
        "ca atlanta":          "atlanta",
        "ca güemes":           "güemes",
        "ca guemes":           "güemes",
        "quilmes ac":          "quilmes",
        "club almagro":        "almagro",
        "patronato paraná":    "patronato",
        "patronato parana":    "patronato",
        # ── Peruvian Liga 1 ────────────────────────────────────────────────────
        "cienciano":           "cienciano del cusco",
        "utc cajamarca":       "utc",
        "fbc melgar":          "melgar",
        "cd comerciantes":     "comerciantes unidos",
        "ucv moquegua":        "deportivo moquegua",
        # ── Ecuador LigaPro ────────────────────────────────────────────────────
        "ind del valle":       "independiente del valle",
        "libertad fc (ecu)":   "libertad (ecuador)",
        "univ católica quito": "universidad católica (quito)",
        "univ catolica quito": "universidad católica (quito)",
        "tecnico":             "técnico universitario",
        "ldu":                 "liga de quito",
        "sd aucas":            "aucas",
        "cs emelec":           "emelec",
        "guayaquil city":      "guayaquil city fc",
        "leones del norte":    "leones",
        # ── Thai League 1 ──────────────────────────────────────────────────────
        "port fc":             "port",
        "bangkok glass":       "bg pathum united",
        "prachuap":            "pt prachuap",
        "kanchanaburi fc":     "kanchanaburi power fc",
        "nakhonratchasima":    "nakhon ratchasima",
        "ratchaburi fc":       "ratchaburi mitrphol",
        # ── Mexican Liga Expansión ─────────────────────────────────────────────
        "monarcas morelia":    "atlético morelia",
        "tepatitlán de morelos": "tepatitlán fc",
        "tepatitlan de morelos": "tepatitlán fc",
        "atletico la paz":     "ca la paz",
        "cancun":              "cancún fc",
        "cd tapatio":          "tapatío",
        "zacatecas":           "mineros de zacatecas",
        "venados yucatán":     "venados fc",
        "venados yucatan":     "venados fc",
        # ── Malaysian Super League ─────────────────────────────────────────────
        "darul takzim":        "johor darul ta'zim",
        "pdrm fa":             "pdrm",
        # ── A-League ──────────────────────────────────────────────────────────
        "cc mariners":         "central coast mariners",
        "ws wanderers":        "western sydney wanderers",
        "auckland":            "auckland fc",
        "wellington phoenix":  "wellington phoenix fc",
        "melbourne city":      "melbourne city fc",
    }

    def _normalize(name: str) -> str:
        n = name.lower().strip()
        return _FOREBET_ALIASES.get(n, n)

    def _fuzzy_match(fb_home: str, fb_away: str, candidates: list) -> tuple | None:
        best_score, best = 0, None
        fh, fa = _normalize(fb_home), _normalize(fb_away)
        for m in candidates:
            sh = fuzz.WRatio(fh, _normalize(m.home_team))
            sa = fuzz.WRatio(fa, _normalize(m.away_team))
            if sh < 50 or sa < 50:
                continue
            score = (sh + sa) / 2
            if score < 80:
                continue
            # Tambahan: token_sort_ratio untuk reject false positive berbagi kata kunci
            # (e.g. "Minerva Punjab" vs "Punjab FC" — WRatio tinggi tapi TSR rendah)
            tsr_h = fuzz.token_sort_ratio(fh, _normalize(m.home_team))
            tsr_a = fuzz.token_sort_ratio(fa, _normalize(m.away_team))
            if (tsr_h + tsr_a) / 2 < 65:
                continue
            if score > best_score:
                best_score, best = score, m
        return (best, best_score) if best_score >= 80 else None

    db = SessionLocal()
    task = _forebet_auto_tasks[task_id]
    total_discovered = 0
    matched = 0
    scraped = 0
    failed  = 0
    details = []

    # Cache DB matches per tanggal (query sekali di awal)
    db_by_date: dict[str, list] = {}
    for date_str in dates:
        dt_start = datetime.strptime(date_str, "%Y-%m-%d")
        dt_end   = dt_start + timedelta(days=1)
        rows = db.query(Match).filter(
            Match.match_date >= dt_start,
            Match.match_date < dt_end,
            Match.status == "scheduled",
        ).all()
        db_by_date[date_str] = rows
        logger.info(f"[ForebetAuto] {date_str}: {len(rows)} scheduled matches in DB")

    def get_db_matches(date_str):
        return db_by_date.get(date_str, [])

    def on_match_found(fb, db_match, score):
        nonlocal matched
        matched += 1
        logger.info(
            f"[ForebetAuto] Matched [{score:.0f}%] "
            f"'{fb['home']} vs {fb['away']}' → '{db_match.home_team} vs {db_match.away_team}'"
        )
        task["matched"] = matched
        if db_match.forebet_data:
            details.append({"match_id": db_match.id, "status": "skipped",
                            "match": f"{db_match.home_team} vs {db_match.away_team}"})
            task["details"] = details
            return False  # skip scrape
        db_match.forebet_url = fb["href"]
        db.commit()
        return True  # proceed to scrape

    def on_scraped(db_match, data, fb, score):
        nonlocal scraped
        scraped += 1
        db_match.forebet_data = _json.dumps(data, ensure_ascii=False)
        db.commit()
        details.append({
            "match_id": db_match.id,
            "status":   "scraped",
            "match":    f"{db_match.home_team} vs {db_match.away_team}",
            "forebet":  f"{fb['home']} vs {fb['away']}",
            "score":    round(score),
            "prob":     f"{data.get('prob_home')}/{data.get('prob_draw')}/{data.get('prob_away')}",
        })
        task.update({"scraped": scraped, "details": details})
        logger.info(f"[ForebetAuto] Scraped {db_match.id}: {data.get('prob_home')}/{data.get('prob_draw')}/{data.get('prob_away')}")

    def on_failed(db_match, error):
        nonlocal failed
        failed += 1
        details.append({"match_id": db_match.id, "status": "failed",
                        "match": f"{db_match.home_team} vs {db_match.away_team}",
                        "error": str(error)})
        task.update({"failed": failed, "details": details})

    # Patch total setelah discover (diupdate dari _auto_scrape_async via task dict langsung)
    # Kita perlu intercept jumlah discovered — wrap get_db_matches
    original_get_db = get_db_matches
    def get_db_matches_counted(date_str):
        rows = original_get_db(date_str)
        return rows

    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def run_and_track():
            nonlocal total_discovered
            from backend.scraper.forebet import _discover_page, _extract_page_data, _make_browser_context, _JS_EXTRACT_LINKS
            from playwright.async_api import async_playwright
            async with async_playwright() as p:
                browser, ctx = await _make_browser_context(p)
                page = await ctx.new_page()
                try:
                    for date_str in dates:
                        fb_matches = await _discover_page(page, date_str)
                        total_discovered += len(fb_matches)
                        task["total"] = total_discovered

                        candidates = get_db_matches(date_str)
                        if not candidates:
                            continue

                        for fb in fb_matches:
                            result = _fuzzy_match(fb["home"], fb["away"], candidates)
                            if result is None:
                                continue
                            db_match, score = result
                            should_scrape = on_match_found(fb, db_match, score)
                            if not should_scrape:
                                continue
                            try:
                                await page.goto(fb["href"], wait_until="domcontentloaded", timeout=45000)
                                import asyncio as _aio
                                await _aio.sleep(2)
                                data = await _extract_page_data(page)
                                data["url"] = fb["href"]
                                if "error" in data:
                                    raise ValueError(data["error"])
                                on_scraped(db_match, data, fb, score)
                            except Exception as e:
                                logger.error(f"[ForebetAuto] Scrape failed {fb['href']}: {e}")
                                on_failed(db_match, e)
                finally:
                    await page.close()
                    await browser.close()

        loop.run_until_complete(run_and_track())
        loop.close()

        task.update({
            "status":  "done",
            "total":   total_discovered,
            "matched": matched,
            "scraped": scraped,
            "failed":  failed,
            "details": details,
        })
        logger.info(
            f"[ForebetAuto] Done — discovered={total_discovered} matched={matched} "
            f"scraped={scraped} failed={failed}"
        )

    except Exception as e:
        logger.error(f"[ForebetAuto] Fatal error: {e}", exc_info=True)
        task.update({"status": "error", "error": str(e)})
    finally:
        db.close()


@router.post("/scrape/odds/{match_id}")
def scrape_odds_for_match(match_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Fetch + simpan odds Sofascore untuk satu match (background task — butuh browser)."""
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")
    background_tasks.add_task(_run_odds_scrape, match_id)
    return {
        "status":   "started",
        "match_id": match_id,
        "match":    f"{match.home_team} vs {match.away_team}",
        "note":     "Butuh lineup discrape dulu untuk sofascore_event_id",
    }


def _run_odds_scrape(match_id: int):
    """Background task: scrape Sofascore odds → simpan → detect value bets."""
    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        saved = fetch_and_save_odds(match_id, db)
        vbs   = detect_value_bets(match_id, db)
        logger.info(f"[Odds] Match {match_id}: {saved} markets saved, {len(vbs)} value bets")
    except Exception as e:
        logger.error(f"[Odds] Error scraping match {match_id}: {e}", exc_info=True)
    finally:
        db.close()


@router.get("/predictions/history")
def predictions_history(days: int = 14, db: Session = Depends(get_db)):
    """History match yang sudah di-generate prediksinya, grouped by tanggal generate."""
    import json
    from collections import defaultdict

    cutoff = datetime.utcnow() - timedelta(days=days)

    # Ambil semua predictions dalam range (latest first)
    preds = (
        db.query(Prediction)
        .filter(Prediction.created_at >= cutoff)
        .order_by(Prediction.created_at.desc())
        .all()
    )

    # Deduplicate per match_id — simpan prediction paling akhir
    seen: dict = {}
    pred_counts: dict = defaultdict(int)
    for p in preds:
        pred_counts[p.match_id] += 1
        if p.match_id not in seen:
            seen[p.match_id] = p

    if not seen:
        return []

    # Bulk fetch matches
    match_ids = list(seen.keys())
    matches = {m.id: m for m in db.query(Match).filter(Match.id.in_(match_ids)).all()}

    # Group by tanggal generate
    by_date: dict = defaultdict(list)
    for match_id, pred in seen.items():
        match = matches.get(match_id)
        if not match:
            continue
        date_key = pred.created_at.strftime("%Y-%m-%d")
        best_bet = None
        if match.best_bet:
            try:
                best_bet = json.loads(match.best_bet)
            except Exception:
                pass
        by_date[date_key].append({
            "id": match.id,
            "home_team": match.home_team,
            "away_team": match.away_team,
            "match_date": match.match_date.isoformat() if match.match_date else None,
            "league": match.league,
            "status": match.status,
            "home_score": match.home_score,
            "away_score": match.away_score,
            "best_bet": best_bet,
            "generated_at": pred.created_at.isoformat(),
            "model": pred.ollama_model,
            "prediction_count": pred_counts[match_id],
        })

    result = []
    for date_key in sorted(by_date.keys(), reverse=True):
        matches_sorted = sorted(by_date[date_key], key=lambda x: x["match_date"] or "")
        result.append({
            "date": date_key,
            "count": len(matches_sorted),
            "matches": matches_sorted,
        })
    return result


@router.get("/predict/backtest/summary")
def backtest_summary(league: str | None = None, db: Session = Depends(get_db)):
    """Evaluasi semua finished matches yang punya predictions — batch backtest summary."""
    svc = PredictionService(db=db)
    return svc.get_backtest_summary(league=league)


@router.get("/predict/backtest/candidates")
def backtest_candidates(
    league: str | None = None,
    limit: int = 50,
    include_done: bool = False,
    db: Session = Depends(get_db),
):
    """Finished matches untuk backtest.
    include_done=true → include matches yang sudah punya predictions (untuk re-run).
    """
    from sqlalchemy import exists as sa_exists
    q = db.query(Match).filter(
        Match.status == "finished",
        Match.home_score.isnot(None),
    )
    if not include_done:
        q = q.filter(~sa_exists().where(Prediction.match_id == Match.id))
    if league:
        q = q.filter(Match.league == league)
    matches_raw = q.order_by(Match.match_date.desc()).limit(limit * 3).all()

    # Deduplikasi: keep entry terbaru (ID tertinggi) per (home_team, away_team, date)
    _seen: dict[tuple, int] = {}
    for m in matches_raw:
        key = (m.home_team, m.away_team, str(m.match_date)[:10])
        if key not in _seen or m.id > _seen[key]:
            _seen[key] = m.id
    _keep_ids = set(_seen.values())
    matches = [m for m in matches_raw if m.id in _keep_ids][:limit]

    has_pred_ids = set()
    if include_done:
        ids = [m.id for m in matches]
        if ids:
            rows = db.query(Prediction.match_id).filter(Prediction.match_id.in_(ids)).distinct().all()
            has_pred_ids = {r[0] for r in rows}

    return [
        {
            "id":           m.id,
            "home_team":    m.home_team,
            "away_team":    m.away_team,
            "home_score":   m.home_score,
            "away_score":   m.away_score,
            "match_date":   m.match_date.isoformat() if m.match_date else None,
            "league":       m.league,
            "has_prediction": m.id in has_pred_ids,
        }
        for m in matches
    ]


@router.post("/predict/batch")
def predict_batch(
    days_ahead: int = 3,
    league: str | None = None,
    model: str = _DEFAULT_MODEL,
    db: Session = Depends(get_db),
):
    """Predict semua upcoming matches dalam X hari ke depan."""
    svc = PredictionService(db=db, model=model)
    return svc.predict_batch(days_ahead=days_ahead, league=league)


# ─── Sequential Queue Endpoints ───────────────────────────────────────────────

@router.post("/queue/enqueue")
def queue_enqueue(body: dict):
    """Tambahkan match IDs ke sequential predict queue. Body: {match_ids: [int,...]}"""
    match_ids = body.get("match_ids", [])
    if not match_ids:
        raise HTTPException(status_code=400, detail="match_ids tidak boleh kosong")
    with _seq_lock:
        # Bersihkan item done/error dari run sebelumnya supaya drawer rapi
        _seq_state["items"] = [
            i for i in _seq_state["items"]
            if i["status"] in ("waiting", "processing")
        ]
        for mid in match_ids:
            if not any(i["match_id"] == mid for i in _seq_state["items"]):
                _seq_state["items"].append({
                    "match_id": mid,
                    "status": "waiting",
                    "queued_at": datetime.utcnow().isoformat(),
                    "started_at": None,
                    "done_at": None,
                    "error": None,
                })
                _seq_queue.put(mid)
        _seq_state["is_running"] = True
    logger.info(f"[SeqQueue] Enqueued {len(match_ids)} matches → queue size={_seq_queue.qsize()}")
    return _seq_snapshot()


@router.get("/queue/status")
def queue_status():
    """Status queue prediksi sequential."""
    return _seq_snapshot()


@router.delete("/queue/clear")
def queue_clear():
    """Hapus item waiting dari queue (tidak bisa cancel yang sedang processing)."""
    with _seq_lock:
        _seq_state["items"] = [
            i for i in _seq_state["items"]
            if i["status"] != "waiting"
        ]
        while not _seq_queue.empty():
            try:
                _seq_queue.get_nowait()
                _seq_queue.task_done()
            except Exception:
                break
    return _seq_snapshot()


@router.post("/accuracy/check")
def check_accuracy(db: Session = Depends(get_db)):
    """Evaluasi akurasi prediksi yang sudah ada vs hasil aktual."""
    svc = PredictionService(db=db)
    return svc.check_accuracy()


@router.get("/health/ollama")
def health_ollama(model: str = _DEFAULT_MODEL):
    """Cek koneksi ke Ollama dan ketersediaan model."""
    return check_ollama_connection(model=model)


@router.get("/leagues")
def get_leagues():
    """Daftar liga tersedia, dikelompokkan per benua → negara → liga."""
    slug_map = ESPN_LEAGUES
    cup_set = ESPN_CUP_LEAGUES
    continent_labels = {
        "europe":        "Eropa",
        "asia":          "Asia",
        "americas":      "Amerika",
        "africa":        "Afrika",
        "international": "Internasional",
    }
    # Build reverse map: league_name → country
    league_to_country: dict[str, str] = {}
    for country, names in LEAGUES_BY_COUNTRY.items():
        for name in names:
            league_to_country[name] = country

    result = []
    seen: set[str] = set()
    for continent_key, league_names in LEAGUES_BY_CONTINENT.items():
        country_map: dict[str, list[dict]] = {}
        for name in league_names:
            if name in slug_map and name not in seen:
                seen.add(name)
                country = league_to_country.get(name, "Lainnya")
                country_map.setdefault(country, []).append({
                    "name": name,
                    "id": slug_map[name],
                    "is_cup": name in cup_set,
                })
        if country_map:
            countries = [
                {"country": c, "competitions": comps}
                for c, comps in country_map.items()
            ]
            result.append({
                "continent": continent_labels.get(continent_key, continent_key.title()),
                "countries": countries,
            })

    # Liga yang tidak masuk LEAGUES_BY_CONTINENT
    others: dict[str, list[dict]] = {}
    for name, slug in slug_map.items():
        if name not in seen:
            country = league_to_country.get(name, "Lainnya")
            others.setdefault(country, []).append({
                "name": name, "id": slug, "is_cup": name in cup_set,
            })
    if others:
        result.append({
            "continent": "Lainnya",
            "countries": [{"country": c, "competitions": comps} for c, comps in others.items()],
        })

    # NT competitions sebagai benua "Internasional"
    nt_comps = [
        {"name": name, "id": slug, "is_cup": True}
        for name, slug in ESPN_NT_COMPETITIONS.items()
    ]
    if nt_comps:
        result.append({
            "continent": "Internasional",
            "countries": [{"country": "Timnas", "competitions": nt_comps}],
        })

    return result


# ─── Accuracy Stats ───────────────────────────────────────────────────────────

@router.get("/accuracy/stats")
def get_accuracy_stats(db: Session = Depends(get_db)):
    """
    Return statistik akurasi prediksi:
    - Overall accuracy
    - Per prediction type
    - Per league
    - Recent predictions (last 20)
    """
    # Overall
    overall = _accuracy_query(db)

    # Per prediction type
    types = ["1x2", "asian_handicap", "over_under", "btts", "eu_handicap"]
    per_type = {}
    for t in types:
        per_type[t] = _accuracy_query(db, prediction_type=t)

    # Per league
    leagues_in_db = (
        db.query(Match.league)
        .join(Prediction, Prediction.match_id == Match.id)
        .join(AccuracyLog, AccuracyLog.prediction_id == Prediction.id)
        .filter(AccuracyLog.was_correct.isnot(None))
        .distinct()
        .all()
    )
    per_league = {}
    for (league,) in leagues_in_db:
        per_league[league] = _accuracy_query(db, league=league)

    # Recent predictions (last 20 yang sudah dicek)
    recent = (
        db.query(AccuracyLog, Prediction, Match)
        .join(Prediction, AccuracyLog.prediction_id == Prediction.id)
        .join(Match, Prediction.match_id == Match.id)
        .filter(AccuracyLog.was_correct.isnot(None))
        .order_by(AccuracyLog.checked_at.desc())
        .limit(20)
        .all()
    )
    recent_list = [
        {
            "match": f"{m.home_team} vs {m.away_team}",
            "league": m.league,
            "match_date": m.match_date.isoformat() if m.match_date else None,
            "prediction_type": p.prediction_type,
            "prediction_value": p.prediction_value,
            "confidence": p.confidence,
            "was_correct": al.was_correct,
            "checked_at": al.checked_at.isoformat() if al.checked_at else None,
            "actual_score": (
                f"{m.home_score}-{m.away_score}"
                if m.home_score is not None and m.away_score is not None
                else None
            ),
        }
        for al, p, m in recent
    ]

    return {
        "overall": overall,
        "per_type": per_type,
        "per_league": per_league,
        "recent": recent_list,
    }


@router.get("/accuracy/calibration")
def accuracy_calibration(db: Session = Depends(get_db)):
    """
    Analisis kalibrasi model:
    - Apakah confidence 0.73 berarti akurasi aktual 73%?
    - Per-market calibration gap (positif = underconfident, negatif = overconfident).
    - Per-market × per-league matrix.
    """
    rows = (
        db.query(
            Prediction.prediction_type,
            Prediction.confidence,
            AccuracyLog.was_correct,
            Match.league,
        )
        .join(AccuracyLog, AccuracyLog.prediction_id == Prediction.id)
        .join(Match, Prediction.match_id == Match.id)
        .filter(
            AccuracyLog.was_correct.isnot(None),
            Prediction.confidence.isnot(None),
        )
        .all()
    )

    if not rows:
        return {"buckets": [], "per_market": {}, "per_market_league": {}, "total_evaluated": 0}

    # Confidence calibration buckets
    bucket_ranges = [
        (0.50, 0.55), (0.55, 0.60), (0.60, 0.65),
        (0.65, 0.70), (0.70, 0.75), (0.75, 0.81),
    ]
    buckets = []
    for lo, hi in bucket_ranges:
        br = [r for r in rows if lo <= (r.confidence or 0) < hi]
        total = len(br)
        correct = sum(1 for r in br if r.was_correct)
        mid = round((lo + hi) / 2, 3)
        actual = round(correct / total, 3) if total > 0 else None
        gap = round(actual - mid, 3) if actual is not None else None
        buckets.append({
            "range": f"{int(lo * 100)}-{int(hi * 100)}%",
            "expected": mid,
            "total": total,
            "correct": correct,
            "actual": actual,
            "gap": gap,  # negatif = overconfident
        })

    # Per-market calibration gap
    markets = ["1x2", "asian_handicap", "over_under", "btts", "eu_handicap"]
    per_market = {}
    for mkt in markets:
        mr = [r for r in rows if r.prediction_type == mkt]
        total = len(mr)
        correct = sum(1 for r in mr if r.was_correct)
        avg_conf = round(sum(r.confidence for r in mr) / total, 3) if total > 0 else None
        actual = round(correct / total, 3) if total > 0 else None
        gap = round(actual - avg_conf, 3) if (actual is not None and avg_conf is not None) else None
        per_market[mkt] = {
            "total": total,
            "correct": correct,
            "actual_accuracy": actual,
            "avg_confidence": avg_conf,
            "calibration_gap": gap,
        }

    # Per-market × per-league matrix
    per_market_league: dict = {}
    for mkt in markets:
        per_market_league[mkt] = {}
        mr = [r for r in rows if r.prediction_type == mkt]
        for lg in {r.league for r in mr}:
            lr = [r for r in mr if r.league == lg]
            total = len(lr)
            correct = sum(1 for r in lr if r.was_correct)
            per_market_league[mkt][lg] = {
                "total": total,
                "correct": correct,
                "accuracy": round(correct / total, 3) if total > 0 else None,
            }

    return {
        "buckets": buckets,
        "per_market": per_market,
        "per_market_league": per_market_league,
        "total_evaluated": len(rows),
    }


@router.get("/accuracy/trend")
def accuracy_trend(db: Session = Depends(get_db), weeks: int = 16):
    """Trend akurasi per minggu (rolling, last N weeks)."""
    from collections import defaultdict

    rows = (
        db.query(AccuracyLog.was_correct, AccuracyLog.checked_at)
        .filter(
            AccuracyLog.was_correct.isnot(None),
            AccuracyLog.checked_at.isnot(None),
        )
        .order_by(AccuracyLog.checked_at)
        .all()
    )

    if not rows:
        return {"weeks": []}

    weekly: dict = defaultdict(lambda: {"total": 0, "correct": 0})
    for was_correct, checked_at in rows:
        key = checked_at.strftime("%Y-W%W")
        weekly[key]["total"] += 1
        if was_correct:
            weekly[key]["correct"] += 1

    result = []
    for week, data in sorted(weekly.items())[-weeks:]:
        total = data["total"]
        correct = data["correct"]
        result.append({
            "week": week,
            "total": total,
            "correct": correct,
            "accuracy": round(correct / total * 100, 1) if total > 0 else None,
        })

    return {"weeks": result}


# ─── Player Stats ─────────────────────────────────────────────────────────────

@router.post("/scrape/players/match/{match_id}")
def scrape_player_stats(match_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """
    Scrape stats per pemain via WhoScored (team show page, auto dari WHOSCORED_TEAMS).
    Return task_id untuk polling GET /scrape/players/task/{task_id}.
    """
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")
    task_id = str(uuid.uuid4())
    _player_tasks[task_id] = {"status": "processing", "match_id": match_id, "started_at": time.time()}
    background_tasks.add_task(_run_player_stats_scrape, match_id, task_id)
    return {"task_id": task_id, "status": "processing", "match_id": match_id}


@router.get("/scrape/players/task/{task_id}")
def get_player_stats_task(task_id: str):
    """Poll status scrape player stats."""
    task = _player_tasks.get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task tidak ditemukan")
    return task


@router.post("/scrape/players/league")
def scrape_player_stats_by_league(
    league: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Scrape player stats WhoScored untuk semua tim unik di suatu league.
    Iterasi match per match agar re-use _run_player_stats_scrape yang sudah ada.
    """
    matches = (
        db.query(Match)
        .filter(Match.league == league, Match.status == "scheduled")
        .order_by(Match.match_date)
        .all()
    )
    if not matches:
        raise HTTPException(status_code=404, detail=f"Tidak ada match untuk league '{league}'")

    # Deduplicate: satu match per tim (ambil match pertama yang melibatkan tim tsb)
    seen_teams: set[str] = set()
    target_matches: list[int] = []
    for m in matches:
        added = False
        if m.home_team not in seen_teams:
            seen_teams.add(m.home_team)
            added = True
        if m.away_team not in seen_teams:
            seen_teams.add(m.away_team)
            added = True
        if added:
            target_matches.append(m.id)

    def _run_all():
        for mid in target_matches:
            try:
                _run_player_stats_scrape(mid)
            except Exception as e:
                logger.warning(f"[PlayerStats/League] match {mid}: {e}")

    background_tasks.add_task(_run_all)
    return {
        "message": f"Scraping player stats untuk {len(seen_teams)} tim di '{league}' dimulai",
        "teams": len(seen_teams),
        "matches_queued": len(target_matches),
    }


@router.post("/scrape/whoscored/url/{match_id}")
def save_whoscored_url(
    match_id: int,
    body: WhoScoredUrlBody,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Simpan WhoScored match URL dan mulai scrape player stats."""
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")

    match.whoscored_url = body.url
    db.commit()

    background_tasks.add_task(_run_player_stats_scrape, match_id)
    return {
        "status":        "started",
        "match_id":      match_id,
        "whoscored_url": body.url,
    }


@router.get("/scrape/whoscored/url/{match_id}")
def get_whoscored_url(match_id: int, db: Session = Depends(get_db)):
    """Ambil WhoScored URL yang tersimpan untuk match ini."""
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")
    return {
        "match_id":      match_id,
        "whoscored_url": match.whoscored_url,
    }


@router.post("/scrape/sofascore/batch-stats/{league}")
def scrape_batch_match_stats(league: str, limit: int = 0, since_date: str = None, skip_fotmob: bool = False, db: Session = Depends(get_db)):
    """
    Batch scrape xG match statistics dari Sofascore untuk semua finished matches suatu liga.
    Flow:
    1. Ambil semua finished matches yang belum punya home_xg di MatchStatistics
    2. Discover sofascore_event_id via scheduled-events API (1 browser session)
    3. Fetch /event/{id}/statistics per match → simpan ke MatchStatistics
    4. Agregasi xg_home_pm / xg_away_pm per tim → update TeamStats

    Params:
    - limit: max matches to process (0 = no limit)
    - since_date: hanya proses match sejak tanggal ini (format: YYYY-MM-DD)
    """
    from backend.scraper.sofascore import batch_fetch_match_stats

    # Finished matches yang sudah punya record di MatchStatistics (xG ada atau sudah dicoba → skip)
    already_done = {
        ms.match_id
        for ms in db.query(MatchStatistics.match_id).all()
    }
    q = db.query(Match).filter(Match.league == league, Match.status == "finished", Match.match_date.isnot(None))
    if since_date:
        q = q.filter(Match.match_date >= since_date)
    matches_q = q.order_by(Match.match_date).all()
    pending = [m for m in matches_q if m.id not in already_done]
    if limit > 0:
        pending = pending[:limit]

    if not pending:
        updated_teams = _compute_venue_xg_from_stats(league, db)
        return {"message": f"Tidak ada match baru untuk di-scrape di {league}", "processed": 0, "teams_updated": updated_teams}

    logger.info(f"[BatchStats] {league}: {len(pending)} matches pending xG stats")

    match_inputs = [
        {
            "match_id":   m.id,
            "home_team":  m.home_team,
            "away_team":  m.away_team,
            "match_date": m.match_date,
        }
        for m in pending
    ]

    results = batch_fetch_match_stats(match_inputs)

    saved = 0
    for r in results:
        match_id = r["match_id"]
        ms = db.query(MatchStatistics).filter(MatchStatistics.match_id == match_id).first()
        if not ms:
            ms = MatchStatistics(match_id=match_id)
            db.add(ms)
        # Simpan xG jika ada, atau biarkan null sebagai sentinel "sudah dicoba"
        if r.get("home_xg") is not None or r.get("away_xg") is not None:
            ms.home_xg = r.get("home_xg")
            ms.away_xg = r.get("away_xg")
        stats = r.get("stats", {})
        if stats.get("home_possession") is not None:
            ms.home_possession      = stats.get("home_possession")
            ms.away_possession      = stats.get("away_possession")
            ms.home_shots           = stats.get("home_shots")
            ms.away_shots           = stats.get("away_shots")
            ms.home_shots_on_target = stats.get("home_shots_on_target")
            ms.away_shots_on_target = stats.get("away_shots_on_target")
            ms.home_corners         = stats.get("home_corners")
            ms.away_corners         = stats.get("away_corners")
            ms.home_yellow_cards    = stats.get("home_yellow_cards")
            ms.away_yellow_cards    = stats.get("away_yellow_cards")
            ms.home_red_cards       = stats.get("home_red_cards")
            ms.away_red_cards       = stats.get("away_red_cards")
            ms.home_tackles         = stats.get("home_tackles")
            ms.away_tackles         = stats.get("away_tackles")
            ms.home_fouls           = stats.get("home_fouls")
            ms.away_fouls           = stats.get("away_fouls")

        # Simpan event_id ke MatchLineup jika belum ada
        if r.get("event_id"):
            lineup = db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()
            if not lineup:
                lineup = MatchLineup(match_id=match_id)
                db.add(lineup)
            if not lineup.sofascore_event_id:
                lineup.sofascore_event_id = r["event_id"]

        saved += 1

    db.commit()
    logger.info(f"[BatchStats] {league}: {saved}/{len(results)} matches saved")

    # FotMob fallback: isi formation untuk MatchLineup yang event_id-nya baru disimpan tapi formation masih null
    if not skip_fotmob:
        try:
            from backend.scraper.fotmob import get_last_lineup as _fotmob_lineup
            null_lineups = (
                db.query(MatchLineup)
                .join(Match, Match.id == MatchLineup.match_id)
                .filter(Match.league == league, MatchLineup.sofascore_event_id.isnot(None), MatchLineup.home_formation.is_(None))
                .all()
            )
            fotmob_filled = 0
            for ml in null_lineups:
                match = db.query(Match).filter(Match.id == ml.match_id).first()
                if not match:
                    continue
                try:
                    import json as _json
                    fb_home, fb_away = _fotmob_lineup(match.home_team, match.away_team)
                    changed = False
                    if fb_home and fb_home.get("starting"):
                        ml.home_formation = fb_home.get("formation")
                        ml.home_starting  = _json.dumps(fb_home["starting"], ensure_ascii=False)
                        changed = True
                    if fb_away and fb_away.get("starting"):
                        ml.away_formation = fb_away.get("formation")
                        ml.away_starting  = _json.dumps(fb_away["starting"], ensure_ascii=False)
                        changed = True
                    if changed:
                        fotmob_filled += 1
                except Exception as _e:
                    logger.warning(f"[BatchStats] FotMob fill gagal untuk {match.home_team} vs {match.away_team}: {_e}")
            if fotmob_filled:
                db.commit()
                logger.info(f"[BatchStats] FotMob formation filled: {fotmob_filled}/{len(null_lineups)} lineups")
        except Exception as _e:
            logger.warning(f"[BatchStats] FotMob fill block error: {_e}")

    # Agregasi xg_home_pm / xg_away_pm dari MatchStatistics → update TeamStats
    updated_teams = _compute_venue_xg_from_stats(league, db)

    return {
        "league":        league,
        "pending":       len(pending),
        "processed":     len(results),
        "saved":         saved,
        "teams_updated": updated_teams,
    }


def _compute_venue_xg_from_stats(league: str, db: Session) -> int:
    """
    Dari finished matches suatu liga, hitung dan update TeamStats:
    - xg_home_pm / xga_home_pm / xg_away_pm / xga_away_pm  (dari MatchStatistics.home_xg)
    - var_goals_home / var_goals_away / var_goals_overall    (dari Match.home_score / away_score)
    Return jumlah tim yang di-update.
    """
    import statistics
    from collections import defaultdict

    # ESPN match name → TeamStats name (untuk nama yang beda antara ESPN vs TeamStats)
    # None = skip tim ini (bukan ada di DB tapi fuzzy bisa salah match ke tim lain)
    _ESPN_TO_TEAMSTATS: dict[str, str | None] = {
        "Barrow": "Barrow AFC",
        # ── Russian Premier League ──
        "Krylia Sovetov":       "Krylya Sovetov Samara",
        "Dinamo Moscow":        "Dynamo Moscow",
        "Dynamo Makhachkala":   "Dinamo Makhachkala",
        # ── Eliteserien (Norway) ──
        "Hamarkameratene":      "HamKam",
        "Tromso":               "Tromsø IL",
        "Lillestrom":           "Lillestrøm SK",
        # Bodo/Glimt & Sarpsborg FK tidak ada di TeamStats — skip
        "Bodo/Glimt":           None,
        "Sarpsborg FK":         None,
        # ── Liga 1 (Indonesia) ──
        "Persija":              "Persija Jakarta",
        "Persib":               "Persib Bandung",
        "Arema Indonesia":      "Arema FC",
        "Bhayangkara Surabaya": "Bhayangkara Presisi Lampung FC",
        # ── Saudi Pro League ──
        # Tim-tim yang sudah terdegradasi / tidak ada di TeamStats — skip
        "Al Orobah":            None,
        "Al Raed":              None,
        "Al Wehda":             None,
        # ── Chilean Primera ──
        "Deportes Iquique":     None,   # berbeda dengan Deportes Limache di TeamStats
        "Unión Española":       None,
        "La Serena":            None,
        # ── Malaysian Super League ──
        "Kelantan United":      "Kelantan The Real Warriors FC",
        # ── J1 League (Japan) ──
        "Albirex Niigata":      None,   # tim Singapore, bukan Niigata di J1
        "Yokohama FC":          None,   # beda dengan Yokohama F. Marinos
        "Shonan Bellmare":      None,
        # ── Brasileirão Série A ──
        # Tim-tim yang sudah terdegradasi / tidak ada di TeamStats — skip
        "Ceará":                None,
        "Fortaleza":            None,
        "Juventude":            None,
        "Sport":                None,
        # ── Indian Super League (ISL) ──
        "SC East Bengal":       "East Bengal FC",
        "Kerala Blasters FC":   "Kerala Blasters",
        "Sporting Club Delhi":  "Sporting Delhi",
        "Inter Kashi":          "Inter Kashi FC",
        # ── A-League Men (Australian) ──
        "Wellington Phoenix FC": "Wellington Phoenix",
        "Melbourne City FC":    "Melbourne City",
        "Melbourne Victory":    None,   # tidak ada di TeamStats — skip, hindari false match ke Melbourne City
        # ── Fortuna Liga (Czech) ──
        "AC Sparta Praha":      "Sparta Prague",
        "SK Sigma Olomouc":     "Sigma Olomouc",
        # ── HNL (Croatia) ──
        "HNK Rijeka":           "Rijeka",
        # ── SuperLiga (Serbia) ──
        "FK Crvena zvezda":     "Red Star Belgrade",
        # ── Romanian Superliga ──
        "Csíkszereda":          "FK Csíkszereda Miercurea Ciuc",
        "Otelul Galati":        "SC Oțelul Galați",
        # ── Colombian Primera A / Liga BetPlay ──
        "Águilas Doradas":      "Rionegro Águilas Doradas",
        "Atlético Junior":      "Junior Barranquilla",
        "Alianza FC":           None,   # beda tim dari Alianza Valledupar FC
        "Bucaramanga":          None,
        "Independiente Santa Fe": None,
    }

    # ── 1. xG venue split dari MatchStatistics ────────────────────────────────
    ms_rows = (
        db.query(Match, MatchStatistics)
        .join(MatchStatistics, Match.id == MatchStatistics.match_id)
        .filter(
            Match.league == league,
            Match.status == "finished",
            MatchStatistics.home_xg.isnot(None),
        )
        .all()
    )

    team_xg: dict[str, dict] = defaultdict(lambda: {
        "home_xg": [], "home_xga": [], "away_xg": [], "away_xga": []
    })
    for match, ms in ms_rows:
        team_xg[match.home_team]["home_xg"].append(ms.home_xg)
        team_xg[match.home_team]["home_xga"].append(ms.away_xg)
        team_xg[match.away_team]["away_xg"].append(ms.away_xg)
        team_xg[match.away_team]["away_xga"].append(ms.home_xg)

    # ── 2. var_goals dari actual goals di match history ───────────────────────
    goal_rows = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
        )
        .all()
    )

    team_goals: dict[str, dict] = defaultdict(lambda: {
        "home": [], "away": []
    })
    for m in goal_rows:
        team_goals[m.home_team]["home"].append(m.home_score)
        team_goals[m.away_team]["away"].append(m.away_score)

    # ── 3. Update TeamStats ───────────────────────────────────────────────────
    # ESPN league name (dari Match.league) → TeamStats league name (dari Sofascore scraper)
    _ESPN_TO_TS_LEAGUE: dict[str, str] = {
        "Australian A-League Men":    "A-League Men",
        "Indian Super League":        "ISL",
        "Colombian Primera A":        "Liga BetPlay",
        "Argentine Liga Profesional": "Liga Profesional",
        "Argentine Nacional B":       "Primera Nacional",
        "Brazilian Serie B":          "Brasileirão Série B",
    }
    ts_league = _ESPN_TO_TS_LEAGUE.get(league, league)
    all_ts = db.query(TeamStats).filter(TeamStats.league == ts_league).all()
    ts_map = {t.team_name: t for t in all_ts}
    ts_names = list(ts_map.keys())

    def _avg(lst):
        return round(sum(lst) / len(lst), 3) if lst else None

    def _var(lst):
        return round(statistics.variance(lst), 3) if len(lst) >= 2 else None

    all_team_names = set(team_xg.keys()) | set(team_goals.keys())
    updated = 0

    for team_name in all_team_names:
        ts = ts_map.get(team_name)
        if not ts:
            # Coba lookup via ESPN→TeamStats name map dulu
            if team_name in _ESPN_TO_TEAMSTATS:
                mapped = _ESPN_TO_TEAMSTATS[team_name]
                if mapped is None:
                    # Explicit skip — hindari false fuzzy match ke tim lain
                    logger.debug(f"[BatchStats] Skip (explicit): '{team_name}'")
                    continue
                ts = ts_map.get(mapped)
                if ts:
                    logger.info(f"[BatchStats] Name map: '{team_name}' → '{mapped}'")
        if not ts:
            matched = _fuzzy_best(team_name, ts_names, threshold=0.75)
            if matched:
                logger.info(f"[BatchStats] Fuzzy match: '{team_name}' → '{matched}'")
                ts = ts_map[matched]
        if not ts:
            logger.warning(f"[BatchStats] Tim tidak ditemukan di TeamStats: '{team_name}'")
            continue

        xg  = team_xg.get(team_name, {})
        gls = team_goals.get(team_name, {})

        # xG venue split
        if xg:
            ts.xg_home_pm  = _avg(xg.get("home_xg", []))
            ts.xga_home_pm = _avg(xg.get("home_xga", []))
            ts.xg_away_pm  = _avg(xg.get("away_xg", []))
            ts.xga_away_pm = _avg(xg.get("away_xga", []))

        # variance dari actual goals
        home_goals = gls.get("home", [])
        away_goals = gls.get("away", [])
        all_goals  = home_goals + away_goals
        if home_goals:
            ts.var_goals_home = _var(home_goals)
        if away_goals:
            ts.var_goals_away = _var(away_goals)
        if all_goals:
            ts.var_goals_overall = _var(all_goals)

        updated += 1

    db.commit()
    logger.info(
        f"[BatchStats] Updated {updated} teams in {league} "
        f"(xG venue split + var_goals)"
    )
    return updated



@router.get("/players/match/{match_id}")
def get_player_stats(match_id: int, db: Session = Depends(get_db)):
    """Ambil player stats dari DB untuk semua pemain di lineup match ini."""
    import json as _json
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")

    lineup = db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()
    if not lineup:
        return {"match_id": match_id, "home": [], "away": []}

    home_starting = _json.loads(lineup.home_starting or "[]")
    away_starting = _json.loads(lineup.away_starting or "[]")
    home_missing  = _json.loads(lineup.home_missing  or "[]")
    away_missing  = _json.loads(lineup.away_missing  or "[]")

    def _collect_ids(player_list):
        return [p["player_id"] for p in player_list if p.get("player_id")]

    home_ids = _collect_ids(home_starting) + _collect_ids(home_missing)
    away_ids = _collect_ids(away_starting) + _collect_ids(away_missing)

    from sqlalchemy import or_

    def _query_team_stats(player_ids, team_name):
        filters = []
        if player_ids:
            filters.append(PlayerStats.player_id.in_(player_ids))
        if team_name:
            filters.append(PlayerStats.team_name == team_name)
        if not filters:
            return []
        return (
            db.query(PlayerStats)
            .filter(or_(*filters))
            .order_by(PlayerStats.source.desc(), PlayerStats.avg_rating.desc())
            .all()
        )

    home_stats = _query_team_stats(home_ids, match.home_team)
    away_stats = _query_team_stats(away_ids, match.away_team)

    def _to_dict(p: PlayerStats) -> dict:
        import json as _json
        return {
            "player_id":    p.player_id,
            "player_name":  p.player_name,
            "team_name":    p.team_name,
            "position":     p.position,
            "age":          p.age,
            "source":       p.source,
            "appearances":  p.appearances,
            "minutes":      p.minutes,
            "goals":        p.goals,
            "assists":      p.assists,
            "avg_rating":   p.avg_rating,
            "def_rating":   p.def_rating,
            "off_rating":   p.off_rating,
            "pass_rating":  p.pass_rating,
            "yellow_cards": p.yellow_cards,
            "red_cards":    p.red_cards,
            "motm":              p.motm,
            "shots_pg":          p.shots_pg,
            "shots_on_target_pg": p.shots_on_target_pg,
            "key_passes_pg":     p.key_passes_pg,
            "dribbles_pg":       p.dribbles_pg,
            "fouled_pg":         p.fouled_pg,
            "offsides_pg":       p.offsides_pg,
            "dispossessed_pg":   p.dispossessed_pg,
            "turnovers_pg":      p.turnovers_pg,
            "tackles_pg":        p.tackles_pg,
            "interceptions_pg":  p.interceptions_pg,
            "clearances_pg":     p.clearances_pg,
            "blocks_pg":         p.blocks_pg,
            "aerial_won_pg":     p.aerial_won_pg,
            "aerial_won_pct":    p.aerial_won_pct,
            "passes_pg":         p.passes_pg,
            "pass_accuracy":     p.pass_accuracy,
            "long_balls_pg":     p.long_balls_pg,
            "cross_accuracy":    p.cross_accuracy,
            "through_balls_pg":  p.through_balls_pg,
            "big_chances_created_pg": p.big_chances_created_pg,
            "fouls_pg":          p.fouls_pg,
            "xg_pg":             p.xg_pg,
            "xa_pg":             p.xa_pg,
            "xg_total":          p.xg_total,
            "xa_total":          p.xa_total,
            "xg_diff":           p.xg_diff,
            "shots_total":       p.shots_total,
            "xg_per_shot":       p.xg_per_shot,
            "xg_rating":         p.xg_rating,
            "home_goals":        p.home_goals,
            "away_goals":        p.away_goals,
            "home_rating":       p.home_rating,
            "away_rating":       p.away_rating,
            "home_appearances":  p.home_appearances,
            "away_appearances":  p.away_appearances,
            "home_stats": _json.loads(p.home_stats) if p.home_stats else {},
            "away_stats": _json.loads(p.away_stats) if p.away_stats else {},
            "scraped_at": p.scraped_at.isoformat() if p.scraped_at else None,
        }

    return {
        "match_id":  match_id,
        "home_team": match.home_team,
        "away_team": match.away_team,
        "home":      [_to_dict(p) for p in home_stats],
        "away":      [_to_dict(p) for p in away_stats],
    }


def _run_player_stats_scrape(match_id: int, task_id: str | None = None):
    """
    Background task: WhoScored per tim (WHOSCORED_TEAMS auto-lookup) → upsert.
    Jika whoscored_url tersimpan → gunakan match URL flow.
    """
    import json as _json
    from datetime import datetime as _dt
    from backend.models.database import SessionLocal
    from backend.scraper.whoscored import scrape_whoscored_team

    db = SessionLocal()
    try:
        match = db.query(Match).filter(Match.id == match_id).first()
        if not match:
            return

        lineup = db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()

        # Kumpulkan player_ids per tim beserta nama (opsional — hanya untuk fallback nama)
        def _extract(player_list, team_name):
            result = {}
            for p in player_list:
                pid = p.get("player_id")
                if pid:
                    result[pid] = {"name": p.get("name", ""), "team": team_name, "position": p.get("position")}
            return result

        if lineup:
            home_starting = _json.loads(lineup.home_starting or "[]")
            away_starting = _json.loads(lineup.away_starting or "[]")
            home_missing  = _json.loads(lineup.home_missing  or "[]")
            away_missing  = _json.loads(lineup.away_missing  or "[]")
            home_players_info = {**_extract(home_starting, match.home_team), **_extract(home_missing, match.home_team)}
            away_players_info = {**_extract(away_starting, match.away_team), **_extract(away_missing, match.away_team)}
        else:
            logger.info(f"[PlayerStats] Lineup tidak ada untuk match {match_id} — lanjut tanpa filter lineup")
            home_players_info = {}
            away_players_info = {}

        season_label = match.season or "2024/2025"

        def _upsert_players(players_data: list[dict], team_name: str, player_info_map: dict):
            """Upsert player stats ke DB."""
            upserted = 0
            for pd in players_data:
                pid = pd.get("player_id")
                if not pid:
                    continue
                existing = db.query(PlayerStats).filter(
                    PlayerStats.player_id == pid,
                    PlayerStats.league == match.league,
                    PlayerStats.season == season_label,
                    PlayerStats.source == pd.get("source", "sofascore"),
                ).first()

                if not existing:
                    existing = PlayerStats(
                        player_id=pid,
                        league=match.league,
                        season=season_label,
                        source=pd.get("source", "sofascore"),
                    )
                    db.add(existing)

                # Update fields
                for field in (
                    "player_name", "team_name", "position", "age",
                    "appearances", "minutes", "goals", "assists",
                    "yellow_cards", "red_cards", "avg_rating",
                    "shots_pg", "shots_on_target_pg", "key_passes_pg",
                    "dribbles_pg", "tackles_pg", "interceptions_pg",
                    "clearances_pg", "blocks_pg", "aerial_won_pg", "aerial_won_pct",
                    "passes_pg", "pass_accuracy", "long_balls_pg", "cross_accuracy",
                    "through_balls_pg", "big_chances_created_pg",
                    "offsides_pg", "fouls_pg", "fouled_pg", "dispossessed_pg", "turnovers_pg",
                    "motm", "def_rating", "off_rating", "pass_rating",
                    "xg_pg", "xa_pg", "xg_total", "xa_total",
                    "xg_diff", "shots_total", "xg_per_shot", "xg_rating",
                    "home_goals", "away_goals", "home_rating", "away_rating",
                    "home_appearances", "away_appearances",
                    "home_stats", "away_stats",
                ):
                    val = pd.get(field)
                    if val is not None:
                        setattr(existing, field, val)

                # Set team_name dari lineup jika tidak ada di data
                if not existing.team_name:
                    existing.team_name = team_name
                if not existing.player_name:
                    pinfo = player_info_map.get(pid, {})
                    existing.player_name = pinfo.get("name", f"Player {pid}")

                existing.scraped_at = _dt.utcnow()
                upserted += 1

            db.commit()
            logger.info(f"[PlayerStats] Upserted {upserted} players for {team_name}")
            return upserted

        # ── WhoScored scrape ──
        # Jika whoscored_url tersimpan: navigate ke match preview → scrape 2 tim sekaligus
        # Jika tidak: coba per-tim dari WHOSCORED_TEAMS mapping
        whoscored_url = match.whoscored_url

        if whoscored_url:
            from backend.scraper.whoscored import scrape_from_match_url
            logger.info(f"[PlayerStats] Menggunakan WhoScored match URL: {whoscored_url}")
            ws_result = scrape_from_match_url(whoscored_url)
            ws_by_team = {
                match.home_team: ws_result.get("home", []),
                match.away_team: ws_result.get("away", []),
            }
        else:
            ws_by_team = {}

        for team_name, player_info_map in (
            (match.home_team, home_players_info),
            (match.away_team, away_players_info),
        ):
            ws_players = ws_by_team.get(team_name, []) if whoscored_url else scrape_whoscored_team(team_name)

            if ws_players:
                logger.info(f"[PlayerStats] WhoScored {team_name}: {len(ws_players)} players, simpan semua")
                for p in ws_players:
                    p["source"] = "whoscored"
                    p["team_name"] = team_name
                _upsert_players(ws_players, team_name, player_info_map)
            else:
                logger.warning(f"[PlayerStats] WhoScored kosong untuk {team_name} — tidak ada data disimpan")

        if task_id and task_id in _player_tasks:
            _player_tasks[task_id]["status"] = "done"
    except Exception as e:
        logger.error(f"[PlayerStats] Error match {match_id}: {e}", exc_info=True)
        if task_id and task_id in _player_tasks:
            _player_tasks[task_id]["status"] = "error"
            _player_tasks[task_id]["error"] = str(e)
    finally:
        db.close()


# ─── Internal helpers ──────────────────────────────────────────────────────────

def _save_sofascore_fixtures(league: str, db: Session):
    """
    Simpan upcoming fixtures + past results dari Sofascore ke DB.
    Sofascore event ID langsung disimpan di Match.sofascore_id — tidak perlu
    fuzzy matching terpisah saat scrape lineup/odds.
    """
    fixtures = sofascore_scrape_fixtures(league, days_ahead=14, days_back=60)
    saved = 0
    updated = 0
    for f in fixtures:
        sc_id = f["sofascore_id"]
        existing = db.query(Match).filter(Match.sofascore_id == sc_id).first()
        if existing:
            existing.status     = f["status"]
            existing.home_score = f.get("home_score")
            existing.away_score = f.get("away_score")
            updated += 1
        else:
            # Cari duplikat berdasarkan tim + liga (mungkin sudah ada dari ESPN)
            by_teams = db.query(Match).filter(
                Match.home_team == f["home_team"],
                Match.away_team == f["away_team"],
                Match.league    == f["league"],
                Match.match_date == f.get("match_date"),
            ).first()
            if by_teams:
                by_teams.sofascore_id = sc_id  # upgrade ESPN ID → Sofascore ID
                by_teams.status       = f["status"]
                by_teams.home_score   = f.get("home_score")
                by_teams.away_score   = f.get("away_score")
                updated += 1
            else:
                db.add(Match(
                    sofascore_id = sc_id,
                    home_team    = f["home_team"],
                    away_team    = f["away_team"],
                    match_date   = f.get("match_date"),
                    league       = f["league"],
                    league_id    = f.get("league_id", ""),
                    season       = f.get("season", ""),
                    status       = f["status"],
                    home_score   = f.get("home_score"),
                    away_score   = f.get("away_score"),
                ))
                saved += 1
    db.commit()
    logger.info(f"[Sofascore Fixtures] {league}: {saved} baru, {updated} diperbarui")


def _save_espn_upcoming_only(league: str, db: Session, days_ahead: int | None = None):
    """Simpan upcoming fixtures saja dari ESPN ke DB (tanpa past results)."""
    ahead = days_ahead if days_ahead is not None else (30 if league in ESPN_CUP_LEAGUES else 14)
    upcoming = espn_scrape_fixtures(league, days_ahead=ahead)
    for f in upcoming:
        espn_id = f["espn_id"]
        existing = db.query(Match).filter(Match.sofascore_id == espn_id).first()
        if not existing:
            by_teams = db.query(Match).filter(
                Match.home_team == f["home_team"],
                Match.away_team == f["away_team"],
                Match.league == f["league"],
                Match.match_date == f.get("match_date"),
            ).first()
            if by_teams:
                by_teams.sofascore_id = espn_id
            else:
                db.add(Match(
                    sofascore_id=espn_id,
                    home_team=f["home_team"],
                    away_team=f["away_team"],
                    match_date=f.get("match_date"),
                    league=f["league"],
                    league_id=f.get("league_id"),
                    season=f.get("season"),
                    status=f["status"],
                ))
    db.commit()


def _save_espn_fixtures(league: str, db: Session):
    """Simpan upcoming fixtures + past results dari ESPN ke DB."""
    # Cup/knockout: jadwal lebih jarang, pakai window lebih lebar
    ahead = 30 if league in ESPN_CUP_LEAGUES else 14
    upcoming = espn_scrape_fixtures(league, days_ahead=ahead)
    past = espn_scrape_past(league, days_back=60)
    all_matches = upcoming + past

    for f in all_matches:
        espn_id = f["espn_id"]
        existing = db.query(Match).filter(Match.sofascore_id == espn_id).first()
        if existing:
            existing.status = f["status"]
            existing.home_score = f.get("home_score")
            existing.away_score = f.get("away_score")
        else:
            # Cek match dari FBref (tanpa espn_id)
            by_teams = db.query(Match).filter(
                Match.home_team == f["home_team"],
                Match.away_team == f["away_team"],
                Match.league == f["league"],
                Match.match_date == f.get("match_date"),
            ).first()
            if by_teams:
                by_teams.sofascore_id = espn_id
                by_teams.status = f["status"]
                by_teams.home_score = f.get("home_score")
                by_teams.away_score = f.get("away_score")
            else:
                db.add(Match(
                    sofascore_id=espn_id,
                    home_team=f["home_team"],
                    away_team=f["away_team"],
                    match_date=f.get("match_date"),
                    league=f["league"],
                    league_id=f.get("league_id"),
                    season=f.get("season"),
                    status=f["status"],
                    home_score=f.get("home_score"),
                    away_score=f.get("away_score"),
                ))
    db.commit()


def _save_espn_standings(league: str, db: Session):
    """Simpan klasemen liga dari ESPN ke DB."""
    standings = espn_scrape_standings(league)
    for s in standings:
        existing = db.query(Standing).filter(
            Standing.team_name == s["team_name"],
            Standing.league == s["league"],
        ).first()
        if existing:
            existing.league_id = s.get("league_id")
            existing.season = s.get("season")
            existing.group_name = s.get("group_name")
            existing.position = s.get("position")
            existing.matches_played = s.get("matches_played", 0)
            existing.wins = s.get("wins", 0)
            existing.draws = s.get("draws", 0)
            existing.losses = s.get("losses", 0)
            existing.goals_for = s.get("goals_for", 0)
            existing.goals_against = s.get("goals_against", 0)
            existing.goal_difference = s.get("goal_difference", 0)
            existing.points = s.get("points", 0)
        else:
            db.add(Standing(
                league=s["league"],
                league_id=s.get("league_id"),
                season=s.get("season"),
                team_name=s["team_name"],
                group_name=s.get("group_name"),
                position=s.get("position"),
                matches_played=s.get("matches_played", 0),
                wins=s.get("wins", 0),
                draws=s.get("draws", 0),
                losses=s.get("losses", 0),
                goals_for=s.get("goals_for", 0),
                goals_against=s.get("goals_against", 0),
                goal_difference=s.get("goal_difference", 0),
                points=s.get("points", 0),
            ))
    db.commit()


# Mapping nama tim Understat → ESPN (untuk mencocokkan dengan data matches)
_TEAM_NAME_MAP = {
    # Premier League
    "Bournemouth":           "AFC Bournemouth",
    # League Two
    "Barrow":                "Barrow AFC",
    "Brighton":              "Brighton & Hove Albion",
    "Tottenham":             "Tottenham Hotspur",
    "West Ham":              "West Ham United",
    "Leeds":                 "Leeds United",
    # Bundesliga (Sofascore name → ESPN name)
    "Bayer 04 Leverkusen":   "Bayer Leverkusen",
    "FC Heidenheim":         "1. FC Heidenheim 1846",
    "1. FC Heidenheim":      "1. FC Heidenheim 1846",
    "Union Berlin":          "1. FC Union Berlin",
    "Borussia M.Gladbach":   "Borussia Mönchengladbach",
    "Augsburg":              "FC Augsburg",
    "Hamburger SV":          "Hamburg SV",
    "Mainz 05":              "Mainz",
    "1. FSV Mainz 05":       "Mainz",
    "RasenBallsport Leipzig":"RB Leipzig",
    "Freiburg":              "SC Freiburg",
    "Hoffenheim":            "TSG Hoffenheim",
    "Wolfsburg":             "VfL Wolfsburg",
    "FC St. Pauli":          "St. Pauli",
    "1. FC Köln":            "FC Cologne",
    # La Liga
    "Alaves":                "Alavés",
    "Atletico Madrid":       "Atlético Madrid",
    # Serie A
    "Roma":                  "AS Roma",
    "Verona":                "Hellas Verona",
    "Inter":                 "Internazionale",
    "Parma Calcio 1913":     "Parma",
    # Ligue 1
    "Auxerre":               "AJ Auxerre",
    "Monaco":                "AS Monaco",
    "Le Havre":              "Le Havre AC",
    "Paris Saint Germain":   "Paris Saint-Germain",
    "Rennes":                "Stade Rennais",
    # Primeira Liga (Sofascore → ESPN)
    "Vitória SC":            "Vitória de Guimaraes",
    "Sporting Braga":        "Braga",
    "FC Alverca":            "Alverca",
    "Estoril Praia":         "Estoril",
    "CF Estrela Amadora":    "Estrela",
    "Famalicão":             "FC Famalicao",
    "CD Nacional":           "C.D. Nacional",
    "AVS - Futebol SAD":     "AVS",
    # Hungarian NB I (Sofascore → ESPN)
    "Ferencváros TC":        "Ferencvaros",
    # Super League Greece (Sofascore → ESPN)
    "Panathinaikos FC":      "Panathinaikos",
    "Olympiacos FC":         "Olympiacos",
    "PAOK":                  "PAOK Salonika",
    "APS Atromitos Athinon": "Atromitos",
    "APO Levadiakos":        "Levadiakos",
    "AE Kifisia":            "Kifisia",
    "NPS Volos":             "Volos NFC",
    "Aris Thessaloniki":     "Aris",
    "GFS Panetolikos":       "Panetolikos",
    "Asteras Aktor":         "Asteras Tripoli",
    # Eredivisie (Sofascore + Understat + TSDL → ESPN)
    "Ajax":                  "Ajax Amsterdam",
    "Feyenoord":             "Feyenoord Rotterdam",
    "PSV":                   "PSV Eindhoven",
    "AZ":                    "AZ Alkmaar",
    "Alkmaar":               "AZ Alkmaar",
    "Volendam":              "FC Volendam",
    "NEC":                   "NEC Nijmegen",
    "Nijmegen":              "NEC Nijmegen",
    "Heracles":              "Heracles Almelo",
    "Utrecht":               "FC Utrecht",
    "Twente":                "FC Twente",
    "Groningen":             "FC Groningen",
    "G.A. Eagles":           "Go Ahead Eagles",
    "Sittard":               "Fortuna Sittard",
    "Zwolle":                "PEC Zwolle",
    # Russian Premier League (Understat → ESPN)
    "Zenit":                 "Zenit St Petersburg",
    "CSKA":                  "CSKA Moscow",
    "Lokomotiv":             "Lokomotiv Moscow",
    "Dinamo":                "Dinamo Moscow",
    "Rubin":                 "Rubin Kazan",
    "Akhmat":                "Akhmat Grozny",
    "Krylya Sovetov":        "Krylia Sovetov",
    "Baltika":               "FC Baltika Kaliningrad",
    "Fakel":                 "Fakel Voronezh",
    # Scottish Premiership
    "Hearts":                "Heart of Midlothian",
    # Eliteserien (TSDL → ESPN)
    "Viking":                "Viking FK",
    "Sarpsborg 08":          "Sarpsborg FK",
    "Aalesund":              "Aalesunds FK",
    "Brann":                 "SK Brann",
    "Tromso":                "Tromsø IL",
    "Start":                 "IK Start",
    "Kristiansund":          "Kristiansund BK",
    "Lillestrom":            "Lillestrøm SK",
    "Bodo/Glimt":            "Bodo/Glimt",
    "Valerenga":             "Vålerenga",
    # Süper Lig
    "Beşiktaş":              "Besiktas",
    "Fenerbahçe":            "Fenerbahce",
    "Başakşehir":            "Istanbul Basaksehir",
    "Basaksehir":            "Istanbul Basaksehir",
    "Fatih Karagümrük":      "Fatih Karagümrük",
    "Gaziantep":             "Gaziantep FK",
    # 2. Bundesliga (TSDL → ESPN)
    "Hertha":                "Hertha Berlin",
    "Hannover":              "Hannover 96",
    "Schalke":               "Schalke 04",
    "Dresden":               "Dynamo Dresden",
    "Karlsruher":            "Karlsruher SC",
    # MLS (TSDL → ESPN)
    "Charlotte":             "Charlotte FC",
    "Los Angeles Galaxy":    "LA Galaxy",
    # J1 League (TSDL → ESPN)
    "C-Osaka":               "Cerezo Osaka",
    "G-Osaka":               "Gamba Osaka",
    "Tokyo Verdy":           "Tokyo Verdy 1969",
    "Yokohama M.":           "Yokohama F. Marinos",
    "Nagoya":                "Nagoya Grampus",
    "Kawasaki":              "Kawasaki Frontale",
    "Tokyo":                 "FC Tokyo",
    "Kobe":                  "Vissel Kobe",
    "Kashima":               "Kashima Antlers",
    "Kashiwa":               "Kashiwa Reysol",
    "Hiroshima":             "Sanfrecce Hiroshima",
    "Shimizu":               "Shimizu S-Pulse",
    "Urawa":                 "Urawa Red Diamonds",
    "JEF United Chiba":      "JEF United Ichihara-Chiba",
    # ── TSDL abbreviated names → ESPN display names ──────────────────────────
    # 2. Bundesliga
    "Bielefeld":             "Arminia Bielefeld",
    "Munster":               "Preußen Münster",
    "Kiel":                  "Holstein Kiel",
    "Dusseldorf":            "Fortuna Düsseldorf",
    "Nurnberg":              "1. FC Nürnberg",
    "Furth":                 "SpVgg Greuther Fürth",
    "Braunschweig":          "TSV Eintracht Braunschweig",
    # A-League Men
    "WS Wanderers":          "Western Sydney Wanderers",
    "Melbourne City":        "Melbourne City FC",
    # Austrian Bundesliga
    "Tirol":                 "WSG Swarovski Tirol",
    "Ried":                  "SV Josko Ried",
    "Hartberg":              "TSV Hartberg",
    "BW Linz":               "FC Blau-Weiß Linz",
    "SK Rapid":              "Rapid Vienna",
    "Altach":                "SC Rheindorf Altach",
    # Brasileirão Série A
    "Gremio":                "Grêmio",
    "Bragantino":            "Red Bull Bragantino",
    "Botafogo RJ":           "Botafogo",
    "Chapecoense-SC":        "Chapecoense",
    "Sao Paulo":             "São Paulo",
    "Atletico-MG":           "Atlético-MG",
    "Vitoria":               "Vitória",
    "Vasco":                 "Vasco da Gama",
    # Championship
    "Blackburn":             "Blackburn Rovers",
    "Norwich":               "Norwich City",
    "Sheff Utd":             "Sheffield United",
    "West Brom":             "West Bromwich Albion",
    "Swansea":               "Swansea City",
    "Preston":               "Preston North End",
    "Leicester":             "Leicester City",
    "Coventry":              "Coventry City",
    "Sheff Wed":             "Sheffield Wednesday",
    "Charlton":              "Charlton Athletic",
    "Ipswich":               "Ipswich Town",
    "Hull":                  "Hull City",
    "QPR":                   "Queens Park Rangers",
    "Oxford Utd":            "Oxford United",
    "Stoke":                 "Stoke City",
    "Derby":                 "Derby County",
    "Birmingham":            "Birmingham City",
    # Chilean Primera División
    "Coquimbo":              "Coquimbo Unido",
    "Dep. Concepcion":       "Deportes Concepcion",
    "Nublense":              "Ñublense",
    "U. De Chile":           "Universidad de Chile",
    "A. Italiano":           "Audax Italiano",
    "U. Catolica":           "Universidad Católica",
    "U. De Concepcion":      "Universidad de Concepción",
    "Limache":               "Deportes Limache",
    "Everton":               "Everton CD",
    "U. Calera":             "Unión La Calera",
    # Chinese Super League
    "Shenzhen Peng City":    "Shenzhen Xinpengcheng",
    "Chongqing Tongliang":   "Chongqing Tonglianglong",
    "Zhejiang FC":           "Zhejiang Professional FC",
    "Henan FC":              "Henan Songshan Longmen",
    # Danish Superliga
    "Silkeborg":             "Silkeborg IF",
    "Nordsjaelland":         "FC Nordsjælland",
    "Midtjylland":           "FC Midtjylland",
    "Brondby":               "Brøndby IF",
    "Fredericia":            "FC Fredericia",
    "Viborg":                "Viborg FF",
    "FC Copenhagen":         "F.C. København",
    "Aarhus":                "AGF",
    "Sonderjyske":           "Sønderjyske Fodbold",
    "Vejle":                 "Vejle Boldklub",
    "Randers":               "Randers FC",
    "Odense":                "Odense Boldklub",
    # Eerste Divisie (Dutch second division)
    "Dordrecht":             "FC Dordrecht",
    "Helmond":               "Helmond Sport",
    "Cambuur":               "SC Cambuur",
    "Eindhoven":             "FC Eindhoven",
    "Maastricht":            "MVV Maastricht",
    "Waalwijk":              "RKC Waalwijk",
    "Jong Utrecht":          "Jong FC Utrecht",
    "Oss":                   "TOP Oss",
    "Den Bosch":             "FC Den Bosch",
    "Roda":                  "Roda JC Kerkrade",
    "Den Haag":              "ADO Den Haag",
    "Venlo":                 "VVV-Venlo",
    # Ekstraklasa (Poland)
    "Legia":                 "Legia Warszawa",
    "Wisla Plock":           "Wisła Płock",
    "Rakow":                 "Raków Częstochowa",
    "Lechia":                "KS Lechia Gdańsk",
    "Pogon Szczecin":        "Pogoń Szczecin",
    "Arka":                  "MZKS Arka Gdynia",
    "Lech":                  "Lech Poznan",
    "Gornik Zabrze":         "Górnik Zabrze",
    "Katowice":              "GKS Katowice",
    "Zaglebie":              "Zagłębie Lubin",
    "Korona":                "MKS Korona Kielce",
    "Piast":                 "Piast Gliwice",
    "Widzew Lodz":           "Widzew Łódź",
    "Termalica B-B.":        "Bruk-Bet Termalica Nieciecza",
    "Jagiellonia":           "Jagiellonia Bialystok",
    # Fortuna Liga (Czech)
    "Mlada Boleslav":        "Mladá Boleslav",
    "Pardubice":             "FK Pardubice",
    "Liberec":               "FC Slovan Liberec",
    "Karvina":               "MFK Karviná",
    "Plzen":                 "FC Viktoria Plzeň",
    "Jablonec":              "FK Jablonec",
    "Slovacko":              "1. FC Slovácko",
    "Ostrava":               "Baník Ostrava",
    "Bohemians":             "Bohemians Praha 1905",
    "Dukla Prague":          "Dukla Praha",
    "Zlin":                  "FC Zlín",
    "Hradec Kralove":        "FC Hradec Králové",
    "Slavia Prague":         "SK Slavia Praha",
    "Teplice":               "FK Teplice",
    # ISL (India)
    "East Bengal":           "East Bengal FC",
    "Jamshedpur":            "Jamshedpur FC",
    "Mohammedan":            "Mohammedan SC",
    "North East Utd":        "NorthEast United FC",
    "SC Delhi":              "Sporting Delhi",
    "Mohun Bagan":           "Mohun Bagan Super Giant",
    "Inter Kashi":           "Inter Kashi FC",
    "Punjab":                "Punjab FC",
    "Mumbai City":           "Mumbai City FC",
    "Goa":                   "FC Goa",
    "Chennaiyin":            "Chennaiyin FC",
    # La Liga 2
    "Andorra":               "FC Andorra",
    "Gijon":                 "Sporting Gijón",
    "Mirandes":              "Mirandés",
    "Zaragoza":              "Real Zaragoza",
    "La Coruna":             "Deportivo La Coruña",
    # League One
    "Lincoln":               "Lincoln City",
    "Wigan":                 "Wigan Athletic",
    "Huddersfield":          "Huddersfield Town",
    "Cardiff":               "Cardiff City",
    "Northampton":           "Northampton Town",
    "Exeter":                "Exeter City",
    "Rotherham":             "Rotherham United",
    "Doncaster":             "Doncaster Rovers",
    "Plymouth":              "Plymouth Argyle",
    "Mansfield":             "Mansfield Town",
    "Luton":                 "Luton Town",
    "Wycombe":               "Wycombe Wanderers",
    "Bolton":                "Bolton Wanderers",
    "Burton":                "Burton Albion",
    "Stockport":             "Stockport County",
    "Peterborough":          "Peterborough United",
    # League Two
    "Grimsby":               "Grimsby Town",
    "Colchester":            "Colchester United",
    "Swindon":               "Swindon Town",
    "Cambridge Utd":         "Cambridge United",
    "MK Dons":               "Milton Keynes Dons",
    "Cheltenham":            "Cheltenham Town",
    "Shrewsbury":            "Shrewsbury Town",
    "Newport":               "Newport County",
    "Tranmere":              "Tranmere Rovers",
    "Notts Co":              "Notts County",
    "Salford":               "Salford City",
    "Harrogate":             "Harrogate Town",
    "Crawley":               "Crawley Town",
    "Oldham":                "Oldham Athletic",
    "Crewe":                 "Crewe Alexandra",
    "Accrington":            "Accrington Stanley",
    "Fleetwood":             "Fleetwood Town",
    # Liga 1 Peru
    "U. de Deportes":        "Universitario de Deportes",
    "Alianza Atl.":          "Alianza Atlético de Sullana",
    "Moquegua":              "CD Moquegua",
    "Cajamarca":             "FC Cajamarca",
    "Sporting Cristal":      "Club Sporting Cristal",
    "AD Tarma":              "Asociación Deportiva Tarma",
    "Cusco":                 "Cusco FC",
    "Los Chankas":           "Los Chankas CYC",
    "Grau":                  "Club Atlético Grau",
    "Huancayo":              "Sport Huancayo",
    "Juan Pablo II":         "ADC Juan Pablo II",
    # Liga BetPlay (Colombia)
    "Aguilas":               "Rionegro Águilas Doradas",
    "Cucuta":                "Cúcuta Deportivo",
    "Tolima":                "Deportes Tolima",
    "Inter Bogota":          "Internacional de Bogotá",
    "Dep. Cali":             "Deportivo Cali",
    "Ind. Medellin":         "Independiente Medellín",
    "Pereira":               "Deportivo Pereira",
    "Junior":                "Atlético Junior",
    "Pasto":                 "Deportivo Pasto",
    "Chico":                 "Boyacá Chicó",
    "Fortaleza":             "Fortaleza CEIF",
    "Atl. Nacional":         "Atlético Nacional",
    "Alianza":               "Alianza Valledupar FC",
    "America De Cali":       "América de Cali",
    "Jaguares":              "Jaguares de Córdoba",
    # Liga Profesional (Argentina)
    "Independiente":         "CA Independiente",
    "Lanus":                 "CA Lanús",
    "Atl. Tucuman":          "Atlético Tucumán",
    "Estudiantes":           "Estudiantes de La Plata",
    "Talleres Cordoba":      "CA Talleres",
    "Sarmiento Junin":       "Sarmiento (Junín)",
    "Belgrano":              "Club Atlético Belgrano",
    "Rosario":               "Rosario Central",
    "Velez Sarsfield":       "Vélez Sarsfield",
    "Instituto":             "Instituto (Córdoba)",
    "Estudiantes Rio Cuarto":"Estudiantes de Río Cuarto",
    "Union Santa Fe":        "Club Atlético Unión de Santa Fe",
    "Ind. Rivadavia":        "Independiente Rivadavia",
    "Newells Old Boys":      "Newell's Old Boys",
    "Argentinos Jrs":        "Argentinos Juniors",
    "Gimnasia L.P.":         "Gimnasia La Plata",
    "Central Cordoba":       "Central Córdoba",
    "Dep. Riestra":          "Deportivo Riestra",
    "Huracan":               "Huracán",
    "Gimnasia Mendoza":      "Gimnasia (Mendoza)",
    # LigaPro Ecuador
    "Tecnico U.":            "Técnico Universitario",
    "LDU Quito":             "Liga de Quito",
    "Guayaquil City":        "Guayaquil City FC",
    "Libertad":              "Libertad (Ecuador)",
    "Manta":                 "Manta F.C.",
    "Ind. del Valle":        "Independiente del Valle",
    "Macara":                "Macará",
    "Delfin":                "Delfín",
    "Leones del Norte":      "Leones",
    "Dep. Cuenca":           "Deportivo Cuenca",
    # Ligue 2
    "Clermont":              "Clermont Foot",
    "Pau FC":                "Pau",
    "St. Etienne":           "Saint-Étienne",
    # MLS
    "NE Revolution":         "New England Revolution",
    "Houston Dynamo":        "Houston Dynamo FC",
    "Seattle Sounders":      "Seattle Sounders FC",
    "Orlando City":          "Orlando City SC",
    "Cincinnati":            "FC Cincinnati",
    "CF Montreal":           "CF Montréal",
    "Minnesota":             "Minnesota United FC",
    "Atlanta Utd":           "Atlanta United FC",
    "New York City":         "New York City FC",
    "St. Louis City":        "St. Louis CITY SC",
    "Chicago Fire":          "Chicago Fire FC",
    "Inter Miami":           "Inter Miami CF",
    # Primeira Liga
    "Nacional":              "C.D. Nacional",
    "Guimaraes":             "Vitória de Guimaraes",
    "Sporting":              "Sporting CP",
    # Pro League (Belgium)
    "St. Liege":             "Standard Liege",
    "Union SG":              "Union St.-Gilloise",
    "Charleroi":             "Royal Charleroi SC",
    "Waregem":               "Zulte-Waregem",
    "Leuven":                "OH Leuven",
    "St. Truiden":           "Sint-Truidense",
    # Qatar Stars League
    "Al Sailiya":            "Al-Sailiya",
    "Shamal":                "Al Shamal SC",
    "Al Arabi":              "Al-Arabi SC",
    "Umm-Salal":             "Umm-Salal SC",
    "Al Ahli Doha":          "Al-Ahli Doha",
    "Al-Wakra":              "Al-Wakrah",
    "Al-Duhail":             "Al Duhail",
    # Romanian Superliga
    "Farul Constanta":       "FC Farul Constanta",
    "CFR Cluj":              "CFR Cluj-Napoca",
    "U. Cluj":               "Universitatea Cluj",
    "FC Hermannstadt":       "Hermannstadt",
    "FC Rapid Bucuresti":    "Rapid Bucuresti",
    "Otelul":                "SC Oțelul Galați",
    "Petrolul":              "Petrolul Ploiesti",
    "Botosani":              "FC Botosani",
    "Univ. Craiova":         "CSU Craiova",
    "Csikszereda M. Ciuc":   "FK Csíkszereda Miercurea Ciuc",
    # Saudi Pro League
    "Al-Taawon":             "Al Taawoun",
    "Neom FC":               "Neom SC",
    # Serie B
    "Entella":               "Virtus Entella",
    # Super League (Greece)
    "AEL Larissa":           "Larissa FC",
    "AEK":                   "AEK Athens",
    "Asteras T.":            "Asteras Tripoli",
    "Panserraikos":          "Panserraikos FC",
    "Volos":                 "Volos NFC",
    # Swiss Super League
    "Lugano":                "FC Lugano",
    "Lausanne":              "Lausanne Sports",
    "Luzern":                "FC Luzern",
    "Zurich":                "FC Zürich",
    "Sion":                  "FC Sion",
    "Thun":                  "FC Thun",
    # Thai League 1
    "Port MTI FC":           "Port",
    "Pathum United":         "BG Pathum United",
    "Kanchanaburi":          "Kanchanaburi Power FC",
    "Ayutthaya Utd":         "Ayutthaya United",
    "Lamphun Warrior":       "Lamphun Warriors",
    "Prachuap":              "PT Prachuap",
    "Chiangrai":             "Chiangrai United",
    "Sukhothai":             "Sukhothai FC",
    "Bangkok Utd":           "True Bangkok United",
    "Ratchaburi":            "Ratchaburi Mitrphol",
    "Buriram":               "Buriram United",
    "Muangthong":            "Muangthong United",
    # Uruguayan Primera
    "Cerro CA":              "Cerro",
    "Maldonado":             "Deportivo Maldonado",
    "Juventud":              "Juventud de Las Piedras",
    "Defensor Sp.":          "Defensor Sporting",
    "Central Esp.":          "Central Español Fútbol Club",
    "Albion":                "Albion FC",
    "Liverpool M.":          "Liverpool",
    "Penarol":               "Peñarol",
    "Wanderers":             "Montevideo Wanderers",
    "Montevideo City":       "Montevideo City Torque",
    "Racing Montevideo":     "Racing (Montevideo)",
    # ── Abbreviated / alternate names → ESPN display names ────────────────────
    # Premier League
    "Newcastle Utd":         "Newcastle United",
    "Manchester Utd":        "Manchester United",
    "Nottm Forest":          "Nottingham Forest",
    "Nott'ham Forest":       "Nottingham Forest",
    "Wolves":                "Wolverhampton Wanderers",
    "Sheffield Utd":         "Sheffield United",
    # Bundesliga (Sofascore → ESPN)
    "Dortmund":              "Borussia Dortmund",
    "Leverkusen":            "Bayer Leverkusen",
    "Bayer 04 Leverkusen":   "Bayer Leverkusen",
    "Stuttgart":             "VfB Stuttgart",
    "Köln":                  "FC Cologne",
    "1. FC Köln":            "FC Cologne",
    "M'gladbach":            "Borussia Mönchengladbach",
    "FC St. Pauli":          "St. Pauli",
    "1. FSV Mainz 05":       "Mainz",
    # La Liga (Sofascore → ESPN)
    "Betis":                 "Real Betis",
    "CA Osasuna":            "Osasuna",
    "Celta de Vigo":         "Celta Vigo",
    "Valladolid":            "Real Valladolid",
    "Deportivo Alavés":      "Alavés",
    # Serie A (Sofascore → ESPN)
    "Milan":                 "AC Milan",
    "SS Lazio":              "Lazio",
    "SSC Napoli":            "Napoli",
    # Ligue 1 (Sofascore → ESPN)
    "Paris S-G":             "Paris Saint-Germain",
    "Olympique de Marseille":"Marseille",
    "Olympique Lyonnais":    "Lyon",
    "LOSC Lille":            "Lille",
    "FC Nantes":             "Nantes",
    # Primeira Liga (Sofascore → ESPN)
    "Porto":                 "FC Porto",
    "SL Benfica":            "Benfica",
    "Sp Braga":              "Braga",
    "Moreirense FC":         "Moreirense",
    "Rio Ave FC":            "Rio Ave",
    "Boavista":              "Boavista FC",
    "AVS Futebol SAD":       "AVS",
    "Casa Pia AC":           "Casa Pia",
    "Estrela da Amadora":    "Estrela",
    "Famalicao":             "FC Famalicao",
    "Vitoria de Guimaraes":  "Vitória de Guimaraes",
    # Eredivisie (Sofascore → ESPN)
    "SC Heerenveen":         "Heerenveen",
    "AFC Ajax":              "Ajax Amsterdam",
    "Twente":                "FC Twente",
    "Utrecht":               "FC Utrecht",
    "Heracles":              "Heracles Almelo",
    # Scottish Premiership
    "Dundee Utd":            "Dundee United",
    "Dundee FC":             "Dundee",
    "St. Mirren":            "St Mirren",
    "St. Johnstone":         "St Johnstone",
    # Hungarian NB I
    "Ferencváros":           "Ferencvaros",
    "Puskás Akadémia":       "Puskas Akademia",
    "Fehérvár":              "Fehervar",
    "Zalaegerszegi TE":      "Zalaegerszeg",
    # Süper Lig (Sofascore → ESPN)
    "Trabzonspor":           "Trabzonspor",
    "Sivasspor":             "Sivasspor",
    "Alanyaspor":            "Alanyaspor",
    "Antalyaspor":           "Antalyaspor",
    "Rizespor":              "Caykur Rizespor",
    "Beşiktaş JK":           "Besiktas",
    "Başakşehir FK":         "Istanbul Basaksehir",
    "Çaykur Rizespor":       "Caykur Rizespor",
    "Eyüpspor":              "Eyupspor",
    "Gençlerbirliği":        "Genclerbirligi",
    "Göztepe":               "Goztepe",
    "Kasımpaşa":             "Kasimpasa",
    # Austrian Bundesliga (Sofascore → ESPN)
    "LASK":                  "LASK Linz",
    "Rapid Wien":            "Rapid Vienna",
    "SK Rapid Wien":         "Rapid Vienna",
    "Sturm Graz":            "SK Sturm Graz",
    "FK Austria Wien":       "Austria Vienna",
    "FC Blau Weiss Linz":    "FC Blau-Weiß Linz",
    "Grazer AK 1902":        "Grazer AK",
    "Red Bull Salzburg":     "RB Salzburg",
    "SCR Altach":            "SC Rheindorf Altach",
    "SV Ried":               "SV Josko Ried",
    "WSG Tirol":             "WSG Swarovski Tirol",
    "Wolfsberger AC":        "Wolfsberger",
    # Belgian Pro League (Sofascore → ESPN)
    "Union St.Gilloise":     "Union St.-Gilloise",
    "St.Truiden":            "Sint-Truidense",
    "Royal Antwerp":         "Antwerp",
    "Standard Liege":        "Standard Liege",
    "Standard Liège":        "Standard Liege",
    "Genk":                  "Racing Genk",
    "KRC Genk":              "Racing Genk",
    "Gent":                  "KAA Gent",
    "RSC Anderlecht":        "Anderlecht",
    "Oud-Heverlee Leuven":   "OH Leuven",
    # Saudi Pro League (Sofascore → ESPN)
    "Al-Ahli":               "Al Ahli",
    "Al-Ettifaq":            "Al Ettifaq",
    "Al-Fateh":              "Al Fateh",
    "Al-Fayha":              "Al Fayha",
    "Al-Hazem":              "Al Hazem",
    "Al-Hilal":              "Al Hilal",
    "Al-Ittihad":            "Al Ittihad",
    "Al-Khaleej":            "Al Khaleej",
    "Al-Kholood":            "Al Kholood",
    "Al-Najma SC":           "Al Najma",
    "Al-Nassr":              "Al Nassr",
    "Al-Okhdood":            "Al Okhdood",
    "Al-Qadsiah":            "Al Qadsiah",
    "Al-Riyadh":             "Al Riyadh",
    "Al-Shabab":             "Al Shabab",
    "Al-Taawoun":            "Al Taawoun",
    "Damac FC":              "Damac",
    # Swiss Super League (Sofascore → ESPN)
    "BSC Young Boys":        "Young Boys",
    "Basel":                 "FC Basel",
    "FC Lausanne-Sport":     "Lausanne Sports",
    "FC St. Gallen 1879":    "St. Gallen",
    "FC Winterthur":         "Winterthur",
    "Grasshopper Club Zürich":"Grasshoppers",
    "Servette FC":           "Servette",
    # Romanian Superliga (Sofascore → ESPN)
    "CFR 1907 Cluj":         "CFR Cluj-Napoca",
    "FC Argeș Pitești":      "FC Arges",
    "FC Botoșani":           "FC Botosani",
    "FC Dinamo București":   "Dinamo Bucuresti",
    "FC Farul Constanța":    "FC Farul Constanta",
    "FC Rapid București":    "Rapid Bucuresti",
    "FC Petrolul Ploiești":  "Petrolul Ploiesti",
    "FC Universitatea Cluj":    "Universitatea Cluj",
    "Universitatea Craiova":    "CSU Craiova",
    # MLS (Sofascore → ESPN)
    "DC United":             "D.C. United",
    "Los Angeles FC":        "LAFC",
    "New York Red Bulls":    "Red Bull New York",
    "St.Louis City":         "St. Louis CITY SC",
    # Champions / Europa / Conference League extras
    "Bodø/Glimt":            "Bodo/Glimt",
    "FC København":          "F.C. København",
    "Qarabag FK":            "FK Qarabag",
    "FK Crvena zvezda":      "Red Star Belgrade",
    "FK Crvena Zvezda":      "Red Star Belgrade",
    "PAOK":                  "PAOK Salonika",
    "PAOK Thessaloniki":     "PAOK Salonika",
    "Salzburg":              "RB Salzburg",
    "Maccabi Tel Aviv":      "Maccabi Tel-Aviv",
    "AC Sparta Praha":       "Sparta Prague",
    "Jagiellonia Białystok": "Jagiellonia Bialystok",
    "Lech Poznań":           "Lech Poznan",
    "Raków Częstochowa":     "Raków Czestochowa",
    "RC Strasbourg":         "Strasbourg",
    "FC Lausanne-Sport":     "Lausanne Sports",
    "HNK Rijeka":            "Rijeka",
    "HŠK Zrinjski Mostar":   "Zrinjski Mostar",
    "Kuopion Palloseura":    "KuPS Kuopio",
    "SK Sigma Olomouc":      "Sigma Olomouc",
    "Westerlo":              "KVC Westerlo",
    "Sporting Charleroi":    "Royal Charleroi SC",
    "Zulte Waregem":         "Zulte-Waregem",
    "Cercle Brugge":         "Cercle Brugge KSV",
    "RAAL La Louviere":      "RAAL La Louvière",
    "FCV Dender EH":         "Dender",
    # 2. Bundesliga (FotMob → ESPN)
    "Magdeburg":             "1. FC Magdeburg",
    "Preussen Münster":      "Preußen Münster",
    "Eintracht Braunschweig": "TSV Eintracht Braunschweig",
    "Greuther Fürth":        "SpVgg Greuther Fürth",
    "Hertha BSC":            "Hertha Berlin",
    "Paderborn":             "SC Paderborn 07",
    "Darmstadt":             "SV Darmstadt 98",
    "Elversberg":            "SV 07 Elversberg",
    "Bochum":                "VfL Bochum",
    # La Liga 2 (FotMob → ESPN)
    "Almeria":               "Almería",
    "Burgos CF":             "Burgos",
    "Castellon":             "Castellón",
    "Deportivo La Coruna":   "Deportivo La Coruña",
    "Cordoba":               "Córdoba",
    "Cadiz":                 "Cádiz",
    "Malaga":                "Málaga",
    "Eibar":                 "Eibar",
    "SD Huesca":             "Huesca",
    "Cultural Leonesa":      "Cultural Leonesa",
    "CD Mirandes":           "Mirandés",
    "AD Ceuta FC":           "Ceuta",
    "Leganes":               "Leganés",
    "Real Sociedad B":       "Real Sociedad II",
    "Sporting Gijon":        "Sporting Gijón",
    "Real Valladolid":       "Real Valladolid",
    "Real Zaragoza":         "Real Zaragoza",
    "Las Palmas":            "Las Palmas",
    "Racing Santander":      "Racing Santander",
    "Albacete":              "Albacete",
    "Granada":               "Granada",
    "FC Andorra":            "FC Andorra",
    # Ligue 2 (FotMob → ESPN)
    "Nancy":                 "AS Nancy Lorraine",
    "Annecy FC":             "Annecy",
    "SC Bastia":             "Bastia",
    "Red Star":              "Red Star FC 93",
    "Rodez":                 "Rodez Aveyron",
    "Laval":                 "Stade Laval",
    "Reims":                 "Stade de Reims",
    "Saint-Etienne":         "Saint-Étienne",
    "Amiens":                "SC Amiens",
    # Serie B (FotMob → ESPN)
    "Sudtirol":              "Suditrol",
    "Avellino":              "US Avellino",
    # Conference League extras
    "Raków Częstochowa":     "Raków Częstochowa",
    "Jagiellonia Bialystok": "Jagiellonia Białystok",
    "FK Crvena Zvezda":      "Crvena zvezda",
    "FC Noah":               "Noah FC",
}


def _fuzzy_best(name: str, candidates: list[str], threshold: float = 0.65) -> str | None:
    """Cari string terbaik dari candidates menggunakan fuzzy matching. Return None jika < threshold."""
    from difflib import SequenceMatcher

    # Stopwords yang tidak boleh jadi basis match (suffix umum nama tim)
    _STOPWORDS = {"fc", "afc", "city", "town", "united", "county", "rovers",
                  "wanderers", "athletic", "albion", "north", "south", "east", "west"}

    def _first_meaningful_word(s: str) -> str:
        """Ambil kata pertama yang bukan stopword."""
        for w in s.lower().split():
            if w not in _STOPWORDS:
                return w
        return s.lower().split()[0]

    best, best_score = None, 0.0
    name_l = name.lower()
    name_first = _first_meaningful_word(name)

    for c in candidates:
        score = SequenceMatcher(None, name_l, c.lower()).ratio()
        if score > best_score:
            best_score, best = score, c

    if best_score < threshold:
        return None

    # Cek kata pertama bermakna harus ada di kandidat (hindari false match seperti
    # "Notts County" → "Newport County" atau "Grimsby Town" → "Shrewsbury Town")
    if best and name_first not in best.lower():
        return None

    return best


def _save_sofascore_team_stats(league: str):
    """Scrape + upsert Sofascore team stats ke TeamStats yang sudah ada di DB."""
    from difflib import SequenceMatcher
    from backend.models.database import SessionLocal
    db = SessionLocal()
    stats_list = sofascore_team_stats(league)
    existing_rows = db.query(TeamStats).filter(TeamStats.league == league).all()

    # Kumpulkan nama ESPN dari tabel matches untuk fuzzy match saat buat row baru
    from sqlalchemy import or_
    espn_names_raw = db.execute(
        __import__("sqlalchemy").text(
            "SELECT DISTINCT home_team FROM matches WHERE league=:lg "
            "UNION SELECT DISTINCT away_team FROM matches WHERE league=:lg"
        ),
        {"lg": league},
    ).fetchall()
    espn_names = [r[0] for r in espn_names_raw]

    SOFASCORE_FIELDS = {
        "sofascore_team_id",
        # Basic counts
        "matches_played", "goals_for", "goals_against", "avg_goals_for", "avg_goals_against",
        # Ringkasan
        "sc_avg_rating", "sc_assists_pm",
        # Serangan
        "avg_possession", "avg_shots", "avg_shots_on_target", "avg_corners",
        "avg_yellow_cards", "avg_red_cards",
        "big_chances_created_pm", "big_chances_missed_pm", "dribbles_pm",
        "sc_big_chances_pm", "sc_shots_off_target_pm", "sc_blocked_shots_pm",
        "sc_free_kicks_pm", "sc_hit_woodwork", "sc_fast_breaks", "sc_fast_break_goals",
        "sc_penalty_goals", "sc_penalties_taken", "sc_free_kick_goals", "sc_free_kick_shots",
        "sc_goals_inside_box", "sc_shots_inside_box", "sc_goals_outside_box", "sc_shots_outside_box",
        "sc_left_foot_goals", "sc_right_foot_goals", "sc_headed_goals",
        # Umpan
        "accurate_passes_pm", "accurate_passes_pct", "key_passes_pm",
        "sc_own_half_passes_pm", "sc_own_half_passes_pct",
        "sc_opp_half_passes_pm", "sc_opp_half_passes_pct",
        "sc_long_balls_pm", "sc_long_balls_pct",
        "sc_crosses_pm", "sc_crosses_pct",
        # Pertahanan
        "tackles_pm", "interceptions_pm", "clearances_pm", "fouls_pm",
        "clean_sheets", "clean_sheet_pct",
        "sc_saves_pm", "sc_ball_recovery_pm",
        "sc_errors_leading_to_shot", "sc_errors_leading_to_goal",
        "sc_penalties_committed", "sc_penalty_goals_conceded",
        "sc_clearances_off_line", "sc_last_man_tackles",
        # Duel & lainnya
        "sc_duels_won_pm", "sc_duels_won_pct",
        "sc_ground_duels_won_pm", "sc_ground_duels_won_pct",
        "sc_aerial_duels_won_pm", "sc_aerial_duels_won_pct",
        "sc_possession_lost_pm", "sc_throw_ins_pm", "sc_goal_kicks_pm", "sc_offsides_pm",
    }

    saved = 0
    for s in stats_list:
        sc_name = s.get("sofascore_team_name", "")

        # Prioritas: cocokkan via sofascore_team_id cache dulu
        best_row = None
        if s.get("sofascore_team_id"):
            best_row = next(
                (r for r in existing_rows if getattr(r, "sofascore_team_id", None) == s["sofascore_team_id"]),
                None,
            )

        # Fallback: fuzzy match ke existing TeamStats rows
        if not best_row:
            existing_names = [r.team_name for r in existing_rows]
            # Apply _TEAM_NAME_MAP dulu sebelum fuzzy agar nama Sofascore → ESPN bisa dicocokkan
            mapped_sc = _TEAM_NAME_MAP.get(sc_name, sc_name)
            matched_name = _fuzzy_best(mapped_sc, existing_names, threshold=0.82)
            if not matched_name and mapped_sc != sc_name:
                matched_name = _fuzzy_best(sc_name, existing_names, threshold=0.82)
            if matched_name:
                best_row = next(r for r in existing_rows if r.team_name == matched_name)
            else:
                logger.warning(f"[SofaStats] No match for '{sc_name}' in {league} — will create new row")

        if best_row:
            for field in SOFASCORE_FIELDS:
                val = s.get(field)
                if val is not None:
                    setattr(best_row, field, val)
            # Normalisasi nama tim ke ESPN display name jika ada di map
            mapped_name = _TEAM_NAME_MAP.get(best_row.team_name, best_row.team_name)
            if mapped_name != best_row.team_name:
                logger.info(f"[SofaStats] Rename '{best_row.team_name}' → '{mapped_name}'")
                best_row.team_name = mapped_name
            saved += 1
            logger.info(f"[SofaStats] Updated {best_row.team_name} ← '{sc_name}'")
        else:
            # Tidak ada row existing → buat baru
            # Coba manual map dulu, lalu fuzzy match ke ESPN names dari matches
            espn_name = _TEAM_NAME_MAP.get(sc_name) or _fuzzy_best(sc_name, espn_names, threshold=0.6) or sc_name
            if espn_name != sc_name:
                logger.info(f"[SofaStats] Name resolved: '{sc_name}' → '{espn_name}' (ESPN)")
            new_row = TeamStats(
                team_name = espn_name,
                league    = league,
                season    = s.get("season_name", ""),
            )
            for field in SOFASCORE_FIELDS:
                val = s.get(field)
                if val is not None and hasattr(new_row, field):
                    setattr(new_row, field, val)
            db.add(new_row)
            existing_rows.append(new_row)  # hindari duplikat dalam loop yang sama
            saved += 1
            logger.info(f"[SofaStats] Created new TeamStats: '{espn_name}' ({league})")

    db.commit()
    db.close()
    logger.info(f"[SofaStats] Saved {saved}/{len(stats_list)} team stats untuk {league}")


def _save_all_sofascore_stats():
    """Scrape + simpan Sofascore team stats untuk semua liga secara sequential."""
    for league in SOFASCORE_LEAGUES:
        try:
            _save_sofascore_team_stats(league)
            time.sleep(5)
        except Exception as e:
            logger.error(f"[SofaStats] Error untuk {league}: {e}")


def _save_uefa_feeder_stats(leagues: list[str]):
    """Scrape + simpan Sofascore team stats khusus liga domestik Eropa feeder UEFA."""
    for league in leagues:
        try:
            logger.info(f"[SofaStats UEFA] Scraping {league}...")
            _save_sofascore_team_stats(league)
            time.sleep(8)  # jeda lebih panjang untuk hindari rate-limit
        except Exception as e:
            logger.error(f"[SofaStats UEFA] Error untuk {league}: {e}")

    # Setelah semua Sofascore selesai, merge xG dari Understat/TSDL
    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        for league in leagues:
            try:
                if league in UNDERSTAT_LEAGUES:
                    xg_list = scrape_understat_stats(league)
                    source = "understat"
                elif league in TSDL_LEAGUES:
                    xg_list = scrape_tsdl_xg(league)
                    source = "tsdl"
                else:
                    continue

                if not xg_list:
                    logger.warning("[xG merge] Tidak ada data untuk %s", league)
                    continue

                fields = _XG_FIELDS | {"matches_played"} if source == "tsdl" else _XG_FIELDS
                updated = 0
                for s in xg_list:
                    s["team_name"] = _TEAM_NAME_MAP.get(s["team_name"], s["team_name"])
                    existing = db.query(TeamStats).filter(
                        TeamStats.team_name == s["team_name"],
                        TeamStats.league == league,
                    ).first()
                    if existing:
                        for key in fields:
                            val = s.get(key)
                            if val is not None:
                                setattr(existing, key, val)
                        updated += 1
                db.commit()
                logger.info("[xG merge] %s: %d updated (%s)", league, updated, source)
            except Exception as e:
                logger.error("[xG merge] Error untuk %s: %s", league, e)
    finally:
        db.close()


def _save_fixtures(league: str, db: Session):
    fixtures = scrape_fixtures(league)
    for f in fixtures:
        existing = db.query(Match).filter(
            Match.home_team == f["home_team"],
            Match.away_team == f["away_team"],
            Match.league == f["league"],
            Match.match_date == f["match_date"],
        ).first()

        if existing:
            existing.status = f["status"]
            existing.home_score = f["home_score"]
            existing.away_score = f["away_score"]
        else:
            db.add(Match(**f))

    db.commit()


_XG_FIELDS = {
    "xg", "xga", "xg_per_match", "xga_per_match",
    "xg_last5", "xga_last5",
    "xg_home_pm", "xga_home_pm", "xg_away_pm", "xga_away_pm",
    "xg_home_last5", "xga_home_last5", "xg_away_last5", "xga_away_last5",
    "ppda",
}


def _save_team_stats(league: str, db: Session):
    # FotMob = primary source (HTTP, no CF blocking) — goals/form/wins, but NO xG
    # FBref  = fallback (often blocked by CF in headless environments)
    # Understat = xG-specific source for Big 5 + Russian PL + Eredivisie
    stats_list = scrape_fotmob_team_stats(league)
    if not stats_list:
        logger.info("FotMob returned no data for %s, falling back to FBref", league)
        stats_list = scrape_team_stats(league)
    if not stats_list:
        logger.warning("_save_team_stats: no data for league '%s'", league)
        return

    for s in stats_list:
        # Normalisasi nama tim → ESPN display name
        s["team_name"] = _TEAM_NAME_MAP.get(s["team_name"], s["team_name"])

        # Match by team_name + league only — season format bisa beda antar sumber
        # (Sofascore: "Liga Portugal 25/26", FotMob/FBref: "2025-2026")
        existing = db.query(TeamStats).filter(
            TeamStats.team_name == s["team_name"],
            TeamStats.league == s["league"],
        ).first()

        if existing:
            for key, value in s.items():
                # FBref hanya return kolom xG/goals (sama seperti Understat dulu).
                # Kolom Sofascore (sc_*) tidak ada di dict ini, jadi tidak akan tersentuh.
                if value is not None:
                    setattr(existing, key, value)
        else:
            db.add(TeamStats(**s))

    db.commit()

    # ── Understat xG layer: merge xG fields untuk liga yang dicovernya ────────
    # FotMob tidak provide xG; Understat cover Big 5 + Russian PL + Eredivisie
    if league in UNDERSTAT_LEAGUES:
        logger.info("Fetching Understat xG for %s", league)
        xg_list = scrape_understat_stats(league)
        if not xg_list:
            logger.warning("Understat returned no data for %s", league)
            return

        for s in xg_list:
            s["team_name"] = _TEAM_NAME_MAP.get(s["team_name"], s["team_name"])
            existing = db.query(TeamStats).filter(
                TeamStats.team_name == s["team_name"],
                TeamStats.league == league,
            ).first()
            if existing:
                # Update hanya xG fields — jangan overwrite goals/form dari FotMob
                for key in _XG_FIELDS:
                    val = s.get(key)
                    if val is not None:
                        setattr(existing, key, val)
                logger.debug("Understat xG updated: %s [%s]", s["team_name"], league)
            else:
                logger.debug("Understat: tim tidak ada di DB — skip '%s' [%s]", s["team_name"], league)

        db.commit()
        logger.info("Understat xG merge done for %s", league)

    # ── thestatsdontlie xG layer: untuk liga yang tidak ada di Understat ──────
    elif league in TSDL_LEAGUES:
        logger.info("Fetching thestatsdontlie xG for %s", league)
        xg_list = scrape_tsdl_xg(league)
        if not xg_list:
            logger.warning("thestatsdontlie returned no data for %s", league)
            return

        for s in xg_list:
            s["team_name"] = _TEAM_NAME_MAP.get(s["team_name"], s["team_name"])
            existing = db.query(TeamStats).filter(
                TeamStats.team_name == s["team_name"],
                TeamStats.league == league,
            ).first()
            if existing:
                for key in _XG_FIELDS | {"matches_played"}:
                    val = s.get(key)
                    if val is not None:
                        setattr(existing, key, val)
                logger.debug("TSDL xG updated: %s [%s]", s["team_name"], league)
            else:
                logger.debug("TSDL: tim tidak ada di DB — skip '%s' [%s]", s["team_name"], league)

        db.commit()
        logger.info("TSDL xG merge done for %s", league)


def _get_team_stats_dict(team_name: str, league: str, db: Session) -> dict:
    stats = db.query(TeamStats).filter(
        TeamStats.team_name == team_name,
        TeamStats.league == league,
    ).first()
    return _stats_to_dict(stats) if stats else {"league": league}


def _get_h2h(home_team: str, away_team: str, db: Session) -> list[dict]:
    # Coba exact match dulu
    records = (
        db.query(HeadToHead)
        .filter(
            ((HeadToHead.home_team == home_team) & (HeadToHead.away_team == away_team))
            | ((HeadToHead.home_team == away_team) & (HeadToHead.away_team == home_team))
        )
        .order_by(HeadToHead.match_date.desc())
        .limit(5)
        .all()
    )

    # Fallback: LIKE match untuk handle perbedaan karakter (misal Fenerbahce vs Fenerbahçe)
    if not records:
        def _like(name: str) -> str:
            # Ambil 6 karakter pertama sebagai prefix untuk LIKE query
            return name[:6] + "%"
        records = (
            db.query(HeadToHead)
            .filter(
                (
                    HeadToHead.home_team.like(_like(home_team)) &
                    HeadToHead.away_team.like(_like(away_team))
                ) | (
                    HeadToHead.home_team.like(_like(away_team)) &
                    HeadToHead.away_team.like(_like(home_team))
                )
            )
            .order_by(HeadToHead.match_date.desc())
            .limit(5)
            .all()
        )

    return [
        {
            "home_team": r.home_team,
            "away_team": r.away_team,
            "match_date": r.match_date,
            "home_score": r.home_score,
            "away_score": r.away_score,
        }
        for r in records
    ]


def _match_to_dict(m: Match) -> dict:
    import json as _json
    best_bet = None
    if getattr(m, "best_bet", None):
        try:
            best_bet = _json.loads(m.best_bet)
        except Exception:
            pass
    forebet_data = None
    if getattr(m, "forebet_data", None):
        try:
            forebet_data = _json.loads(m.forebet_data)
        except Exception:
            pass
    return {
        "id": m.id,
        "home_team": m.home_team,
        "away_team": m.away_team,
        "home_team_sofascore_id": getattr(m, "home_team_sofascore_id", None),
        "away_team_sofascore_id": getattr(m, "away_team_sofascore_id", None),
        "match_date": m.match_date.isoformat() if m.match_date else None,
        "league": m.league,
        "status": m.status,
        "home_score": m.home_score,
        "away_score": m.away_score,
        "best_bet": best_bet,
        "forebet_url": getattr(m, "forebet_url", None),
        "forebet_data": forebet_data,
    }


def _prediction_to_dict(p: Prediction) -> dict:
    # Parse prediction_value → direction + numeric line
    # e.g. "Away -0.25" → ("Away", -0.25), "Over 2.5" → ("Over", 2.5), "Yes" → ("Yes", None)
    parts = (p.prediction_value or "").split(None, 1)
    direction = parts[0] if parts else ""
    try:
        line = float(parts[1]) if len(parts) > 1 else None
    except (ValueError, IndexError):
        line = None
    return {
        "id": p.id,
        "type": p.prediction_type,
        "value": p.prediction_value,
        "prediction": direction,
        "line": line,
        "confidence": p.confidence,
        "reasoning": p.reasoning,
        "model": p.ollama_model,
        "is_value_bet": p.is_value_bet,
        "value_bet_edge": p.value_bet_edge,
        "market_implied_prob": p.market_implied_prob,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def _stats_to_dict(s: TeamStats) -> dict:
    return {
        "team_name": s.team_name,
        "league": s.league,
        "season": s.season,
        "matches_played": s.matches_played,
        "goals_for": s.goals_for,
        "goals_against": s.goals_against,
        "xg": s.xg,
        "xga": s.xga,
        "xg_per_match": s.xg_per_match,
        "xga_per_match": s.xga_per_match,
        "avg_goals_for": s.avg_goals_for,
        "avg_goals_against": s.avg_goals_against,
        "form": s.form,
        "xg_last5":            getattr(s, "xg_last5", None),
        "xga_last5":           getattr(s, "xga_last5", None),
        "goals_for_last5":     getattr(s, "goals_for_last5", None),
        "goals_against_last5": getattr(s, "goals_against_last5", None),
        "xg_home_pm":          getattr(s, "xg_home_pm",  None),
        "xga_home_pm":         getattr(s, "xga_home_pm", None),
        "xg_away_pm":          getattr(s, "xg_away_pm",  None),
        "xga_away_pm":         getattr(s, "xga_away_pm", None),
        "avg_possession": s.avg_possession,
        "avg_shots": s.avg_shots,
        "avg_shots_on_target": s.avg_shots_on_target,
        "avg_corners": s.avg_corners,
        "ppda": getattr(s, "ppda", None),
        # Sofascore — ringkasan
        "sc_avg_rating":          getattr(s, "sc_avg_rating",          None),
        "sc_assists_pm":          getattr(s, "sc_assists_pm",          None),
        # Sofascore — serangan
        "avg_possession":         getattr(s, "avg_possession",         None),
        "avg_shots":              getattr(s, "avg_shots",              None),
        "avg_shots_on_target":    getattr(s, "avg_shots_on_target",    None),
        "avg_corners":            getattr(s, "avg_corners",            None),
        "avg_yellow_cards":       getattr(s, "avg_yellow_cards",       None),
        "avg_red_cards":          getattr(s, "avg_red_cards",          None),
        "big_chances_created_pm": getattr(s, "big_chances_created_pm", None),
        "big_chances_missed_pm":  getattr(s, "big_chances_missed_pm",  None),
        "dribbles_pm":            getattr(s, "dribbles_pm",            None),
        "sc_big_chances_pm":      getattr(s, "sc_big_chances_pm",      None),
        "sc_shots_off_target_pm": getattr(s, "sc_shots_off_target_pm", None),
        "sc_blocked_shots_pm":    getattr(s, "sc_blocked_shots_pm",    None),
        "sc_free_kicks_pm":       getattr(s, "sc_free_kicks_pm",       None),
        "sc_hit_woodwork":        getattr(s, "sc_hit_woodwork",        None),
        "sc_fast_breaks":         getattr(s, "sc_fast_breaks",         None),
        "sc_fast_break_goals":    getattr(s, "sc_fast_break_goals",    None),
        "sc_penalty_goals":       getattr(s, "sc_penalty_goals",       None),
        "sc_penalties_taken":     getattr(s, "sc_penalties_taken",     None),
        "sc_free_kick_goals":     getattr(s, "sc_free_kick_goals",     None),
        "sc_free_kick_shots":     getattr(s, "sc_free_kick_shots",     None),
        "sc_goals_inside_box":    getattr(s, "sc_goals_inside_box",    None),
        "sc_shots_inside_box":    getattr(s, "sc_shots_inside_box",    None),
        "sc_goals_outside_box":   getattr(s, "sc_goals_outside_box",   None),
        "sc_shots_outside_box":   getattr(s, "sc_shots_outside_box",   None),
        "sc_left_foot_goals":     getattr(s, "sc_left_foot_goals",     None),
        "sc_right_foot_goals":    getattr(s, "sc_right_foot_goals",    None),
        "sc_headed_goals":        getattr(s, "sc_headed_goals",        None),
        # Sofascore — umpan
        "accurate_passes_pct":    getattr(s, "accurate_passes_pct",    None),
        "key_passes_pm":          getattr(s, "key_passes_pm",          None),
        "sc_own_half_passes_pm":  getattr(s, "sc_own_half_passes_pm",  None),
        "sc_own_half_passes_pct": getattr(s, "sc_own_half_passes_pct", None),
        "sc_opp_half_passes_pm":  getattr(s, "sc_opp_half_passes_pm",  None),
        "sc_opp_half_passes_pct": getattr(s, "sc_opp_half_passes_pct", None),
        "sc_long_balls_pm":       getattr(s, "sc_long_balls_pm",       None),
        "sc_long_balls_pct":      getattr(s, "sc_long_balls_pct",      None),
        "sc_crosses_pm":          getattr(s, "sc_crosses_pm",          None),
        "sc_crosses_pct":         getattr(s, "sc_crosses_pct",         None),
        # Sofascore — pertahanan
        "tackles_pm":             getattr(s, "tackles_pm",             None),
        "interceptions_pm":       getattr(s, "interceptions_pm",       None),
        "clearances_pm":          getattr(s, "clearances_pm",          None),
        "fouls_pm":               getattr(s, "fouls_pm",               None),
        "clean_sheets":           getattr(s, "clean_sheets",           None),
        "clean_sheet_pct":        getattr(s, "clean_sheet_pct",        None),
        "sc_saves_pm":            getattr(s, "sc_saves_pm",            None),
        "sc_ball_recovery_pm":    getattr(s, "sc_ball_recovery_pm",    None),
        "sc_errors_leading_to_shot":  getattr(s, "sc_errors_leading_to_shot",  None),
        "sc_errors_leading_to_goal":  getattr(s, "sc_errors_leading_to_goal",  None),
        "sc_penalties_committed":     getattr(s, "sc_penalties_committed",     None),
        "sc_penalty_goals_conceded":  getattr(s, "sc_penalty_goals_conceded",  None),
        "sc_clearances_off_line":     getattr(s, "sc_clearances_off_line",     None),
        "sc_last_man_tackles":        getattr(s, "sc_last_man_tackles",        None),
        # Sofascore — duel & lainnya
        "sc_duels_won_pm":        getattr(s, "sc_duels_won_pm",        None),
        "sc_duels_won_pct":       getattr(s, "sc_duels_won_pct",       None),
        "sc_ground_duels_won_pm": getattr(s, "sc_ground_duels_won_pm", None),
        "sc_ground_duels_won_pct":getattr(s, "sc_ground_duels_won_pct",None),
        "sc_aerial_duels_won_pm": getattr(s, "sc_aerial_duels_won_pm", None),
        "sc_aerial_duels_won_pct":getattr(s, "sc_aerial_duels_won_pct",None),
        "sc_possession_lost_pm":  getattr(s, "sc_possession_lost_pm",  None),
        "sc_throw_ins_pm":        getattr(s, "sc_throw_ins_pm",        None),
        "sc_goal_kicks_pm":       getattr(s, "sc_goal_kicks_pm",       None),
        "sc_offsides_pm":         getattr(s, "sc_offsides_pm",         None),
        "sc_xg_per_match":        getattr(s, "sc_xg_per_match",        None),
        "sc_xga_per_match":       getattr(s, "sc_xga_per_match",       None),
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
    }


def _accuracy_query(
    db: Session,
    prediction_type: str | None = None,
    league: str | None = None,
) -> dict:
    """Helper: hitung accuracy untuk filter tertentu."""
    query = (
        db.query(AccuracyLog)
        .join(Prediction, AccuracyLog.prediction_id == Prediction.id)
        .join(Match, Prediction.match_id == Match.id)
        .filter(AccuracyLog.was_correct.isnot(None))
    )
    if prediction_type:
        query = query.filter(Prediction.prediction_type == prediction_type)
    if league:
        query = query.filter(Match.league == league)

    total = query.count()
    correct = query.filter(AccuracyLog.was_correct == True).count()  # noqa: E712
    accuracy = round(correct / total, 3) if total > 0 else None

    return {
        "total": total,
        "correct": correct,
        "accuracy": accuracy,
        "accuracy_pct": f"{accuracy * 100:.1f}%" if accuracy is not None else "N/A",
    }


# ──────────────────────────────────────────────────────────────────────────────
# GAP (Generalised Attacking Performance) — Wheatcroft 2020
# ──────────────────────────────────────────────────────────────────────────────

@router.post("/gap/fit")
def fit_gap_coefficients(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    train_only: bool = False,
):
    """
    Fit GAP logistic regression coefficients dari historical match data.
    train_only=true: hanya pakai data sebelum 6 bulan lalu (train set).
    """
    def _fit():
        from backend.core.math.gap import fit_gap_model
        from backend.core.eval.split import get_cutoff_date
        cutoff = get_cutoff_date() if train_only else None
        result = fit_gap_model(db, cutoff_date=cutoff)
        logger.info(f"[GAP] Fit complete (train_only={train_only}): {result}")
    background_tasks.add_task(_fit)
    return {"message": "GAP model fitting started in background", "train_only": train_only}


@router.get("/scrape/tsdl/preview")
def preview_tsdl_xg(league: str, db: Session = Depends(get_db)):
    """
    Dry-run TSDL xG scrape: scrape tanpa save ke DB.
    Return per tim: nama dari TSDL, nama setelah mapping, apakah ada di TeamStats, xG/xGA.
    Berguna untuk debug name mismatch sebelum scrape sungguhan.
    """
    if league not in TSDL_LEAGUES:
        raise HTTPException(status_code=400, detail=f"League '{league}' tidak ada di TSDL_LEAGUES")

    xg_list = scrape_tsdl_xg(league)
    if not xg_list:
        return {"league": league, "count": 0, "teams": [], "warning": "Tidak ada data dari TSDL"}

    from backend.scraper.thestatsdontlie import LEAGUE_URL_MAP
    _ESPN_TO_TS_LEAGUE: dict[str, str] = {
        "Australian A-League Men":    "A-League Men",
        "Indian Super League":        "ISL",
        "Colombian Primera A":        "Liga BetPlay",
        "Argentine Liga Profesional": "Liga Profesional",
        "Argentine Nacional B":       "Primera Nacional",
        "Brazilian Serie B":          "Brasileirão Série B",
    }
    ts_league = _ESPN_TO_TS_LEAGUE.get(league, league)

    results = []
    matched = 0
    for s in xg_list:
        tsdl_name = s["team_name"]
        mapped_name = _TEAM_NAME_MAP.get(tsdl_name, tsdl_name)
        existing = db.query(TeamStats).filter(
            TeamStats.team_name == mapped_name,
            TeamStats.league == ts_league,
        ).first()
        results.append({
            "tsdl_name":    tsdl_name,
            "mapped_name":  mapped_name,
            "name_changed": tsdl_name != mapped_name,
            "found_in_db":  existing is not None,
            "xg_per_match":  s.get("xg_per_match"),
            "xga_per_match": s.get("xga_per_match"),
            "matches_played": s.get("matches_played"),
        })
        if existing:
            matched += 1

    not_found = [r["tsdl_name"] for r in results if not r["found_in_db"]]
    return {
        "league":      league,
        "count":       len(results),
        "matched":     matched,
        "not_found":   not_found,
        "teams":       results,
    }


@router.post("/scrape/xg")
def scrape_xg_only(league: str, db: Session = Depends(get_db)):
    """
    Scrape xG stats untuk satu liga dan update TeamStats — tanpa FotMob/goals.
    Priority: Understat (Big 5 + RusPL + Eredivisie) → TSDL fallback.
    Update hanya _XG_FIELDS (+ matches_played untuk TSDL).
    """
    if league in UNDERSTAT_LEAGUES:
        source = "understat"
        xg_list = scrape_understat_stats(league)
    elif league in TSDL_LEAGUES:
        source = "tsdl"
        xg_list = scrape_tsdl_xg(league)
    else:
        raise HTTPException(
            status_code=400,
            detail=f"League '{league}' tidak didukung Understat maupun TSDL"
        )

    if not xg_list:
        return {"league": league, "source": source, "updated": 0, "not_found": [], "warning": "Tidak ada data"}

    fields = _XG_FIELDS | {"matches_played"} if source == "tsdl" else _XG_FIELDS

    updated, not_found = 0, []
    for s in xg_list:
        s["team_name"] = _TEAM_NAME_MAP.get(s["team_name"], s["team_name"])
        existing = db.query(TeamStats).filter(
            TeamStats.team_name == s["team_name"],
            TeamStats.league == league,
        ).first()
        if not existing:
            not_found.append(s["team_name"])
            continue
        for key in fields:
            val = s.get(key)
            if val is not None:
                setattr(existing, key, val)
        updated += 1

    db.commit()
    logger.info("scrape/xg: %s — %d updated, %d not found (%s)", league, updated, len(not_found), source)
    return {"league": league, "source": source, "updated": updated, "not_found": not_found}


@router.get("/gap/coefficients")
def get_gap_coefficients():
    """Lihat koefisien GAP logistic regression saat ini."""
    from backend.core.math.gap import load_gap_coeffs, load_gap_btts_coeffs
    return {"ou": load_gap_coeffs(), "btts": load_gap_btts_coeffs()}


# ─── Dixon-Coles Rho Fitting ───────────────────────────────────────────────────

@router.post("/dc/fit")
def fit_dc_rho_endpoint(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    train_only: bool = False,
):
    """
    Fit Dixon-Coles rho parameter dari historical match data via MLE.
    Hasil disimpan ke dc_rho.json dan langsung dipakai oleh ensemble model.
    train_only=true: hanya pakai data sebelum 6 bulan lalu (train set).
    """
    def _fit():
        from backend.core.math.dc_fit import fit_dc_rho
        from backend.core.eval.split import get_cutoff_date
        cutoff = get_cutoff_date() if train_only else None
        result = fit_dc_rho(db, cutoff_date=cutoff)
        logger.info(f"[DC fit] Complete: {result}")
    background_tasks.add_task(_fit)
    return {"message": "DC rho fitting started in background", "train_only": train_only}


@router.get("/dc/rho")
def get_dc_rho():
    """Lihat DC rho parameter saat ini (dari dc_rho.json atau default)."""
    from backend.core.math.dc_fit import load_dc_rho
    rho_l, rho_c = load_dc_rho()
    from backend.core.config import DC_RHO_DEFAULT, DC_RHO_CUP_DEFAULT
    return {
        "rho_league": rho_l,
        "rho_cup": rho_c,
        "defaults": {"league": DC_RHO_DEFAULT, "cup": DC_RHO_CUP_DEFAULT},
    }


@router.post("/gap/fit/btts")
def fit_gap_btts_coefficients(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    train_only: bool = False,
):
    """
    Fit GAP BTTS logistic regression coefficients dari historical match data.
    train_only=true: hanya pakai data sebelum 6 bulan lalu (train set).
    """
    def _fit():
        from backend.core.math.gap import fit_gap_btts_model
        from backend.core.eval.split import get_cutoff_date
        cutoff = get_cutoff_date() if train_only else None
        result = fit_gap_btts_model(db, cutoff_date=cutoff)
        logger.info(f"[GAP-BTTS] Fit complete (train_only={train_only}): {result}")
    background_tasks.add_task(_fit)
    return {"message": "GAP BTTS model fitting started in background", "train_only": train_only}


# ─── Eval: Train/Test Split Accuracy ──────────────────────────────────────────

@router.get("/eval/accuracy")
def eval_accuracy_split(
    split: str = "test",
    prediction_type: str | None = None,
    league: str | None = None,
    lookback_days: int = 180,
    db: Session = Depends(get_db),
):
    """
    Accuracy per market, split by train/test boundary.

    split: "test"  → last {lookback_days} days (default 180)
           "train" → everything before that
           "all"   → no split, semua data

    Berguna untuk deteksi in-sample overfitting:
    jika train accuracy >> test accuracy, model/gate overfit.
    """
    from backend.core.eval.split import get_train_test_split, get_accuracy_from_rows, get_cutoff_date

    cutoff = get_cutoff_date(lookback_days)
    train_rows, test_rows = get_train_test_split(
        db,
        cutoff_date=cutoff,
        prediction_type=prediction_type,
        league=league,
    )

    if split == "train":
        rows = train_rows
    elif split == "test":
        rows = test_rows
    else:  # "all"
        rows = train_rows + test_rows

    accuracy = get_accuracy_from_rows(rows)

    return {
        "split":         split,
        "cutoff_date":   cutoff.date().isoformat(),
        "lookback_days": lookback_days,
        "n_train":       len(train_rows),
        "n_test":        len(test_rows),
        "filter":        {"prediction_type": prediction_type, "league": league},
        "accuracy":      accuracy,
    }


@router.get("/eval/gate-audit")
def eval_gate_audit(
    split: str = "test",
    lookback_days: int = 180,
    db: Session = Depends(get_db),
):
    """
    Gate audit report: train/test accuracy gap per market + known gate risk labels.
    Overfit signal: jika train accuracy >> test accuracy (gap > 5%), ada gate overfitting.
    """
    from backend.core.eval.gate_audit import audit_from_accuracy_log
    return audit_from_accuracy_log(db, split=split, lookback_days=lookback_days)


@router.post("/calibration/fit")
def fit_platt_calibration(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    train_only: bool = True,
):
    """
    Fit Platt scaling coefficients per market dari AccuracyLog data.
    train_only=true (default): hanya pakai data sebelum 6 bulan lalu.
    Hasil disimpan ke platt_coefficients.json.
    """
    def _fit():
        from backend.core.eval.calibration import fit_platt_scaling
        from backend.core.eval.split import get_cutoff_date
        cutoff = get_cutoff_date() if train_only else None
        result = fit_platt_scaling(db, cutoff_date=cutoff)
        logger.info(f"[Platt] Fit complete: {list(result.keys())}")
    background_tasks.add_task(_fit)
    return {"message": "Platt scaling calibration started in background", "train_only": train_only}


@router.get("/calibration/diagram")
def get_reliability_diagram(
    db: Session = Depends(get_db),
    n_bins: int = 10,
):
    """
    Reliability diagram: predicted confidence vs actual win rate per market per bin.
    Ideal calibration: bin_center ≈ actual_rate (diagonal line).
    """
    from backend.core.eval.calibration import reliability_diagram
    return reliability_diagram(db, n_bins=n_bins)


@router.get("/calibration/coefficients")
def get_platt_coefficients():
    """Lihat Platt scaling coefficients saat ini (dari platt_coefficients.json)."""
    from backend.core.eval.calibration import load_platt_coeffs
    coeffs = load_platt_coeffs()
    if not coeffs:
        return {"message": "Belum di-fit. Jalankan POST /api/calibration/fit terlebih dahulu."}
    return coeffs


@router.get("/eval/nb-sweep")
def eval_nb_sweep(
    lookback_days: int = 180,
    db: Session = Depends(get_db),
):
    """
    Instruksi untuk NB weight sweep + current test accuracy baseline.
    Untuk menjalankan sweep: restart backend dengan NB_WEIGHT_LEAGUE=0.50
    lalu jalankan backtest_25.py, bandingkan hasilnya.
    """
    from backend.core.eval.gate_audit import nb_weight_sweep
    return nb_weight_sweep(db, lookback_days=lookback_days)
