from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from sqlalchemy import func
from sqlalchemy.orm import Session
from datetime import datetime, timedelta
import uuid
import threading
import time
import logging
from concurrent.futures import ThreadPoolExecutor

from dotenv import load_dotenv
load_dotenv()

from backend.models.database import (
    get_db, Match, TeamStats, HeadToHead, Prediction,
    MatchStatistics, Standing, AccuracyLog, MatchOdds, MatchLineup
)
from backend.services.odds_service import (
    fetch_and_save_odds, get_raw_odds, get_odds_summary, detect_value_bets
)
from backend.scraper.fbref import scrape_fixtures, scrape_team_stats, LEAGUES
from backend.scraper.understat import (
    scrape_team_stats as understat_team_stats,
    scrape_recent_matches as understat_recent_matches,
    LEAGUES as UNDERSTAT_LEAGUES,
)
from backend.scraper.espn import (
    scrape_fixtures as espn_scrape_fixtures,
    scrape_past_results as espn_scrape_past,
    scrape_standings as espn_scrape_standings,
    LEAGUES as ESPN_LEAGUES,
)
from backend.services.ollama_service import check_ollama_connection
from backend.services.prediction_service import PredictionService

router = APIRouter()
logger = logging.getLogger(__name__)

from backend.services.ollama_service import DEFAULT_MODEL as _DEFAULT_MODEL


# ─── Async predict task store ─────────────────────────────────────────────────

_predict_tasks: dict[str, dict] = {}
_predict_tasks_lock = threading.Lock()
_predict_executor = ThreadPoolExecutor(max_workers=2)
_TASK_TTL = 30 * 60  # 30 menit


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


def _run_predict_task(task_id: str, match_id: int, model: str, backtest: bool = False):
    """Runs in background thread. Creates own DB session."""
    from backend.models.database import SessionLocal
    from concurrent.futures import ThreadPoolExecutor as _Inner, TimeoutError as _Timeout

    db = SessionLocal()

    def _do():
        svc = PredictionService(db=db, model=model)
        return svc.predict_by_match_id(match_id, backtest=backtest)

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
    db: Session = Depends(get_db),
):
    """Ambil daftar pertandingan upcoming atau finished."""
    query = db.query(Match)

    if league:
        query = query.filter(Match.league == league)
    if status:
        query = query.filter(Match.status == status)
    if status == "scheduled":
        cutoff = datetime.utcnow() + timedelta(days=days_ahead)
        query = query.filter(Match.match_date <= cutoff)

    matches = query.order_by(Match.match_date.asc()).all()
    return [_match_to_dict(m) for m in matches]


@router.get("/matches/{match_id}")
def get_match_detail(match_id: int, db: Session = Depends(get_db)):
    """Ambil detail pertandingan beserta prediksi."""
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    predictions = db.query(Prediction).filter(Prediction.match_id == match_id).all()
    return {
        **_match_to_dict(match),
        "predictions": [_prediction_to_dict(p) for p in predictions],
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
    return [_stats_to_dict(s) for s in stats]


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
    background_tasks.add_task(_save_espn_fixtures, league, db)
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


@router.post("/scrape/espn/all")
def trigger_espn_all(background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Scrape fixtures + past results + standings semua liga dari ESPN."""
    def _run_all():
        for league in ESPN_LEAGUES:
            _save_espn_fixtures(league, db)
            _save_espn_standings(league, db)
        # Otomatis evaluasi akurasi setelah semua fixture diupdate
        svc = PredictionService(db=db)
        svc.check_accuracy()
    background_tasks.add_task(_run_all)
    return {"message": f"ESPN scraping semua {len(ESPN_LEAGUES)} liga dimulai"}


# ─── Understat Scraping ───────────────────────────────────────────────────────

@router.post("/scrape/understat/stats")
def trigger_understat_stats(
    league: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Scrape team stats dari Understat (xG, xGA, form) untuk satu liga."""
    if league not in UNDERSTAT_LEAGUES:
        raise HTTPException(
            status_code=400,
            detail=f"League '{league}' tidak tersedia. Pilihan: {list(UNDERSTAT_LEAGUES.keys())}",
        )
    background_tasks.add_task(_save_understat_stats, league, db)
    return {"message": f"Understat stats scraping untuk {league} dimulai"}


@router.post("/scrape/understat/all")
def trigger_understat_all(background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Scrape stats semua liga dari Understat secara sequential."""
    def _sequential():
        for league in UNDERSTAT_LEAGUES:
            _save_understat_stats(league, db)
            time.sleep(3)
    background_tasks.add_task(_sequential)
    return {"message": f"Understat scraping semua {len(UNDERSTAT_LEAGUES)} liga dimulai (sequential)"}


@router.get("/standings")
def get_standings(
    league: str | None = None,
    db: Session = Depends(get_db),
):
    """Ambil klasemen liga."""
    query = db.query(Standing)
    if league:
        query = query.filter(Standing.league == league)
    standings = query.order_by(Standing.league, Standing.position).all()
    return [
        {
            "league": s.league,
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


@router.post("/predict/{match_id}")
def predict(match_id: int, model: str = _DEFAULT_MODEL, backtest: bool = False):
    """
    Submit prediksi sebagai background task.
    backtest=true: izinkan predict finished match, hasil evaluasi disertakan saat done.
    Langsung return task_id, client polling GET /predict/task/{task_id}.
    """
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
        }
    _predict_executor.submit(_run_predict_task, task_id, match_id, model, backtest)
    return {"task_id": task_id, "status": "processing", "backtest": backtest}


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


@router.post("/scrape/odds/all")
def scrape_odds_all(
    days_ahead: int = 7,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
):
    """Fetch odds untuk semua scheduled matches dalam X hari ke depan."""
    from datetime import timedelta
    cutoff  = datetime.utcnow() + timedelta(days=days_ahead)
    matches = db.query(Match).filter(
        Match.status == "scheduled",
        Match.match_date <= cutoff,
    ).all()

    def _run():
        for m in matches:
            try:
                fetch_and_save_odds(m.id, db)
                detect_value_bets(m.id, db)
            except Exception as e:
                logger.error(f"Odds scrape failed for match {m.id}: {e}")

    if background_tasks:
        background_tasks.add_task(_run)
    else:
        _run()

    return {"message": f"Scraping odds untuk {len(matches)} matches dimulai"}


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
        "scraped_at":     lineup.scraped_at.isoformat() if lineup.scraped_at else None,
    }


def _run_sofascore_scrape(match_id: int):
    """Background task: find Sofascore event ID → scrape → simpan ke MatchLineup."""
    import json as _json
    from backend.models.database import SessionLocal
    from backend.scraper.sofascore import find_event_id, scrape_match_data

    db = SessionLocal()
    try:
        match = db.query(Match).filter(Match.id == match_id).first()
        if not match or not match.match_date:
            logger.warning(f"[Sofascore] Match {match_id} tidak ditemukan atau tidak punya tanggal")
            return

        # 1. Cari Sofascore event ID
        # Cek cache di MatchLineup terlebih dulu (sofascore_id di Match = ESPN ID, bukan Sofascore)
        cached_lineup = db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()
        event_id = cached_lineup.sofascore_event_id if cached_lineup else None

        if not event_id:
            logger.info(f"[Sofascore] Mencari event ID untuk {match.home_team} vs {match.away_team}...")
            event_id = find_event_id(match.home_team, match.away_team, match.match_date)
            if not event_id:
                logger.warning(f"[Sofascore] Event ID tidak ditemukan untuk match {match_id}")
                return

        # 2. Scrape data
        logger.info(f"[Sofascore] Scraping event {event_id}...")
        data = scrape_match_data(event_id)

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
        lineup.scraped_at     = datetime.utcnow()
        db.commit()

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

    except Exception as e:
        logger.error(f"[Sofascore] Error scraping match {match_id}: {e}", exc_info=True)
    finally:
        db.close()


# ─── Forebet Scraper ──────────────────────────────────────────────────────────

from pydantic import BaseModel

class ForebetUrlBody(BaseModel):
    url: str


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


@router.post("/scrape/odds/{match_id}")
def scrape_odds_for_match(match_id: int, db: Session = Depends(get_db)):
    """Fetch + simpan odds untuk satu match, lalu run value bet detection."""
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")
    saved = fetch_and_save_odds(match_id, db)
    vbs   = detect_value_bets(match_id, db)
    return {
        "match_id":     match_id,
        "odds_saved":   saved,
        "value_bets":   len(vbs),
        "value_bet_list": vbs,
    }


@router.get("/predict/backtest/summary")
def backtest_summary(league: str | None = None, db: Session = Depends(get_db)):
    """Evaluasi semua finished matches yang punya predictions — batch backtest summary."""
    svc = PredictionService(db=db)
    return svc.get_backtest_summary(league=league)


@router.get("/predict/backtest/candidates")
def backtest_candidates(
    league: str | None = None,
    limit: int = 50,
    db: Session = Depends(get_db),
):
    """Finished matches yang belum punya predictions — kandidat untuk backtest."""
    from sqlalchemy import exists as sa_exists
    q = (
        db.query(Match)
        .filter(
            Match.status == "finished",
            Match.home_score.isnot(None),
            ~sa_exists().where(Prediction.match_id == Match.id),
        )
    )
    if league:
        q = q.filter(Match.league == league)
    matches = q.order_by(Match.match_date.desc()).limit(limit).all()
    return [
        {
            "id":         m.id,
            "home_team":  m.home_team,
            "away_team":  m.away_team,
            "home_score": m.home_score,
            "away_score": m.away_score,
            "match_date": m.match_date.isoformat() if m.match_date else None,
            "league":     m.league,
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
    """Daftar liga yang tersedia."""
    return [{"name": name, "id": info["id"]} for name, info in LEAGUES.items()]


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
        }
        for al, p, m in recent
    ]

    return {
        "overall": overall,
        "per_type": per_type,
        "per_league": per_league,
        "recent": recent_list,
    }


# ─── Scheduler ───────────────────────────────────────────────────────────────

@router.get("/scheduler/status")
def scheduler_status():
    """Status scheduler dan semua jobs."""
    from backend.services.scheduler import get_scheduler_status
    return get_scheduler_status()


@router.post("/scheduler/run/{job_id}")
def scheduler_run_job(job_id: str, background_tasks: BackgroundTasks):
    """Trigger job scheduler secara manual."""
    from backend.services.scheduler import (
        job_scrape_fixtures, job_scrape_standings,
        job_scrape_fbref_stats, job_auto_predict, job_check_accuracy,
    )
    job_map = {
        "scrape_fixtures": job_scrape_fixtures,
        "scrape_standings": job_scrape_standings,
        "scrape_fbref_stats": job_scrape_fbref_stats,
        "auto_predict": job_auto_predict,
        "check_accuracy": job_check_accuracy,
    }
    fn = job_map.get(job_id)
    if not fn:
        raise HTTPException(
            status_code=404,
            detail=f"Job '{job_id}' tidak ditemukan. Pilihan: {list(job_map.keys())}",
        )
    background_tasks.add_task(fn)
    return {"message": f"Job '{job_id}' dimulai"}


# ─── Internal helpers ──────────────────────────────────────────────────────────

def _save_espn_fixtures(league: str, db: Session):
    """Simpan upcoming fixtures + past results dari ESPN ke DB."""
    upcoming = espn_scrape_fixtures(league, days_ahead=14)
    past = espn_scrape_past(league, days_back=30)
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
    "Brighton":              "Brighton & Hove Albion",
    "Tottenham":             "Tottenham Hotspur",
    "West Ham":              "West Ham United",
    "Leeds":                 "Leeds United",
    # Bundesliga
    "FC Heidenheim":         "1. FC Heidenheim 1846",
    "Union Berlin":          "1. FC Union Berlin",
    "Borussia M.Gladbach":   "Borussia Mönchengladbach",
    "Augsburg":              "FC Augsburg",
    "Hamburger SV":          "Hamburg SV",
    "Mainz 05":              "Mainz",
    "RasenBallsport Leipzig":"RB Leipzig",
    "Freiburg":              "SC Freiburg",
    "Hoffenheim":            "TSG Hoffenheim",
    "Wolfsburg":             "VfL Wolfsburg",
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
}


def _save_understat_stats(league: str, db: Session):
    """Simpan team stats dari Understat ke DB (upsert)."""
    stats_list = understat_team_stats(league)
    saved = 0
    for s in stats_list:
        # Buang key yang tidak ada di schema (_ppda, _wins, dll)
        clean = {k: v for k, v in s.items() if not k.startswith("_")}
        # Normalize nama tim ke format ESPN
        clean["team_name"] = _TEAM_NAME_MAP.get(clean["team_name"], clean["team_name"])
        existing = db.query(TeamStats).filter(
            TeamStats.team_name == clean["team_name"],
            TeamStats.league == clean["league"],
        ).first()
        if existing:
            for key, value in clean.items():
                setattr(existing, key, value)
        else:
            db.add(TeamStats(**clean))
        saved += 1
    db.commit()
    logger.info(f"Understat: saved {saved} team stats untuk {league}")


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


def _save_team_stats(league: str, db: Session):
    stats_list = scrape_team_stats(league)
    for s in stats_list:
        existing = db.query(TeamStats).filter(
            TeamStats.team_name == s["team_name"],
            TeamStats.league == s["league"],
            TeamStats.season == s["season"],
        ).first()

        if existing:
            for key, value in s.items():
                setattr(existing, key, value)
        else:
            db.add(TeamStats(**s))

    db.commit()


def _get_team_stats_dict(team_name: str, league: str, db: Session) -> dict:
    stats = db.query(TeamStats).filter(
        TeamStats.team_name == team_name,
        TeamStats.league == league,
    ).first()
    return _stats_to_dict(stats) if stats else {"league": league}


def _get_h2h(home_team: str, away_team: str, db: Session) -> list[dict]:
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
    return {
        "id": m.id,
        "home_team": m.home_team,
        "away_team": m.away_team,
        "match_date": m.match_date.isoformat() if m.match_date else None,
        "league": m.league,
        "status": m.status,
        "home_score": m.home_score,
        "away_score": m.away_score,
        "best_bet": best_bet,
    }


def _prediction_to_dict(p: Prediction) -> dict:
    return {
        "id": p.id,
        "type": p.prediction_type,
        "value": p.prediction_value,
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
        "avg_possession": s.avg_possession,
        "avg_shots": s.avg_shots,
        "avg_shots_on_target": s.avg_shots_on_target,
        "avg_corners": s.avg_corners,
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
