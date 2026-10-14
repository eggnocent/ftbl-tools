import os
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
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
    MatchStatistics, Standing, AccuracyLog, MatchOdds, MatchLineup, PlayerStats,
    FotMobMatchLineup,
    FotMobMatchLineupPlayer,
    FotMobMatchPlayerStats,
    TeamCanonical,
    TeamProviderId,
    WhoScoredTeamStatsCanonical,
    SessionLocal,
)
from backend.core.timeframes import availability_cutoff_utc, event_cutoff_wib
from backend.services.odds_service import (
    build_1xbet_odds_summary,
    fetch_and_save_odds,
    save_odds_from_markets,
    get_raw_odds,
    get_odds_summary,
    detect_value_bets,
    matches_final_best_bet,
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
from backend.scraper.sofascore_http import SofascoreChallengeError, make_session
from backend.scraper.sofascore import (
    LEAGUES as SOFASCORE_LEAGUES,
    scrape_league_fixtures as sofascore_scrape_fixtures,
)
from backend.scraper.espn import (
    scrape_fixtures as espn_scrape_fixtures,
    scrape_past_results as espn_scrape_past,
    scrape_standings as espn_scrape_standings,
    scrape_nt_team_stats as espn_scrape_nt_stats,
    canonical_season,
    LEAGUES as ESPN_LEAGUES,
    REFRESH_LEAGUES as ESPN_REFRESH_LEAGUES,
    CUP_LEAGUES as ESPN_CUP_LEAGUES,
    NT_COMPETITIONS as ESPN_NT_COMPETITIONS,
    TIER_A_LEAGUES,
    TIER_B_LEAGUES,
    TIER_C_LEAGUES,
    LEAGUES_BY_COUNTRY,
)
from backend.scraper.sofascore_fixtures import (
    scrape_standings as sofascore_scrape_standings,
)
from backend.services.llm_service import check_ollama_connection
from backend.services.prediction_service import PredictionService
from backend.services.team_identity_service import (
    TeamIdentityService,
    VERIFIED_STATUSES,
    identity_team_names,
    resolve_team_stats_row,
)
from backend.services.team_name_registry import build_team_name_anchors, stable_team_name
from backend.core.prediction.prior_xg_resolver import native_xg_rates, resolve_prior_xg
from backend.services.scrape_job_service import ScrapeJobService, scrape_job_to_dict
from backend.services.scrape_executor_service import enqueue_tier_a_team_stats_job
from backend.services.scrape_planner_service import ScrapePlannerService
from backend.services.fifa_ranking_service import (
    audit_fifa_ranking_mapping,
    build_match_fifa_ranking_summary,
    get_fifa_ranking_for_team,
    get_latest_fifa_ranking_men,
    scrape_fifa_ranking_men,
)
from backend.services.whoscored_match_context_service import (
    build_history_context_summary,
    get_match_history_context,
    scrape_and_store_whoscored_match_context,
    validate_and_persist_whoscored_url,
)
from backend.services.fotmob_manager_profile_service import (
    build_manager_context_summary,
    get_match_manager_context,
)
from backend.tools.audit_match_scrape_dependencies import build_audit as build_dependency_audit
from backend.tools.audit_match_scrape_dependencies import build_missing_impact_report
from backend.services.nt_service import recompute_nt_stats

import re as _re

router = APIRouter()

logger = logging.getLogger(__name__)

from backend.core.config import DEFAULT_MODEL as _DEFAULT_MODEL

# Regex untuk deteksi nama tim placeholder di WC/cup fixtures
_PLACEHOLDER_RE = _re.compile(
    r"(winner|place|playoff|round of|group [a-z] |third place|intercontinental|path [a-z]|finalist)",
    _re.IGNORECASE,
)


# ─── Async predict task store ─────────────────────────────────────────────────

_predict_tasks: dict[str, dict] = {}
_predict_tasks_lock = threading.Lock()
# Audit #3: worker env-configurable (default 4 — 8 terlalu agresif utk SQLite +
# amplifikasi biaya OpenAI); antrian di-cap + dedup di endpoint predict.
_predict_executor = ThreadPoolExecutor(max_workers=int(os.getenv("PREDICT_MAX_WORKERS", "4")))
_PREDICT_QUEUE_MAX = int(os.getenv("PREDICT_QUEUE_MAX", "25"))
_TASK_TTL = 30 * 60  # 30 menit

# Sampel minimum sebelum agregat xG venue boleh diterbitkan sebagai rate musim.
#
# `_compute_venue_xg_from_stats` dulu merata-ratakan berapa pun jumlah laga yang
# kebetulan punya xG, sehingga SATU pertandingan bisa jadi `xg_home_pm` — dan
# kolom itu adalah input PERTAMA rantai λ. Terukur 2026-08-15: 12 dari 14 tim
# Eliteserien ber-`xg_home_pm` dari n=1 (Rosenborg 2.98 padahal xG musimnya
# 1.16); lintas liga ada 229 sisi-tim di n=1 dan 262 di n=2.
#
# Asimetri yang jadi petunjuk: `_var()` di fungsi yang sama SUDAH mensyaratkan
# ≥2 sampel, dan `_MIN_CURRENT_XG_MATCHES_FOR_L5 = 3` menjaga kunci L5 — jadi
# sinyal SEKUNDER dijaga sementara input λ PRIMER tidak.
#
# Nilai 3 mengikuti konstanta L5 yang sudah disepakati, bukan angka baru.
# Diukur di jendela 6 hari: 20 sisi-tim ber-venue tipis, median |Δλ| 0.30,
# 25% di antaranya ≥0.50 (maks 1.58); fallback-nya `xg_per_match` musim penuh
# dan terbukti RIIL di 69/69 kasus — nol yang jatuh ke placeholder 1.3.
#
# `VENUE_XG_MIN_MATCHES=1` memulihkan perilaku lama persis (killswitch), dan
# knob-nya sengaja berupa angka, bukan boolean arm: ambangnya memang layak
# di-tune dari data, bukan cuma dinyalakan/dimatikan.
_MIN_VENUE_XG_MATCHES = max(1, int(os.getenv("VENUE_XG_MIN_MATCHES", "3")))

# ─── Player stats task store ───────────────────────────────────────────────────

_player_tasks: dict[str, dict] = {}

# ─── WhoScored match context task store ────────────────────────────────────────

_ws_ctx_tasks: dict[str, dict] = {}

# ─── WhoScored per-league scrape task store ────────────────────────────────────

_ws_league_tasks: dict[str, dict] = {}
_sofascore_tier_job_lock = threading.Lock()
_sofascore_provider_bulk_lock = threading.Lock()


def _queue_sofascore_provider_task(
    background_tasks: BackgroundTasks,
    task,
    *args,
    **kwargs,
) -> None:
    if not _sofascore_provider_bulk_lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail="Sofascore stats batch lain masih berjalan",
        )

    def _guarded_task():
        try:
            return task(*args, **kwargs)
        finally:
            _sofascore_provider_bulk_lock.release()

    try:
        background_tasks.add_task(_guarded_task)
    except Exception:
        _sofascore_provider_bulk_lock.release()
        raise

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
            if t["status"] in ("done", "error", "expired") and (now - t["started_at"]) > _TASK_TTL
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
                # Queue admission can mark a job stale, but the service remains
                # the authority: a job can cross the prematch boundary while it
                # waits behind another match. Finished jobs use the same
                # analysis-only contract rather than publishing a retrospective
                # betting recommendation.
                analysis_only = bool((item or {}).get("analysis_only")) or is_backtest
                svc = PredictionService(db=db, model=_DEFAULT_MODEL)
                queued_at = item.get("queued_at") if item else None
                try:
                    prediction_requested_at = datetime.fromisoformat(queued_at) if queued_at else None
                except (TypeError, ValueError):
                    prediction_requested_at = None
                result = svc.predict_by_match_id(
                    match_id, backtest=is_backtest,
                    persist=True if analysis_only else None,
                    analysis_only=analysis_only,
                    prediction_requested_at=prediction_requested_at,
                )
                with _seq_lock:
                    item = _seq_get_item(match_id)
                    if item:
                        item["status"] = "error" if "error" in result else "done"
                        item["done_at"] = datetime.utcnow().isoformat()
                        item["analysis_only"] = bool(result.get("analysis_only", analysis_only))
                        item["temporal_status"] = (
                            (result.get("temporal") or {}).get("temporal_status")
                            or item.get("temporal_status")
                        )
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


def _run_predict_task(task_id: str, match_id: int, model: str, backtest: bool = False,
                      use_llm_turn1: bool = False, season: str | None = None,
                      persist: bool | None = None, dc_w: float | None = None,
                      deferred_attempt: int = 0):
    """Runs in background thread. Creates own DB session."""
    from backend.models.database import SessionLocal
    from concurrent.futures import ThreadPoolExecutor as _Inner, TimeoutError as _Timeout

    db = SessionLocal()

    with _predict_tasks_lock:
        log_queue = _predict_tasks.get(task_id, {}).get("log_queue")

    def _do():
        svc = PredictionService(db=db, model=model, log_queue=log_queue, read_season=season)
        return svc.predict_by_match_id(
            match_id, backtest=backtest, use_llm_turn1=use_llm_turn1,
            persist=persist, dc_w=dc_w, llm_budget_id=task_id,
        )

    inner = _Inner(max_workers=1)
    try:
        future = inner.submit(_do)
        try:
            result = future.result(timeout=_PREDICT_TIMEOUT)
        except _Timeout:
            result = {"error": f"Ollama timeout setelah {_PREDICT_TIMEOUT // 60} menit. Coba restart Ollama lalu generate ulang."}

        with _predict_tasks_lock:
            if result.get("deferred_provider"):
                _retry_delay = int(os.getenv("PREDICT_DEFERRED_RETRY_S", "30"))
                _max_deferred = int(os.getenv("PREDICT_DEFERRED_MAX_RETRIES", "3"))
                _match = db.get(Match, match_id)
                _kickoff_expired = bool(_match and _match.match_date and _match.match_date <= _now_wib())
                if _kickoff_expired:
                    # Prevent a queued/deferred retry from admitting any more
                    # DeepSeek calls once this prediction is no longer usable.
                    from backend.core.prediction_llm_budget import cancel_prediction_budget
                    cancel_prediction_budget(task_id, status="LLM_REQUEST_CANCELLED")
                _budget = result.get("llm_budget") or {}
                _deadline = _budget.get("absolute_deadline")
                try:
                    _deadline_ok = bool(_deadline and datetime.fromisoformat(_deadline) > datetime.now().astimezone())
                except (TypeError, ValueError):
                    _deadline_ok = not bool(_deadline)
                _budget_ok = _budget.get("status", "ACTIVE") == "ACTIVE" and int(_budget.get("remaining_calls", 1)) > 0
                _will_retry = deferred_attempt < _max_deferred and not _kickoff_expired and _deadline_ok and _budget_ok
                _predict_tasks[task_id].update({
                    "status": "expired" if _kickoff_expired else "deferred",
                    "result": result,
                    "deferred_attempt": deferred_attempt + 1,
                    "retry_at": (datetime.utcnow() + timedelta(seconds=_retry_delay)).isoformat() if _will_retry else None,
                    "error": "DeepSeek unavailable until kickoff" if _kickoff_expired else None,
                })
                if _will_retry:
                    threading.Timer(
                        _retry_delay,
                        _run_predict_task,
                        kwargs={
                            "task_id": task_id, "match_id": match_id, "model": model,
                            "backtest": backtest, "use_llm_turn1": use_llm_turn1,
                            "season": season, "persist": persist, "dc_w": dc_w,
                            "deferred_attempt": deferred_attempt + 1,
                        },
                    ).start()
            elif "error" in result:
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

def _evaluate_finished_matches(db) -> dict:
    """Skor final sudah masuk: nilai prediksi DAN selesaikan ledger best-bet.

    Dua ledger, satu pemicu. `settle_finished_best_bet_snapshots` sebelumnya
    HANYA punya pemanggil CLI manual (`backend.tools.settle_best_bet_economic_shadow`),
    sehingga seluruh 716 baris ledger tetap PENDING walau skornya sudah lengkap —
    dan `/best-bet/coverage` melaporkan `settled_picks=0`, `roi=null` selamanya.
    Kebijakan best-bet yang agresif tanpa jalur hasil = menambah volume taruhan
    tanpa satu pun cara mengetahui apakah ia rugi.

    Settlement-nya idempoten (hanya menyentuh baris `PENDING` di laga finished
    ber-skor) dan TIDAK menulis odds atau memilih ulang kandidat; kegagalannya
    tak boleh membatalkan penilaian akurasi, jadi ia dibungkus terpisah.
    """
    accuracy = PredictionService(db=db).check_accuracy()
    try:
        from backend.services.best_bet_forward_evaluation_service import (
            settle_finished_best_bet_snapshots,
        )
        accuracy = {**accuracy, "best_bet_settlement": settle_finished_best_bet_snapshots(db)}
    except Exception as exc:  # noqa: BLE001 - ledger tak boleh menjatuhkan akurasi
        logger.error(f"[Settlement] best-bet ledger gagal: {exc}")
        accuracy = {**accuracy, "best_bet_settlement": {"error": str(exc)[:200]}}
    return accuracy


@router.get('/best-bet/coverage')
def get_best_bet_coverage(days: int = Query(21, ge=1, le=365), db: Session = Depends(get_db)):
    from backend.services.best_bet_coverage_service import coverage_report
    return coverage_report(db, days=days)


@router.get("/health/llm")
def health_llm():
    """Provider-neutral public health projection; diagnostics stay internal."""
    import os as _os
    from backend.core.config import DEFAULT_MODEL as _DM
    provider = _os.getenv("LLM_PROVIDER", "openai").lower()
    from backend.core.llm_runtime_policy import runtime_health
    out = {"provider": provider, "model": _DM, "runtime": runtime_health()}
    if provider == "openai":
        _base = (_os.getenv("OPENAI_BASE_URL") or "").strip()
        out["vendor"] = "deepseek" if "deepseek.com" in _base else ("openai" if not _base else "custom")
        out["base_url"] = _base or "https://api.openai.com/v1 (default)"
        out["api_key_present"] = bool((_os.getenv("OPENAI_API_KEY") or "").strip())
        out["ready"] = out["api_key_present"]
        return {"ready": out["ready"], "llm_status": "available" if out["ready"] else "unavailable"}
    # legacy: Ollama lokal — sudah tidak dipakai produksi sejak 2026-07-20
    import requests as _req
    host = _os.getenv("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
    out["host"] = host
    try:
        r = _req.get(f"{host}/api/tags", timeout=3)
        models = [m["name"] for m in r.json().get("models", [])]
        out.update(connected=True, models=models, ready=any(_DM in m for m in models))
    except Exception:
        out.update(connected=False, models=[], ready=False)
    return {"ready": out["ready"], "llm_status": "available" if out["ready"] else "unavailable"}


@router.get("/team-identity/match-dependencies/{match_id}")
def get_team_identity_match_dependencies(match_id: int, db: Session = Depends(get_db)):
    svc = TeamIdentityService(db)
    result = svc.prepare_match_scrape_dependencies(match_id)
    if result.get("status") == "MATCH_NOT_FOUND":
        raise HTTPException(status_code=404, detail="Match not found")
    return result


@router.get("/team-identity/audit/international")
def get_team_identity_international_audit(sample_limit: int = 50):
    return {"report": build_dependency_audit(international_only=True, sample_limit=sample_limit)}


@router.get("/team-identity/missing")
def get_team_identity_missing(international_only: bool = True, top: int = 30):
    return {"report": build_missing_impact_report(international_only=international_only, top=top)}


# ─── Matches ──────────────────────────────────────────────────────────────────

def _hour_window_criteria(hour_from: int | None, hour_to: int | None) -> list:
    """Filter jam-tayang WIB, half-open `[hour_from, hour_to)`.

    SATU sumber kebenaran untuk daftar match (`GET /matches`) DAN batch scrape
    per-window — kalau keduanya punya salinan sendiri, tombol scrape bisa
    mengerjakan himpunan yang berbeda dari yang dilihat user di layar.

    `match_date` disimpan WIB-naive, jadi `extract("hour", …)` = jam WIB.

    Fix 2026-08-14: dulu `end_hour = 23 if hour_to >= 24` lalu `< end_hour`,
    sehingga pilihan "21 – 24" DIAM-DIAM membuang seluruh match jam 23 (146
    baris scheduled saat ditemukan).  24 = akhir hari, jadi batas atasnya 24.
    """
    from sqlalchemy import extract

    criteria = []
    if hour_from is not None:
        criteria.append(extract("hour", Match.match_date) >= hour_from)
    if hour_to is not None and hour_to < 24:
        criteria.append(extract("hour", Match.match_date) < hour_to)
    return criteria


@router.get("/matches")
def get_matches(
    league: str | None = None,
    status: str = "scheduled",
    days_ahead: int = 7,
    days_from: int = 0,
    hour_from: int | None = None,
    hour_to: int | None = None,
    limit: int | None = None,
    db: Session = Depends(get_db),
):
    """Ambil daftar pertandingan upcoming atau finished.

    Window tanggal ARAHNYA mengikuti status — dulu filter tanggal hanya dipasang
    untuk `status == "scheduled"`, sehingga "Selesai" dan "Semua" mengabaikan
    `days_ahead`/`days_from` sepenuhnya dan mengembalikan SELURUH isi tabel
    (puluhan ribu baris) apa pun pilihan filter hari di UI.

    Semantik `days_ahead` = "jendela N hari", arahnya:
      - scheduled : N hari KE DEPAN dari `days_from`      → [start, start+N]
      - finished  : N hari KE BELAKANG berakhir di hari itu → [start+1−N, start+1]
      - semua     : gabungan keduanya                      → [start+1−N, start+N]

    Dengan begitu "3 Hari"+Akan Datang = hari ini s/d 2 hari lagi, sedangkan
    "3 Hari"+Selesai = 2 hari lalu s/d hari ini — simetris dan tidak mengejutkan.
    "Besok"+Selesai (days_from=1) menghasilkan window di masa depan → kosong, dan
    itu memang jawaban yang benar, bukan bug.
    """
    query = db.query(Match)

    if league:
        query = query.filter(Match.league == league)
    if status:
        query = query.filter(Match.status == status)

    today = _now_wib().replace(hour=0, minute=0, second=0, microsecond=0)
    start = today + timedelta(days=days_from)
    day_end = start + timedelta(days=1)          # akhir hari `start`
    if status == "scheduled":
        win_from, win_to = start, start + timedelta(days=days_ahead)
        # A provider can leave a row marked scheduled until its next refresh.
        # Upcoming must be time-safe even during that synchronization lag.
        if days_from == 0:
            win_from = max(win_from, _now_wib())
    elif status == "finished":
        win_from, win_to = day_end - timedelta(days=days_ahead), day_end
    else:
        win_from = day_end - timedelta(days=days_ahead)
        win_to = start + timedelta(days=days_ahead)
    # Half-open [win_from, win_to): batas atas EKSKLUSIF supaya laga tepat pukul
    # 00:00 tidak muncul di dua filter sekaligus ("Hari ini" DAN "Besok"). Versi
    # lama memakai `<=` sehingga tanggal batas ter-hitung dua kali.
    query = query.filter(Match.match_date >= win_from, Match.match_date < win_to)

    for criterion in _hour_window_criteria(hour_from, hour_to):
        query = query.filter(criterion)

    # Hasil selesai dibaca terbaru-dulu; upcoming tetap terdekat-dulu.
    query = query.order_by(
        Match.match_date.desc() if status == "finished" else Match.match_date.asc()
    )
    # `limit` sebelumnya TIDAK ada padahal beberapa pemanggil (manual.vue,
    # TourOverlay.vue) mengirimnya — diam-diam diabaikan, jadi mereka menarik
    # seluruh hasil hanya untuk mengambil baris pertama.
    if limit is not None and limit > 0:
        query = query.limit(limit)

    matches = query.all()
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

    match_payload = _match_to_dict(match)
    detail = {
        **match_payload,
        "predictions": [_prediction_to_dict(p, match_payload["best_bet"]) for p in predictions],
        "backtest": backtest,
    }
    detail["competition_context"] = _match_competition_context_payload(db, match)
    detail["competition_match_state"] = _competition_match_state_payload(db, match)
    detail["domestic_cup_match_state"] = _domestic_cup_match_state_payload(
        db, match, detail["competition_context"],
    )
    detail["domestic_cup_state"] = _domestic_cup_state_payload(db, match)
    detail["domestic_cup_match_state_shadow"] = (
        _latest_domestic_cup_match_state_shadow_payload(db, match.id)
    )
    detail["domestic_cup_policy"] = _domestic_cup_policy_payload(db, match)
    detail["uefa_phase_policy"] = _uefa_phase_policy_payload(db, match)
    return detail


def _league_name_for_id(league_id: str) -> str | None:
    """Resolve the stable public league ID without trusting a display name."""
    for name, candidate_id in {**ESPN_LEAGUES, **ESPN_NT_COMPETITIONS}.items():
        if candidate_id == league_id:
            return name
    return None


@router.get("/leagues/{league_id}/matches")
def get_league_matches(
    league_id: str,
    season: str | None = None,
    status: str = "finished",
    page: int = 1,
    page_size: int = 30,
    db: Session = Depends(get_db),
):
    """Return a season-scoped, paginated fixture history for one league.

    This deliberately does not reuse ``GET /matches``: that endpoint models a
    short operational date window, whereas this endpoint is an archive.  The
    public ID is stable (for example ``eng.1``); the display name is retained
    only for legacy rows written before ``league_id`` was populated.
    """
    league_name = _league_name_for_id(league_id)
    if league_name is None:
        raise HTTPException(status_code=404, detail=f"Liga '{league_id}' tidak ditemukan")
    if status not in {"all", "finished", "scheduled", "in_progress", "postponed", "cancelled"}:
        raise HTTPException(status_code=400, detail="status tidak valid")
    page = max(page, 1)
    page_size = min(max(page_size, 1), 100)

    base_query = db.query(Match).filter(
        or_(Match.league_id == league_id, Match.league == league_name),
    )
    available_seasons = sorted(
        {value for (value,) in base_query.with_entities(Match.season).distinct() if value},
        reverse=True,
    )
    if not available_seasons:
        return {
            "league": {"id": league_id, "name": league_name},
            "season": season,
            "available_seasons": [],
            "status": status,
            "page": page,
            "page_size": page_size,
            "total": 0,
            "matches": [],
        }

    selected_season = season or (
        canonical_season(league_name)
        if canonical_season(league_name) in available_seasons
        else available_seasons[0]
    )
    if selected_season not in available_seasons:
        raise HTTPException(status_code=404, detail=f"Musim '{selected_season}' tidak tersedia untuk {league_name}")

    query = base_query.filter(Match.season == selected_season)
    if status != "all":
        query = query.filter(Match.status == status)
    total = query.count()
    matches = (
        query.order_by(Match.match_date.desc(), Match.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {
        "league": {"id": league_id, "name": league_name},
        "season": selected_season,
        "available_seasons": available_seasons,
        "status": status,
        "page": page,
        "page_size": page_size,
        "total": total,
        "matches": [_match_to_dict(match) for match in matches],
    }


@router.get("/matches/{match_id}/data-summary")
def get_match_data_summary(match_id: int, db: Session = Depends(get_db)):
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    payload = {
        "match_id": str(match_id),
        "home_team": match.home_team,
        "away_team": match.away_team,
    }
    fifa_ranking = build_match_fifa_ranking_summary(db, match_id)
    if fifa_ranking:
        payload["fifa_ranking"] = fifa_ranking
    history_context = build_history_context_summary(db, match_id)
    if history_context.get("status") == "AVAILABLE":
        payload["history_context"] = history_context
    manager_context = build_manager_context_summary(db, match_id)
    if manager_context.get("status") in {"AVAILABLE", "PARTIAL"}:
        payload["manager_context"] = manager_context
    payload["odds"] = build_1xbet_odds_summary(db, match_id)
    return payload


@router.get("/matches/{match_id}/prediction-readiness")
def get_match_prediction_readiness(match_id: int, db: Session = Depends(get_db)):
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    competition_context = _match_competition_context_payload(db, match)
    return {
        "match_id": match_id,
        "prediction_readiness": _build_match_prediction_readiness(db, match_id),
        "competition_context": competition_context,
        "domestic_cup_match_state": _domestic_cup_match_state_payload(
            db, match, competition_context,
        ),
        "domestic_cup_match_state_shadow": (
            _latest_domestic_cup_match_state_shadow_payload(db, match.id)
        ),
        "domestic_cup_policy": _domestic_cup_policy_payload(db, match),
    }


@router.get("/matches/{match_id}/domestic-cup-state")
def get_domestic_cup_match_state(match_id: int, db: Session = Depends(get_db)):
    """Expose canonical cup state and the latest research-only observation."""
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    competition_context = _match_competition_context_payload(db, match)
    return {
        "match_id": match_id,
        "competition_context": competition_context,
        "domestic_cup_state": _domestic_cup_state_payload(db, match),
        "domestic_cup_match_state": _domestic_cup_match_state_payload(
            db, match, competition_context,
        ),
        "domestic_cup_match_state_shadow": (
            _latest_domestic_cup_match_state_shadow_payload(db, match.id)
        ),
        "production_effect": "NONE",
    }


@router.get("/matches/{match_id}/domestic-cup-policy")
def get_domestic_cup_policy(match_id: int, db: Session = Depends(get_db)):
    """Expose the frozen decision and current read-only rollout evidence."""
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    return _domestic_cup_policy_payload(db, match)


@router.get("/domestic-cup/health")
def get_domestic_cup_policy_health(db: Session = Depends(get_db)):
    """Read-only operator health for policy, evidence, and rollout ledger."""
    try:
        from backend.services.domestic_cup_policy_service import (
            build_domestic_cup_policy_health,
        )
        return build_domestic_cup_policy_health(db)
    except Exception as exc:
        db.rollback()
        logger.warning("Domestic cup policy health unavailable: %s", exc)
        return {
            "status": "SHADOW_BLOCKED",
            "kill_switch_active": True,
            "rollout_authority": {},
            "latest_evidence": None,
            "ledger": None,
            "reason_codes": ["DOMESTIC_CUP_POLICY_HEALTH_UNAVAILABLE"],
        }


@router.get("/matches/{match_id}/uefa-phase-policy")
def get_uefa_phase_policy(match_id: int, db: Session = Depends(get_db)):
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    return _uefa_phase_policy_payload(db, match)


@router.get("/uefa/phase-policy/health")
def get_uefa_phase_policy_health(db: Session = Depends(get_db)):
    """Read-only artifact and append-only decision-ledger health."""
    try:
        from backend.services.uefa_phase_policy_service import (
            build_uefa_phase_policy_health,
        )
        return build_uefa_phase_policy_health(db)
    except Exception as exc:
        db.rollback()
        logger.warning("UEFA phase policy health unavailable: %s", exc)
        return {
            "status": "UNAVAILABLE",
            "production_allowed": False,
            "reason_codes": ["UEFA_PHASE_POLICY_HEALTH_UNAVAILABLE"],
        }


def _build_match_prediction_readiness(db: Session, match_id: int) -> dict:
    from backend.services.prediction_readiness_service import build_current_prediction_readiness

    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        return {"ready_for_market_selection": False, "blocking_reason_codes": ["MATCH_NOT_FOUND"]}
    return build_current_prediction_readiness(db, match)


def _domestic_cup_policy_payload(db: Session, match: Match) -> dict:
    try:
        from backend.services.domestic_cup_policy_service import (
            build_domestic_cup_policy_status,
        )
        return build_domestic_cup_policy_status(db, match)
    except Exception as exc:
        db.rollback()
        logger.warning(
            "Domestic cup policy unavailable for match_id=%s: %s",
            getattr(match, "id", None),
            exc,
        )
        return {
            "applicable": match.league in ESPN_CUP_LEAGUES,
            "match_id": match.id,
            "status": "SHADOW_BLOCKED",
            "effective_arm": "CONTROL",
            "production_effect": "NONE",
            "used_for_final_prediction": False,
            "reason_codes": ["DOMESTIC_CUP_POLICY_STATUS_UNAVAILABLE"],
            "components": {},
        }


def _uefa_phase_policy_payload(db: Session, match: Match) -> dict | None:
    try:
        from backend.services.uefa_phase_policy_service import (
            build_uefa_phase_policy_status,
        )
        return build_uefa_phase_policy_status(db, match)
    except Exception as exc:
        db.rollback()
        logger.warning(
            "UEFA phase policy unavailable for match_id=%s: %s",
            getattr(match, "id", None), exc,
        )
        return {
            "applicable": match.league in {
                "Champions League", "Europa League", "Conference League",
            },
            "match_id": match.id,
            "status": "UNAVAILABLE",
            "rollout_status": "CONTROL_FALLBACK",
            "effective_arm": "CONTROL",
            "production_effect": "GENERIC_UEFA_ONLY",
            "used_for_final_prediction": False,
            "evidence_eligible": False,
            "reason_codes": ["UEFA_PHASE_POLICY_STATUS_UNAVAILABLE"],
        }


def _match_competition_context_payload(db: Session, match: Match) -> dict | None:
    try:
        from backend.services.match_competition_context import (
            resolve_match_competition_context,
        )
        context = resolve_match_competition_context(
            db,
            match,
            as_of=availability_cutoff_utc(match.match_date),
        )
        return context.to_dict() if context else None
    except Exception as exc:
        logger.warning(
            "Competition context unavailable for match_id=%s: %s",
            getattr(match, "id", None),
            exc,
        )
        return None


def _competition_match_state_payload(db: Session, match: Match) -> dict | None:
    """Expose additive UEFA state without feeding it into prediction yet."""
    try:
        from backend.services.competition_state import (
            resolve_competition_match_state,
        )
        state = resolve_competition_match_state(
            db,
            match,
            as_of_utc=availability_cutoff_utc(match.match_date),
        )
        return state.to_dict() if state else None
    except Exception as exc:
        logger.warning(
            "Competition match state unavailable for match_id=%s: %s",
            getattr(match, "id", None),
            exc,
        )
        return None


def _domestic_cup_match_state_payload(
    db: Session,
    match: Match,
    competition_context: dict | None = None,
) -> dict | None:
    try:
        from backend.services.domestic_cup_match_state import (
            resolve_domestic_cup_match_state,
        )
        availability_at = availability_cutoff_utc(match.match_date)
        state = resolve_domestic_cup_match_state(
            db,
            match,
            competition_context,
            as_of=availability_at,
            event_as_of=event_cutoff_wib(match.match_date),
        )
        return state.to_dict() if state else None
    except Exception as exc:
        logger.warning(
            "Domestic cup match state unavailable for match_id=%s: %s",
            getattr(match, "id", None),
            exc,
        )
        return None


def _domestic_cup_state_payload(db: Session, match: Match) -> dict | None:
    try:
        from backend.services.domestic_cup_state import resolve_domestic_cup_state

        state = resolve_domestic_cup_state(
            db,
            match,
            as_of=availability_cutoff_utc(match.match_date),
            event_as_of=event_cutoff_wib(match.match_date),
        )
        return state.to_dict() if state else None
    except Exception as exc:
        logger.warning(
            "Domestic cup state unavailable for match_id=%s: %s",
            getattr(match, "id", None),
            exc,
        )
        return None


def _latest_domestic_cup_match_state_shadow_payload(
    db: Session,
    match_id: int,
) -> dict | None:
    try:
        from backend.models.database import DomesticCupMatchStateShadowSnapshot
        row = db.query(DomesticCupMatchStateShadowSnapshot).filter(
            DomesticCupMatchStateShadowSnapshot.match_id == match_id,
        ).order_by(
            DomesticCupMatchStateShadowSnapshot.captured_at.desc(),
            DomesticCupMatchStateShadowSnapshot.id.desc(),
        ).first()
        if row is None:
            return None
        return {
            "observation_id": row.observation_id,
            "prediction_id": row.prediction_id,
            "captured_at": row.captured_at.isoformat(),
            "is_pre_kickoff": row.is_pre_kickoff,
            "policy_version": row.policy_version,
            "coefficient_version": row.coefficient_version,
            "eligible": row.eligible,
            "status": row.status,
            "reason_codes": list(row.reason_codes_json or []),
            "state": dict(row.state_snapshot_json or {}),
            "applied_components": list(row.applied_components_json or []),
            "published_production_lambda": row.published_production_lambda_json,
            "control_lambda": row.control_lambda_json,
            "candidate_lambda": row.candidate_lambda_json,
            "used_for_final_prediction": False,
            "production_allowed": False,
            "production_effect": "NONE",
        }
    except Exception as exc:
        logger.warning(
            "Domestic cup match-state shadow unavailable for match_id=%s: %s",
            match_id,
            exc,
        )
        return None


def _approved_whoscored_team_id(db: Session, canonical_team_id: int | None) -> str | None:
    if canonical_team_id is None:
        return None
    row = db.query(TeamProviderId).filter(
        TeamProviderId.canonical_team_id == canonical_team_id,
        TeamProviderId.provider == "whoscored",
        TeamProviderId.status.in_(["AUTO_VERIFIED", "MANUAL_APPROVED"]),
    ).order_by(TeamProviderId.updated_at.desc()).first()
    return str(row.provider_team_id) if row else None


def _json_dict(value):
    if not value:
        return {}
    if isinstance(value, dict):
        return value
    try:
        import json as _json
        parsed = _json.loads(value)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _first_metric(raw: dict, *keys: str):
    for key in keys:
        if key in raw and raw[key] is not None:
            value = raw[key]
            if isinstance(value, dict):
                for nested_key in ("value", "raw_value", "per_game", "per90", "total"):
                    if value.get(nested_key) is not None:
                        return value[nested_key]
            return value
    return None


def _per_match(total, apps):
    if total is None or not apps:
        return None
    try:
        return float(total) / float(apps)
    except Exception:
        return None


def _ws_stats_payload(
    row: WhoScoredTeamStatsCanonical | None,
    row_home: WhoScoredTeamStatsCanonical | None = None,
    row_away: WhoScoredTeamStatsCanonical | None = None,
) -> dict:
    if row is None:
        return {}
    raw = _json_dict(row.stats_json)
    goals_for = _first_metric(raw, "goals_for", "goals", "goals_pm", "goals_per_match")
    goals_against = _first_metric(raw, "goals_against", "goals_conceded", "goals_against_pm", "goals_conceded_pm")
    if goals_for is None:
        goals_for = _per_match(row.goals_total, row.apps)
    if goals_against is None:
        goals_against = _per_match(
            _first_metric(raw, "goals_conceded_total", "goals_against_total"),
            row.apps,
        )
    return {
        "xg_for": row.xg_for_pm,
        "xg_against": row.xga_pm,
        "goals_for": goals_for,
        "goals_against": goals_against,
        "shots": row.shots_for_pm,
        "shots_on_target": row.shots_on_target_for_pm,
        "shots_against": row.shots_against_pm,
        "possession": _first_metric(raw, "possession", "possession_pct"),
        "passes": _first_metric(raw, "passes", "passes_pm", "accurate_passes", "pass_total_pm"),
        "pass_success": _first_metric(raw, "pass_success", "pass_accuracy", "pass_success_pct", "pass_pct"),
        "key_passes": row.key_passes_pm or _first_metric(raw, "key_passes_pm"),
        "chances_created": _first_metric(raw, "chances_created", "big_chances_created", "key_passes"),
        "dribbles": _first_metric(raw, "dribbles", "successful_dribbles", "dribble_won_pm"),
        "dribble_success": row.dribble_success_rate,
        "long_balls": _first_metric(raw, "long_balls", "accurate_long_balls"),
        "long_ball_share": row.long_ball_share,
        "crosses": _first_metric(raw, "crosses", "accurate_crosses", "crosses_pm"),
        "aerial_won": row.aerial_win_rate or _first_metric(raw, "aerial_won_pm", "aerial_won"),
        "tackles": _first_metric(raw, "tackles", "tackles_pm", "tackle_pm"),
        "interceptions": _first_metric(raw, "interceptions", "interceptions_pm", "interception_pm"),
        "clearances": _first_metric(raw, "clearances", "clearances_pm", "clearance_pm"),
        "blocks": _first_metric(raw, "blocks", "blocked_scoring_attempts", "blocked_shots", "blocks_pm"),
        "saves": _first_metric(raw, "saves", "saves_pm"),
        "fouls": _first_metric(raw, "fouls", "fouls_pm", "fouls_committed"),
        "yellow_cards": _first_metric(raw, "yellow_cards", "yellow_cards_pm", "yellow_pm"),
        "red_cards": _first_metric(raw, "red_cards", "red_cards_pm", "red_pm"),
        "xg_home": _first_metric(raw, "xg_home", "home_xg", "xg_home_pm")
            or (row_home.xg_for_pm if row_home else None),
        "xga_home": _first_metric(raw, "xga_home", "home_xga", "xga_home_pm")
            or (row_home.xga_pm if row_home else None),
        "xg_away": _first_metric(raw, "xg_away", "away_xg", "xg_away_pm")
            or (row_away.xg_for_pm if row_away else None),
        "xga_away": _first_metric(raw, "xga_away", "away_xga", "xga_away_pm")
            or (row_away.xga_pm if row_away else None),
    }


def _best_ws_team_stats_pair(db: Session, home_ws_id: str | None, away_ws_id: str | None):
    def _rows(team_id: str | None):
        if not team_id:
            return []
        try:
            numeric_team_id = int(team_id)
        except ValueError:
            return []
        return db.query(WhoScoredTeamStatsCanonical).filter(
            WhoScoredTeamStatsCanonical.team_id == numeric_team_id,
        ).order_by(
            WhoScoredTeamStatsCanonical.updated_at.desc(),
            WhoScoredTeamStatsCanonical.field_completeness.desc(),
        ).all()

    home_rows = _rows(home_ws_id)
    away_rows = _rows(away_ws_id)
    if home_rows and away_rows:
        away_by_key = {
            (row.season_id, row.stage_id, row.scope): row
            for row in away_rows
        }
        best_pair = None
        best_score = -1.0
        for home in home_rows:
            key = (home.season_id, home.stage_id, home.scope)
            away = away_by_key.get(key)
            if not away:
                continue
            score = float(home.field_completeness or 0) + float(away.field_completeness or 0)
            score += 0.01 if (home.scope or "").lower() == "overall" else 0
            if score > best_score:
                best_pair = (home, away)
                best_score = score
        if best_pair:
            return best_pair
    return (home_rows[0] if home_rows else None, away_rows[0] if away_rows else None)


def _build_all_fields_payload(
    db: Session,
    home_ws_id: str | None,
    away_ws_id: str | None,
    home_row: WhoScoredTeamStatsCanonical | None,
    away_row: WhoScoredTeamStatsCanonical | None,
) -> dict:
    """Build the all_fields payload for include_all_fields=True mode.

    Returns grouped fields (registry-mapped), unmapped raw fields, null fields,
    and a coverage summary.

    Key design: some raw_field_names appear in multiple category_keys (e.g. 'xG' in
    both 'xg' and 'xga'). We use (category_key, raw_field_name) as the composite key
    so both occurrences are shown in their respective group with the correct value.
    """
    from collections import defaultdict
    from sqlalchemy import text as _text

    _CURATED_KEYS = frozenset([
        "xg_for", "xg_against", "goals_for", "goals_against",
        "shots", "shots_on_target", "shots_against",
        "possession", "passes", "pass_success", "key_passes", "chances_created",
        "dribbles", "dribble_success", "long_balls", "long_ball_share", "crosses",
        "aerial_won", "tackles", "interceptions", "clearances", "blocks", "saves",
        "fouls", "yellow_cards", "red_cards",
        "xg_home", "xga_home", "xg_away", "xga_away",
    ])

    def _canonical_flat(row: WhoScoredTeamStatsCanonical | None) -> dict:
        if row is None:
            return {}
        result = {}
        for col_name in [
            "xg_for_pm", "xga_pm", "shots_for_pm", "shots_against_pm",
            "shots_on_target_for_pm", "key_passes_pm", "long_ball_share",
            "aerial_win_rate", "dribble_success_rate",
        ]:
            val = getattr(row, col_name, None)
            if val is not None:
                result[col_name] = val
        raw_json = _json_dict(row.stats_json)
        for k, v in raw_json.items():
            if v is not None:
                result[k] = v
        return result

    home_canonical = _canonical_flat(home_row)
    away_canonical = _canonical_flat(away_row)

    stage_id = (home_row or away_row).stage_id if (home_row or away_row) else None

    def _raw_by_cat_field(ws_id: str | None) -> dict[tuple[str, str], float | None]:
        if not ws_id or not stage_id:
            return {}
        try:
            tid = int(ws_id)
        except ValueError:
            return {}
        rows = db.execute(_text(
            "SELECT category_key, raw_field_name, raw_value, scraped_at "
            "FROM whoscored_team_stats_raw "
            "WHERE team_id=:tid AND stage_id=:sid AND rate_mode='per_game' AND scope='overall' "
            "ORDER BY scraped_at DESC"
        ), {"tid": tid, "sid": stage_id}).fetchall()
        seen: dict[tuple[str, str], float | None] = {}
        for r in rows:
            key = (r[0] or "", r[1])
            if key not in seen:
                seen[key] = r[2]
        return seen

    home_raw = _raw_by_cat_field(home_ws_id)
    away_raw = _raw_by_cat_field(away_ws_id)

    reg_rows: list = []
    if stage_id:
        reg_rows = db.execute(_text(
            "SELECT DISTINCT category_key, raw_field_name, normalized_field_name "
            "FROM whoscored_field_registry "
            "WHERE stage_id=:sid AND rate_mode='per_game' "
            "ORDER BY category_key, raw_field_name"
        ), {"sid": stage_id}).fetchall()

    registry_index: dict[tuple[str, str], str] = {
        (r[0] or "", r[1]): r[2] for r in reg_rows
    }

    all_cat_fields: set[tuple[str, str]] = set(home_raw.keys()) | set(away_raw.keys())

    grouped: dict[str, list] = defaultdict(list)
    mapped_cat_fields: set[tuple[str, str]] = set()
    null_fields: list[str] = []

    for (cat, raw_field) in sorted(all_cat_fields):
        h_val = home_raw.get((cat, raw_field))
        a_val = away_raw.get((cat, raw_field))

        if (cat, raw_field) in registry_index:
            normalized = registry_index[(cat, raw_field)]
            mapped_cat_fields.add((cat, raw_field))

            if h_val is None and a_val is None:
                null_fields.append(f"{cat}.{raw_field}")
                continue

            shown_in_curated = normalized in _CURATED_KEYS
            source = "canonical" if (normalized in home_canonical or normalized in away_canonical) else "raw_only"

            grouped[cat].append({
                "raw_field_name": raw_field,
                "canonical_field": normalized,
                "display_name": normalized.replace("_", " ").title(),
                "home_value": h_val,
                "away_value": a_val,
                "source": source,
                "shown_in_curated_ui": shown_in_curated,
            })

    unmapped_raw_fields: list[dict] = []
    for (cat, raw_field) in sorted(all_cat_fields - mapped_cat_fields):
        h_val = home_raw.get((cat, raw_field))
        a_val = away_raw.get((cat, raw_field))
        unmapped_raw_fields.append({
            "raw_field_name": raw_field,
            "category": cat or None,
            "home_value": h_val,
            "away_value": a_val,
        })

    all_canonical_keys = set(home_canonical.keys()) | set(away_canonical.keys())
    registry_normalized_keys = set(registry_index.values())
    canonical_extra_fields: list[dict] = []
    for key in sorted(all_canonical_keys - registry_normalized_keys):
        h_val = home_canonical.get(key)
        a_val = away_canonical.get(key)
        if h_val is None and a_val is None:
            continue
        canonical_extra_fields.append({
            "raw_field_name": key,
            "canonical_field": key,
            "display_name": key.replace("_", " ").title(),
            "home_value": h_val,
            "away_value": a_val,
            "source": "stats_json",
            "shown_in_curated_ui": key in _CURATED_KEYS,
        })

    if canonical_extra_fields:
        grouped["canonical_stats_json"] = canonical_extra_fields

    groups = [
        {"category": cat, "fields": fields}
        for cat, fields in sorted(grouped.items())
    ]
    total_displayed = sum(len(g["fields"]) for g in groups)

    coverage = {
        "field_registry_count": len(registry_index),
        "raw_fields_count": len(all_cat_fields),
        "canonical_fields_count": len(all_canonical_keys),
        "displayed_fields": total_displayed,
        "hidden_fields": len(null_fields),
        "unmapped_raw": len(unmapped_raw_fields),
        "null_fields": len(null_fields),
    }

    return {
        "groups": groups,
        "unmapped_raw_fields": unmapped_raw_fields,
        "null_fields": null_fields,
        "coverage": coverage,
    }


_xga_fallback_cache: dict[tuple, tuple[float, float | None, float | None, dict[str, object]]] = {}
_xga_fallback_cache_lock = threading.Lock()
_xg_fallback_cache: dict[tuple, tuple[float, float | None, float | None, dict[str, object]]] = {}
_xg_fallback_cache_lock = threading.Lock()


def _xg_fallback_for_row(db: Session, row: TeamStats) -> tuple[float, float | None, float | None, dict[str, object]] | None:
    """Return native historical xG for a current row missing attacking xG.

    This is a display fallback only.  It never mutates TeamStats and is kept
    separate from the prediction resolver so the UI can explain that the
    value came from the prior native season.
    """
    key = (row.id, str(row.updated_at), row.league, row.season, row.canonical_team_id, row.team_name)
    with _xg_fallback_cache_lock:
        if key in _xg_fallback_cache:
            return _xg_fallback_cache[key]

    def _season_start(value: str | None) -> int:
        head = str(value or "").split("-", 1)[0]
        return int(head) if head.isdigit() else 0

    candidates = db.query(TeamStats).filter(
        TeamStats.league == row.league,
        TeamStats.id != row.id,
        TeamStats.season.isnot(None),
    ).all()
    team_candidates = (
        [item for item in candidates if item.canonical_team_id == row.canonical_team_id]
        if row.canonical_team_id
        else [item for item in candidates if item.team_name == row.team_name]
    )

    def _native_xg(item: TeamStats) -> tuple[float, float | None, float | None] | None:
        rates, _ = native_xg_rates(item)
        if not rates:
            return None
        return rates["xg_per_match"], rates.get("xg_home_pm"), rates.get("xg_away_pm")

    historical = [(_season_start(item.season), item, _native_xg(item)) for item in team_candidates]
    historical = [item for item in historical if item[2] is not None]
    if historical:
        _, source_row, rates = max(historical, key=lambda item: (_season_start(item[1].season), item[1].matches_played or 0))
        assert rates is not None
        result = (*rates, {"kind": "historical_team_native", "season": source_row.season, "team_stats_id": source_row.id})
    else:
        # Some Tier-B leagues have explicit non-goal estimates but no native
        # historical xG (for example Arabian Gulf League).  Reuse the latest
        # completed-season estimate only as a labelled display fallback.
        estimated = []
        for item in team_candidates:
            resolved, meta = resolve_prior_xg(db, item)
            if resolved and meta.get("estimated"):
                estimated.append((_season_start(item.season), item, resolved, meta))
        if estimated:
            _, source_row, rates, meta = max(
                estimated,
                key=lambda item: (_season_start(item[1].season), item[1].matches_played or 0),
            )
            result = (
                rates["xg_per_match"],
                rates.get("xg_home_pm"),
                rates.get("xg_away_pm"),
                {
                    "kind": "historical_team_estimate",
                    "season": source_row.season,
                    "team_stats_id": source_row.id,
                    "model_version": meta.get("model_version"),
                    "source": meta.get("source"),
                    "confidence_haircut": meta.get("confidence_haircut", 0.0),
                    "xga_per_match": rates.get("xga_per_match"),
                    "xga_home_pm": rates.get("xga_home_pm"),
                    "xga_away_pm": rates.get("xga_away_pm"),
                },
            )
        else:
            # Promoted/new teams may have no prior team row.  Use the median
            # of explicit prior-season estimates for the same league rather
            # than exposing a blank or deriving xG from goals.
            league_estimated = []
            for item in candidates:
                if (item.season or "") >= (row.season or ""):
                    continue
                resolved, meta = resolve_prior_xg(db, item)
                if resolved and meta.get("estimated"):
                    league_estimated.append((item, resolved, meta))
            if league_estimated:
                def _median(values: list[float]) -> float:
                    ordered = sorted(values)
                    middle = len(ordered) // 2
                    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2

                xg = _median([rates["xg_per_match"] for _, rates, _ in league_estimated])
                xga = _median([rates["xga_per_match"] for _, rates, _ in league_estimated])
                xg_home = _median([rates.get("xg_home_pm", rates["xg_per_match"]) for _, rates, _ in league_estimated])
                xg_away = _median([rates.get("xg_away_pm", rates["xg_per_match"]) for _, rates, _ in league_estimated])
                xga_home = _median([rates.get("xga_home_pm", rates["xga_per_match"]) for _, rates, _ in league_estimated])
                xga_away = _median([rates.get("xga_away_pm", rates["xga_per_match"]) for _, rates, _ in league_estimated])
                meta = league_estimated[0][2]
                result = (
                    xg, xg_home, xg_away,
                    {
                        "kind": "historical_league_estimate",
                        "season": max(item.season for item, _, _ in league_estimated if item.season),
                        "team_count": len(league_estimated),
                        "model_version": meta.get("model_version"),
                        "source": meta.get("source"),
                        "confidence_haircut": max(float(item[2].get("confidence_haircut") or 0.0) for item in league_estimated),
                        "xga_per_match": xga,
                        "xga_home_pm": xga_home,
                        "xga_away_pm": xga_away,
                    },
                )
            else:
                league_rows = [item for item in candidates if (item.season or "") < (row.season or "")]
                league_xg = [(_native_xg(item), item) for item in league_rows]
                league_xg = [(rates, item) for rates, item in league_xg if rates is not None]
                if not league_xg:
                    return None
                values = sorted(item[0][0] for item in league_xg)
                mid = len(values) // 2
                xg = values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2
                result = (xg, xg, xg, {"kind": "historical_league_native_median", "season": max(item.season for _, item in league_xg if item.season)})

    with _xg_fallback_cache_lock:
        if len(_xg_fallback_cache) >= 1024:
            _xg_fallback_cache.pop(next(iter(_xg_fallback_cache)))
        _xg_fallback_cache[key] = result
    return result


def _xga_fallback_for_row(db: Session, row: TeamStats) -> tuple[float, float | None, float | None, dict[str, object]] | None:
    """Return cached native historical xGA fallback for one TeamStats row."""
    key = (row.id, str(row.updated_at), row.league, row.season, row.canonical_team_id, row.team_name)
    with _xga_fallback_cache_lock:
        if key in _xga_fallback_cache:
            return _xga_fallback_cache[key]

    def _season_start(value: str | None) -> int:
        head = str(value or "").split("-", 1)[0]
        return int(head) if head.isdigit() else 0

    candidates = db.query(TeamStats).filter(
        TeamStats.league == row.league,
        TeamStats.id != row.id,
        TeamStats.season.isnot(None),
    ).all()
    team_candidates = (
        [item for item in candidates if item.canonical_team_id == row.canonical_team_id]
        if row.canonical_team_id
        else [item for item in candidates if item.team_name == row.team_name]
    )

    def _native_xga(item: TeamStats) -> tuple[float, float | None, float | None] | None:
        rates, _ = native_xg_rates(item)
        if not rates:
            return None
        return rates["xga_per_match"], rates.get("xga_home_pm"), rates.get("xga_away_pm")

    historical = [(_season_start(item.season), item, _native_xga(item)) for item in team_candidates]
    historical = [item for item in historical if item[2] is not None]
    if historical:
        _, source_row, rates = max(historical, key=lambda item: (_season_start(item[1].season), item[1].matches_played or 0))
        assert rates is not None
        result = (*rates, {"kind": "historical_team_native", "season": source_row.season, "team_stats_id": source_row.id})
    else:
        league_rows = [item for item in candidates if (item.season or "") < (row.season or "")]
        league_xga = [(_native_xga(item), item) for item in league_rows]
        league_xga = [(rates, item) for rates, item in league_xga if rates is not None]
        if not league_xga:
            return None
        values = sorted(item[0][0] for item in league_xga)
        mid = len(values) // 2
        xga = values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2
        result = (xga, xga, xga, {"kind": "historical_league_native_median", "season": max(item.season for _, item in league_xga if item.season)})

    with _xga_fallback_cache_lock:
        if len(_xga_fallback_cache) >= 1024:
            _xga_fallback_cache.pop(next(iter(_xga_fallback_cache)))
        _xga_fallback_cache[key] = result
    return result


def _sofascore_stats_payload(db: Session, row: TeamStats | None) -> dict:
    """Payload stats dari TeamStats (Sofascore sc_* + TSDL xG) — bentuk key
    IDENTIK dgn _ws_stats_payload agar tab Statistik frontend render tanpa ubahan."""
    if row is None:
        return {}
    # Keep the legacy native-source precedence intact.  The prior-season
    # estimate is a labelled display fallback only; it is never written into
    # TeamStats and never presented as provider-native xG.
    xg_for = row.ws_xg_per_match or row.sc_xg_per_match or row.xg_per_match
    xg_against = row.ws_xga_per_match or row.sc_xga_per_match or row.xga_per_match
    xg_home = row.xg_home_pm
    xga_home = row.xga_home_pm
    xg_away = row.xg_away_pm
    xga_away = row.xga_away_pm
    provenance: dict[str, object]
    xg_fallback: dict[str, object] | None = None
    xga_fallback: dict[str, object] | None = None

    if xg_for is None:
        fallback = _xg_fallback_for_row(db, row)
        if fallback:
            xg_for, xg_home, xg_away, xg_fallback = fallback

    # xG and xGA are separate provider fields.  A current-season row can have
    # native xG while xGA is temporarily absent, so the old all-or-nothing
    # fallback left a misleading blank.  Fill only the missing defensive
    # metric from native xGA history; never derive it from goals conceded.
    if xg_against is None:
        fallback = _xga_fallback_for_row(db, row)
        if fallback:
            xg_against, xga_home, xga_away, xga_fallback = fallback
        elif xg_fallback and xg_fallback.get("xga_per_match") is not None:
            xg_against = xg_fallback["xga_per_match"]
            xga_home = xg_fallback.get("xga_home_pm")
            xga_away = xg_fallback.get("xga_away_pm")

    if xg_for is not None and xg_against is not None:
        is_estimated = bool(
            xg_fallback and str(xg_fallback.get("kind") or "").endswith("_estimate")
        )
        provenance = {
            "kind": "estimated" if is_estimated else ("partial_native" if (xg_fallback or xga_fallback) else "native"),
            "source": (
                xg_fallback.get("source") if is_estimated else
                xg_fallback.get("kind") if xg_fallback else
                "whoscored" if row.ws_xg_per_match and row.ws_xga_per_match else
                "sofascore" if row.sc_xg_per_match and row.sc_xga_per_match else
                "generic"
            ),
            "season": row.season,
            "confidence_haircut": xg_fallback.get("confidence_haircut", 0.0) if is_estimated else 0.0,
        }
    elif xg_for is None and xg_against is None:
        estimated, estimate_meta = resolve_prior_xg(db, row)
        if estimated and estimate_meta.get("estimated"):
            xg_for = estimated["xg_per_match"]
            xg_against = estimated["xga_per_match"]
            xg_home = estimated["xg_home_pm"]
            xga_home = estimated["xga_home_pm"]
            xg_away = estimated["xg_away_pm"]
            xga_away = estimated["xga_away_pm"]
            provenance = {
                "kind": "estimated",
                "source": estimate_meta.get("source"),
                "season": row.season,
                "confidence_haircut": estimate_meta.get("confidence_haircut", 0.0),
            }
        else:
            provenance = {"kind": "unavailable", "source": "unavailable", "season": row.season}
    else:
        provenance = {"kind": "partial_native", "source": "incomplete", "season": row.season}
    if xga_fallback:
        provenance["xga_fallback"] = xga_fallback
    if xg_fallback:
        provenance["xg_fallback"] = xg_fallback

    return {
        "xg_for": xg_for,
        "xg_against": xg_against,
        "goals_for": row.avg_goals_for,
        "goals_against": row.avg_goals_against,
        "shots": row.avg_shots,
        "shots_on_target": row.avg_shots_on_target,
        "shots_against": None,
        "possession": row.avg_possession,
        "passes": row.accurate_passes_pm,
        "pass_success": row.accurate_passes_pct,
        "key_passes": row.key_passes_pm,
        "chances_created": row.big_chances_created_pm or row.sc_big_chances_pm,
        "dribbles": None,
        "long_balls": row.sc_long_balls_pm,
        "long_ball_share": row.sc_long_balls_pct,
        "crosses": row.sc_crosses_pm,
        "aerial_won": row.sc_aerial_duels_won_pct,
        "tackles": row.tackles_pm,
        "interceptions": row.interceptions_pm,
        "clearances": row.clearances_pm,
        "blocks": row.sc_blocked_shots_pm,
        "saves": row.sc_saves_pm,
        "fouls": row.fouls_pm,
        "yellow_cards": row.avg_yellow_cards,
        "red_cards": row.avg_red_cards,
        "xg_home": xg_home,
        "xga_home": xga_home,
        "xg_away": xg_away,
        "xga_away": xga_away,
        "xg_provenance": provenance,
    }


def _team_stats_row_for(
    db: Session,
    team_name: str,
    league: str,
    canonical_team_id: int | None = None,
) -> TeamStats | None:
    return resolve_team_stats_row(db, team_name, league, canonical_team_id)


def _sofascore_team_statistics_response(db: Session, match: Match, match_id: int) -> dict | None:
    """Fallback tab Statistik utk liga non-WhoScored (Tier B/C): TeamStats Sofascore.
    Return None bila kedua tim tak punya baris → caller lanjut ke NOT_AVAILABLE."""
    def _domestic_row_for(team_name: str, canonical_id: int | None) -> TeamStats | None:
        """Use domestic TeamStats for cup matches when cup-scoped rows do not exist.

        Tier-A cup fixtures do not have a WhoScored stage/team-statistics page,
        but the same clubs can still have useful domestic TeamStats.  Keeping
        this fallback here makes the tab degrade to PARTIAL/AVAILABLE instead
        of rendering a stage-mapping error with an otherwise empty panel.
        """
        if not canonical_id:
            return None
        rows = db.query(TeamStats).filter(
            TeamStats.canonical_team_id == canonical_id,
            TeamStats.league.notin_(ESPN_CUP_LEAGUES),
            TeamStats.season.isnot(None),
        ).all()
        if not rows:
            return None

        def _rank(row: TeamStats) -> tuple[int, int, int, str]:
            has_xg = int(any(
                value is not None and float(value) > 0
                for value in (
                    row.xg_per_match, row.sc_xg_per_match, row.ws_xg_per_match,
                    row.xga_per_match, row.sc_xga_per_match, row.ws_xga_per_match,
                )
            ))
            return (
                int(row.season == match.season),
                has_xg,
                int(row.matches_played or 0),
                str(row.season or ""),
            )

        return max(rows, key=_rank)

    home_row = _team_stats_row_for(
        db, match.home_team, match.league, match.home_canonical_team_id
    )
    away_row = _team_stats_row_for(
        db, match.away_team, match.league, match.away_canonical_team_id
    )
    if match.league in ESPN_CUP_LEAGUES:
        home_row = home_row or _domestic_row_for(match.home_team, match.home_canonical_team_id)
        away_row = away_row or _domestic_row_for(match.away_team, match.away_canonical_team_id)
    if not home_row and not away_row:
        return None

    def _side(row, team_name, canonical_id):
        stats = _sofascore_stats_payload(db, row)
        return {
            "team_name": team_name,
            "canonical_team_id": canonical_id,
            "whoscored_team_id": None,
            "stage_name": row.league if row else None,
            "apps": int(row.matches_played) if row and row.matches_played else None,
            "provider_confidence": None,
            "field_completeness": None,
            "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
            "stats": stats,
            "xg_provenance": stats.pop("xg_provenance", None),
        }

    return {
        "match_id": str(match_id),
        "status": "AVAILABLE" if home_row and away_row else "PARTIAL",
        "source": "sofascore_team_stats",
        "home": _side(home_row, match.home_team, match.home_canonical_team_id),
        "away": _side(away_row, match.away_team, match.away_canonical_team_id),
        "metadata": {
            "stage_id": None,
            "stage_name": match.league,
            "competition": match.league,
            "season_id": None,
            "league_key_internal": None,
            "competition_key_internal": None,
            "scope": "overall",
            "season": (home_row or away_row).season,
            "updated_at": max([r.updated_at for r in (home_row, away_row) if r and r.updated_at], default=None),
            "field_completeness": None,
            "provider_confidence": None,
        },
    }


@router.get("/matches/{match_id}/team-statistics")
def read_match_team_statistics(
    match_id: int,
    include_all_fields: bool = False,
    db: Session = Depends(get_db),
):
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    home_ws_id = _approved_whoscored_team_id(db, match.home_canonical_team_id)
    away_ws_id = _approved_whoscored_team_id(db, match.away_canonical_team_id)
    if not home_ws_id or not away_ws_id:
        # Tier B/C: liga tanpa mapping WhoScored → fallback stats Sofascore/TeamStats
        # (dulu langsung NOT_AVAILABLE → tab Statistik match Tier B selalu kosong
        # dgn error WHOSCORED_TEAM_MAPPING_REQUIRED walau data sc_* lengkap di DB).
        _sc = _sofascore_team_statistics_response(db, match, match_id)
        if _sc:
            return _sc
        return {
            "match_id": str(match_id),
            "status": "NOT_AVAILABLE",
            "source": "whoscored_team_stats_canonical",
            "reason": "WHOSCORED_TEAM_MAPPING_REQUIRED",
            "home": {"team_name": match.home_team, "canonical_team_id": match.home_canonical_team_id, "whoscored_team_id": home_ws_id, "stats": {}},
            "away": {"team_name": match.away_team, "canonical_team_id": match.away_canonical_team_id, "whoscored_team_id": away_ws_id, "stats": {}},
        }

    home_row, away_row = _best_ws_team_stats_pair(db, home_ws_id, away_ws_id)
    if not home_row and not away_row:
        _sc = _sofascore_team_statistics_response(db, match, match_id)
        if _sc:
            return _sc
        return {
            "match_id": str(match_id),
            "status": "NOT_AVAILABLE",
            "source": "whoscored_team_stats_canonical",
            "reason": "WHOSCORED_TEAM_STATISTICS_NOT_AVAILABLE_FOR_STAGE",
            "home": {"team_name": match.home_team, "canonical_team_id": match.home_canonical_team_id, "whoscored_team_id": home_ws_id, "stats": {}},
            "away": {"team_name": match.away_team, "canonical_team_id": match.away_canonical_team_id, "whoscored_team_id": away_ws_id, "stats": {}},
        }

    # Fetch venue-split scope rows for xG home/away
    def _scope_row(ws_id, overall_row, scope):
        if not ws_id or not overall_row:
            return None
        try:
            tid = int(ws_id)
        except ValueError:
            return None
        return db.query(WhoScoredTeamStatsCanonical).filter(
            WhoScoredTeamStatsCanonical.team_id == tid,
            WhoScoredTeamStatsCanonical.season_id == overall_row.season_id,
            WhoScoredTeamStatsCanonical.stage_id == overall_row.stage_id,
            WhoScoredTeamStatsCanonical.scope == scope,
        ).first()

    h_home_row = _scope_row(home_ws_id, home_row, "home")
    h_away_row = _scope_row(home_ws_id, home_row, "away")
    a_home_row = _scope_row(away_ws_id, away_row, "home")
    a_away_row = _scope_row(away_ws_id, away_row, "away")

    metadata_row = home_row or away_row
    completeness_values = [
        float(row.field_completeness)
        for row in (home_row, away_row)
        if row is not None and row.field_completeness is not None
    ]
    confidence_values = [
        float(row.provider_confidence)
        for row in (home_row, away_row)
        if row is not None and row.provider_confidence is not None
    ]
    response = {
        "match_id": str(match_id),
        "status": "AVAILABLE" if home_row and away_row else "PARTIAL",
        "source": "whoscored_team_stats_canonical",
        "home": {
            "team_name": match.home_team,
            "canonical_team_id": match.home_canonical_team_id,
            "whoscored_team_id": home_ws_id,
            "stage_name": home_row.stage_name if home_row else None,
            "apps": int(home_row.apps) if home_row and home_row.apps is not None else None,
            "provider_confidence": home_row.provider_confidence if home_row else None,
            "field_completeness": home_row.field_completeness if home_row else None,
            "updated_at": home_row.updated_at.isoformat() if home_row and home_row.updated_at else None,
            "stats": _ws_stats_payload(home_row, row_home=h_home_row, row_away=h_away_row),
        },
        "away": {
            "team_name": match.away_team,
            "canonical_team_id": match.away_canonical_team_id,
            "whoscored_team_id": away_ws_id,
            "stage_name": away_row.stage_name if away_row else None,
            "apps": int(away_row.apps) if away_row and away_row.apps is not None else None,
            "provider_confidence": away_row.provider_confidence if away_row else None,
            "field_completeness": away_row.field_completeness if away_row else None,
            "updated_at": away_row.updated_at.isoformat() if away_row and away_row.updated_at else None,
            "stats": _ws_stats_payload(away_row, row_home=a_home_row, row_away=a_away_row),
        },
        "metadata": {
            "stage_id": metadata_row.stage_id if metadata_row else None,
            "stage_name": metadata_row.stage_name if metadata_row else None,
            "competition": metadata_row.stage_name if metadata_row else None,
            "league_key_internal": metadata_row.league_key_internal if metadata_row else None,
            "competition_key_internal": metadata_row.competition_key_internal if metadata_row else None,
            "season_id": metadata_row.season_id if metadata_row else None,
            "scope": metadata_row.scope if metadata_row else None,
            "updated_at": max([row.updated_at for row in (home_row, away_row) if row and row.updated_at], default=None),
            "field_completeness": (sum(completeness_values) / len(completeness_values)) if completeness_values else None,
            "provider_confidence": (sum(confidence_values) / len(confidence_values)) if confidence_values else None,
        },
    }

    if include_all_fields:
        response["all_fields"] = _build_all_fields_payload(
            db, home_ws_id, away_ws_id, home_row, away_row
        )
        cov = response["all_fields"]["coverage"]
        response["metadata"]["field_registry_count"] = cov["field_registry_count"]
        response["metadata"]["raw_fields_count"] = cov["raw_fields_count"]
        response["metadata"]["canonical_fields_count"] = cov["canonical_fields_count"]

    return response


# ─── Stats ────────────────────────────────────────────────────────────────────

@router.get("/stats")
def get_team_stats(
    league: str | None = None,
    team: str | None = None,
    season: str | None = None,
    canonical_team_id: int | None = None,
    db: Session = Depends(get_db),
):
    """Ambil statistik tim.

    season: filter musim eksplisit (mis. "2025-2026"). Default = musim berjalan
    per liga (canonical) agar tidak nampilin campur musim. Baris NT (sentinel
    "NT"/None) selalu disertakan karena tidak punya versi musim yang lebih baru.

    canonical_team_id: seleksi berbasis IDENTITAS, bukan tebak-nama. Filter
    `team=` mencocokkan SUBSTRING, jadi satu query bisa mengembalikan KLUB
    BERBEDA — `team=Fortaleza` menjaring `Fortaleza` (Brasileirão) DAN
    `Fortaleza CEIF` (Liga BetPlay), dan pemanggil terpaksa menebak mana yang
    dimaksud. Dengan id, nama yang dipakai diambil dari himpunan identitas
    (`canonical_name` + alias + nama provider terverifikasi) lewat helper yang
    SAMA dengan `resolve_team_stats_row`, sehingga jalur baca UI dan jalur baca
    prediksi tak bisa berbeda pendapat soal siapa klub ini.
    """
    query = db.query(TeamStats)
    if league:
        query = query.filter(TeamStats.league == league)
    if canonical_team_id:
        names = identity_team_names(db, canonical_team_id)
        if names:
            query = query.filter(TeamStats.team_name.in_(sorted(names)))
        elif team:
            # Id tak dikenal → jangan diam-diam mengembalikan SEMUA tim; turun
            # ke perilaku lama hanya bila pemanggil juga mengirim nama.
            query = query.filter(TeamStats.team_name.ilike(f"%{team}%"))
        else:
            return []
    elif team:
        query = query.filter(TeamStats.team_name.ilike(f"%{team}%"))
    if season:
        query = query.filter(TeamStats.season == season)

    stats = query.all()
    if not season:
        # Default: hanya musim berjalan per liga (+ sentinel NT)
        stats = [
            s for s in stats
            if s.season in (None, "NT") or s.season == canonical_season(s.league or "")
        ]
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


@router.get("/seasons")
def get_seasons(league: str | None = None, db: Session = Depends(get_db)):
    """Daftar musim yang punya data TeamStats untuk satu liga (untuk dropdown UI).

    Diurutkan terbaru dulu. `current` = musim berjalan canonical (default generate).
    Baris NT sentinel ("NT"/None) dikecualikan.
    """
    q = db.query(TeamStats.season).filter(
        TeamStats.season.isnot(None), TeamStats.season != "NT"
    )
    if league:
        q = q.filter(TeamStats.league == league)
    seasons = {r[0] for r in q.distinct().all() if r[0]}
    current = canonical_season(league) if league else None
    if current:
        seasons.add(current)  # musim baru bisa belum punya baris
    return {"seasons": sorted(seasons, reverse=True), "current": current}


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


@router.post("/scrape/fotmob/players")
def scrape_fotmob_players(
    background_tasks: BackgroundTasks,
    team_id: int | None = None,
    team: str | None = None,
    delay: float = 1.0,
):
    """Scrape seluruh skuad FotMob → PlayerStats (source='fotmob', SUMBER UTAMA).
    Beri `team_id` (id FotMob) langsung, atau `team` (nama, resolve fuzzy via
    fotmob.TEAMS). Background — cek hasil di PlayerStats source=fotmob."""
    from backend.scraper.fotmob_player import scrape_and_save_team
    from backend.scraper.fotmob import _find_team_id
    from backend.models.database import SessionLocal as _SL
    tid = team_id
    if tid is None and team:
        tid = _find_team_id(team)
    if not tid:
        raise HTTPException(status_code=404,
                            detail="team_id FotMob tak ditemukan — beri ?team_id= eksplisit")

    def _job(tid_: int, delay_: float):
        _db = _SL()
        try:
            scrape_and_save_team(tid_, _db, delay=delay_)
        finally:
            _db.close()

    background_tasks.add_task(_job, tid, delay)
    return {"status": "scraping", "team_id": tid, "source": "fotmob",
            "note": "background — cek PlayerStats source=fotmob beberapa saat lagi"}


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
    """Scrape klasemen liga ber-tier (bukan cup) dari ESPN secara sequential di background."""
    leagues = [lg for lg in ESPN_REFRESH_LEAGUES if lg not in ESPN_CUP_LEAGUES]
    def _run():
        from backend.scraper.espn import _ESPN_DEAD_SLUGS, LEAGUES as _ESPN_SLUGS
        for league in leagues:
            try:
                if _ESPN_SLUGS.get(league) in _ESPN_DEAD_SLUGS:
                    _save_sofascore_standings(league, db)
                else:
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


def _build_espn_all_leagues(tiers: str) -> list[str]:
    """Build the league list for /scrape/espn/all based on requested tiers.

    tiers: comma-separated tier letters, e.g. "A,B" or "A,B,C" or "all".
    """
    tiers = tiers.strip().upper()
    if tiers == "ALL":
        return list(ESPN_REFRESH_LEAGUES)
    selected = {t.strip() for t in tiers.split(",") if t.strip()}
    leagues: set[str] = set()
    if "A" in selected:
        leagues.update(TIER_A_LEAGUES)
    if "B" in selected:
        leagues.update(TIER_B_LEAGUES)
    if "C" in selected:
        from backend.scraper.espn import TIER_C_LEAGUES
        leagues.update(TIER_C_LEAGUES)
    return sorted(leagues)


@router.post("/scrape/espn/all")
def trigger_espn_all(
    background_tasks: BackgroundTasks,
    tiers: str = "A,B",
    include_nt: bool = True,
    db: Session = Depends(get_db),
):
    """Scrape fixtures + past results + standings dari ESPN untuk tier tertentu.

    Query params:
        tiers: tier letters, e.g. "A,B" (default) atau "A,B,C" / "all".
        include_nt: include kompetisi NT (default True).
    """
    league_list = _build_espn_all_leagues(tiers)
    if not league_list:
        raise HTTPException(status_code=400, detail="tiers tidak valid, gunakan 'A', 'B', 'C', atau kombinasi")

    job_service = ScrapeJobService(db)
    job_service.fail_stale_scrape_jobs(
        job_type="ESPN_ALL", scope_type="all", scope_key_prefix="espn-all",
        stale_after_seconds=2 * 60 * 60,
    )
    active = job_service.find_active_scrape_job(
        job_type="ESPN_ALL", scope_type="all", scope_key="espn-all",
    )
    if active:
        response = scrape_job_to_dict(active)
        response.update({"status": "already_running", "message": "ESPN scraping masih berjalan"})
        return response

    nt_items = (len(ESPN_NT_COMPETITIONS) if include_nt else 0) + 3
    try:
        job = job_service.create_scrape_job(
            job_type="ESPN_ALL", scope_type="all", scope_key="espn-all",
            payload={"provider": "espn", "executor": "fastapi_background", "tiers": tiers, "include_nt": include_nt},
            total_items=len(league_list) + nt_items,
            start_immediately=True,
            worker_id=f"fastapi-background:{os.getpid()}",
        )
    except IntegrityError:
        db.rollback()
        active = job_service.find_active_scrape_job(
            job_type="ESPN_ALL", scope_type="all", scope_key="espn-all",
        )
        if active:
            response = scrape_job_to_dict(active)
            response.update({"status": "already_running", "message": "ESPN scraping masih berjalan"})
            return response
        raise HTTPException(status_code=409, detail="ESPN scraping batch lain masih berjalan")
    job_id = job.id

    def _run_all_impl():
        run_db = SessionLocal()
        run_service = ScrapeJobService(run_db)
        # Guard per-liga (pola sama loop NT di bawah) — dulu satu liga error
        # mematikan sisa loop diam-diam tanpa jejak liga mana yang gagal.
        _failed: list[str] = []
        _failed_nt: list[str] = []
        from backend.scraper.espn import _ESPN_DEAD_SLUGS, LEAGUES as _ESPN_SLUGS
        for league in league_list:
            try:
                if _ESPN_SLUGS.get(league) in _ESPN_DEAD_SLUGS:
                    # ESPN tak melayani liga ini (400 permanen). Fixture diambil dari
                    # Sofascore, yang MEMANG sudah jadi sumber stats liga-liga ini.
                    _save_sofascore_fixtures_fallback(league, run_db)
                    # Standings ikut dari Sofascore: sebelumnya di-skip total,
                    # sehingga `standing_mid` (komponen DCI 25%) dan rank selalu
                    # None untuk ~9 liga Tier B ber-slug mati.
                    if league not in ESPN_CUP_LEAGUES:
                        _save_sofascore_standings(league, run_db)
                else:
                    _save_espn_fixtures(league, run_db)
                    if league not in ESPN_CUP_LEAGUES:
                        _save_espn_standings(league, run_db)
            except Exception as e:
                _failed.append(league)
                logger.warning(f"[ESPN/All] ✗ {league}: {type(e).__name__}: {e}")
            run_service.update_scrape_job_progress(
                job_id, processed_delta=1,
                success_delta=0 if league in _failed else 1,
                failed_delta=1 if league in _failed else 0,
                result={"current": league, "failed": list(_failed)},
            )
        if _failed:
            logger.error(f"[ESPN/All] {len(_failed)} liga GAGAL: {', '.join(_failed)}")
        else:
            logger.info(f"[ESPN/All] ✓ {len(league_list)} liga selesai tanpa error")
        # Scrape NT competitions + resolve placeholders + recompute NT stats
        for comp in (ESPN_NT_COMPETITIONS if include_nt else []):
            try:
                _save_espn_fixtures_nt(comp, run_db)
                logger.info(f"[ESPN/All] ✓ NT {comp}")
            except Exception as e:
                _failed_nt.append(comp)
                logger.warning(f"[ESPN/All] ✗ NT {comp}: {e}")
            run_service.update_scrape_job_progress(
                job_id, processed_delta=1,
                success_delta=0 if comp in _failed_nt else 1,
                failed_delta=1 if comp in _failed_nt else 0,
                result={"current": comp, "failed": list(_failed + _failed_nt)},
            )
        # Hook: backfill identitas kanonik tim — fixture baru lahir TANPA canonical
        # id → graph/scrape-all mentok TEAM_MAPPING_REQUIRED sampai backfill jalan
        # (dulu manual-only via backend/tools). Idempotent & murah (~detik).
        try:
            from backend.tools.backfill_team_identity_from_espn_matches import backfill as _identity_backfill
            _bf = _identity_backfill(update_matches=True, db=run_db)
            logger.info(
                f"[ESPN/All] identity backfill: ready={_bf.get('matches_ready')} "
                f"mapping_required={_bf.get('matches_team_mapping_required')}"
            )
        except Exception as e:
            logger.error(f"[ESPN/All] identity backfill gagal: {e}")
        run_service.update_scrape_job_progress(job_id, processed_delta=1, result={"phase": "identity_backfill", "failed": list(_failed + _failed_nt)})
        try:
            recompute_nt_stats(run_db)
        except Exception as e:
            logger.error(f"[ESPN/All] recompute_nt_stats gagal: {e}")
        run_service.update_scrape_job_progress(job_id, processed_delta=1, result={"phase": "recompute_nt_stats", "failed": list(_failed + _failed_nt)})
        # Otomatis evaluasi akurasi setelah semua fixture diupdate
        try:
            _evaluate_finished_matches(run_db)
        except Exception as e:
            logger.error(f"[ESPN/All] check_accuracy gagal: {e}")
        run_service.update_scrape_job_progress(job_id, processed_delta=1, result={"phase": "check_accuracy", "failed": list(_failed + _failed_nt)})
        result = {
            "failed": list(_failed), "failed_nt": list(_failed_nt),
            "successful_leagues": len(league_list) - len(_failed),
        }
        if _failed or _failed_nt:
            run_service.mark_scrape_job_partial(job_id, result=result, error_summary=", ".join(_failed + _failed_nt))
        else:
            run_service.mark_scrape_job_success(job_id, result=result)
        run_db.close()
    def _run_all():
        try:
            _run_all_impl()
        except Exception as exc:
            logger.exception("[ESPN/All] unexpected batch failure")
            failure_db = SessionLocal()
            try:
                ScrapeJobService(failure_db).mark_scrape_job_failed(
                    job_id, error_summary=f"{type(exc).__name__}: {exc}"
                )
            finally:
                failure_db.close()
    background_tasks.add_task(_run_all)
    response = scrape_job_to_dict(job)
    response["message"] = f"ESPN scraping {len(ESPN_REFRESH_LEAGUES)} liga (tier + cup) + {len(ESPN_NT_COMPETITIONS)} NT competitions dimulai"
    return response


@router.get("/scrape/espn/all/status")
def get_espn_all_status():
    """Return persistent ESPN-all job state so clients survive restarts/workers."""
    db = SessionLocal()
    try:
        job = ScrapeJobService(db).list_scrape_jobs(job_type="ESPN_ALL", limit=1)
        if not job:
            return {"status": "IDLE", "job_id": None}
        payload = scrape_job_to_dict(job[0])
        payload["job_id"] = job[0].id
        return payload
    finally:
        db.close()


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

    _queue_sofascore_provider_task(
        background_tasks,
        _save_sofascore_nt_stats,
        competition,
        db,
    )
    return {"message": f"NT Sofascore stats scraping untuk {competition} dimulai"}


@router.post("/scrape/nt/all")
def trigger_nt_all(background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Scrape fixtures + Sofascore stats semua kompetisi timnas + recompute NT team stats.

    Dijalankan otomatis oleh /scrape/espn/all. Bisa juga dipanggil manual.
    Flow per kompetisi:
      1. Scrape upcoming (60d) + past (60d) dari ESPN → resolve placeholders
      2. Scrape Sofascore stats (shots, possession, big chances, dll.) per tim
    Setelah semua kompetisi: recompute_nt_stats() dari match history di DB.
    """
    comps = list(ESPN_NT_COMPETITIONS.keys())

    def _run():
        flagged = False  # True setelah Sofascore nge-flag IP → stop scrape stats
        # Cache bersama lintas-kompetisi: tim yang main di banyak kompetisi NT
        # (Spain, France, dll.) hanya di-search + fetch-events SEKALI per run.
        nt_cache: dict = {"ids": {}, "events": {}}
        for comp in comps:
            try:
                _save_espn_fixtures_nt(comp, db)  # ESPN — tidak ada risk flag
                logger.info(f"[NT/All] fixtures ✓ {comp}")
            except Exception as e:
                logger.warning(f"[NT/All] fixtures ✗ {comp}: {e}")
            if flagged:
                continue  # lewati sc-stats, tapi fixtures tetap jalan
            try:
                _save_sofascore_nt_stats(comp, db, cache=nt_cache)
                logger.info(f"[NT/All] sc-stats ✓ {comp}")
            except SofascoreChallengeError as e:
                logger.error(f"[NT/All] ABORT sc-stats — IP ter-flag Sofascore: {e}. "
                             f"Stop scrape stats; fixtures lanjut. Scrape stats lagi nanti (30 menit+).")
                flagged = True
            except Exception as e:
                logger.warning(f"[NT/All] sc-stats ✗ {comp}: {e}")
        try:
            saved = recompute_nt_stats(db)
            logger.info(f"[NT/All] recompute_nt_stats selesai: {saved} tim diperbarui")
        except Exception as e:
            logger.error(f"[NT/All] recompute_nt_stats gagal: {e}")

    _queue_sofascore_provider_task(background_tasks, _run)
    return {
        "message": f"NT scrape semua {len(comps)} kompetisi dimulai (fixtures + stats)",
        "competitions": comps,
    }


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
                        existing.home_team_espn_id = f.get("home_team_espn_id") or existing.home_team_espn_id
                        existing.away_team_espn_id = f.get("away_team_espn_id") or existing.away_team_espn_id
                    else:
                        db.add(Match(
                            sofascore_id=espn_id,
                            home_team=f["home_team"],
                            away_team=f["away_team"],
                            home_team_espn_id=f.get("home_team_espn_id"),
                            away_team_espn_id=f.get("away_team_espn_id"),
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
        _evaluate_finished_matches(db)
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
    season: str | None = None,
    db: Session = Depends(get_db),
):
    """Ambil klasemen musim terbaru untuk satu atau semua liga.

    Standing rows are retained historically, so filtering only by league can
    leak relegated teams or old positions into the current table. Prefer the
    canonical current season; if it has not been ingested yet, fall back to
    the newest season actually present for that league.
    """
    query = db.query(Standing)
    if league:
        query = query.filter(Standing.league == league)
    rows = query.all()

    by_league: dict[str, list[Standing]] = {}
    for row in rows:
        by_league.setdefault(row.league, []).append(row)

    selected: list[Standing] = []
    selected_seasons: dict[str, str | None] = {}
    for league_name, league_rows in by_league.items():
        current = canonical_season(league_name)
        available = {row.season for row in league_rows if row.season}
        target = season if season is not None else (
            current if current in available else max(available, default=None)
        )
        if target not in available:
            continue
        selected_seasons[league_name] = target
        selected.extend(row for row in league_rows if row.season == target)

    standings = sorted(
        selected,
        key=lambda row: (row.league, row.group_name or "", row.position or 9999),
    )
    return [
        {
            "league": s.league,
            "season": selected_seasons.get(s.league),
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
    if task["status"] == "deferred":
        return {
            "status": "deferred",
            "result": task.get("result"),
            "retry_at": task.get("retry_at"),
            "deferred_attempt": task.get("deferred_attempt", 0),
            "match_id": task["match_id"],
        }
    if task["status"] == "expired":
        return {"status": "expired", "error": task.get("error"), "match_id": task["match_id"]}

    return {"status": "error", "error": task["error"], "match_id": task["match_id"]}


@router.get("/predict/{match_id}/analysis")
def get_ai_analysis(match_id: int, db: Session = Depends(get_db)):
    """Ambil analisis AI yang sudah ter-cache (tanpa generate). null bila belum ada."""
    from backend.services.ai_analysis_service import get_cached_analysis
    from backend.core.deepseek_compliance import public_analysis_view
    cached = get_cached_analysis(db, match_id)
    return public_analysis_view({"available": cached is not None, "analysis": cached})


@router.post("/predict/{match_id}/analysis")
def make_ai_analysis(match_id: int, force: bool = False, db: Session = Depends(get_db)):
    """Generate (atau ambil cache) analisis AI naratif atas hasil prediksi match.
    force=true → regenerate walau cache valid. Butuh prediksi sudah ada."""
    from backend.services.ai_analysis_service import generate_match_analysis
    from backend.core.deepseek_compliance import public_analysis_view
    result = generate_match_analysis(db, match_id, force=force)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return public_analysis_view(result)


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
                if not t or t["status"] in ("done", "error", "deferred", "expired"):
                    yield "data: __DONE__\n\n"
                    return

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/predict/{match_id}")
def predict(match_id: int, model: str = _DEFAULT_MODEL, backtest: bool = False,
            use_llm_turn1: bool | None = None, season: str | None = None,
            persist: bool | None = None, dc_w: float | None = None):
    """
    Submit prediksi sebagai background task.
    backtest=true: izinkan predict finished match, hasil evaluasi disertakan saat done.
    use_llm_turn1: default ikut backtest flag — backtest=True → LLM off, backtest=False → LLM on.
                   Override eksplisit dengan use_llm_turn1=true/false.
    season: override musim baca TeamStats (mis. "2025-2026" untuk backtest musim lalu).
            None = musim berjalan otomatis (produksi).
    Langsung return task_id, client polling GET /predict/task/{task_id}.
    """
    # Default: LLM on untuk generate normal, off untuk backtest (kecepatan)
    if use_llm_turn1 is None:
        use_llm_turn1 = not backtest
    _cleanup_old_tasks()
    _params = (match_id, backtest, use_llm_turn1, season, persist, dc_w, model)
    task_id = str(uuid.uuid4())
    with _predict_tasks_lock:
        # Audit #3a — dedup: task identik (match + param sama) masih jalan →
        # return task_id existing, jangan antri dobel (double-click UI / retry
        # client = 2x biaya OpenAI + race delete/insert di match yang sama).
        for _tid, _t in _predict_tasks.items():
            if _t.get("status") in ("processing", "deferred") and _t.get("params") == _params:
                return {"task_id": _tid, "status": "processing", "backtest": backtest,
                        "use_llm_turn1": use_llm_turn1, "deduped": True}
        # Audit #3b — cap antrian: ThreadPoolExecutor.submit() unbounded → tanpa
        # cap, siapa pun bisa antri ribuan prediksi (memori + tagihan OpenAI).
        _pending = sum(1 for _t in _predict_tasks.values() if _t.get("status") == "processing")
        if _pending >= _PREDICT_QUEUE_MAX:
            raise HTTPException(
                status_code=429,
                detail=f"Antrian predict penuh ({_pending}/{_PREDICT_QUEUE_MAX}) — coba lagi nanti",
            )
        _predict_tasks[task_id] = {
            "status": "processing",
            "result": None,
            "error": None,
            "started_at": time.time(),
            "match_id": match_id,
            "backtest": backtest,
            "params": _params,
            "log_queue": _queue_module.Queue(),
        }
    _predict_executor.submit(_run_predict_task, task_id, match_id, model, backtest, use_llm_turn1, season, persist, dc_w)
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
    match = db.query(Match).filter(Match.id == match_id).first()
    best_bet = _match_to_dict(match)["best_bet"] if match else None
    value_bets = [
        {
            "type":          p.prediction_type,
            "value":         p.prediction_value,
            "confidence":    p.confidence,
            "implied_prob":  p.market_implied_prob,
            "edge_pct":      round(p.value_bet_edge * 100, 1) if p.value_bet_edge else None,
        }
        for p in preds
        if matches_final_best_bet(p.prediction_type, p.prediction_value, best_bet)
    ]

    return {
        "match_id": match_id,
        "odds":     raw,
        "summary":  summary,
        "value_bets": value_bets,
    }


@router.post("/scrape/match/{match_id}/odds")
def refresh_match_1xbet_odds(match_id: int, db: Session = Depends(get_db)):
    """Refresh 1xBet odds for one match without generating or persisting predictions."""
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    readiness = _build_match_prediction_readiness(db, match_id)
    if "REFRESH_1XBET_ODDS" not in (readiness.get("required_action_codes") or []):
        summary = build_1xbet_odds_summary(db, match_id)
        return {
            "match_id": match_id,
            "status": "SKIPPED",
            "bookmaker": "1xBet",
            "reason": "ODDS_REFRESH_NOT_REQUIRED",
            "latest_snapshot_at": summary.get("latest_snapshot_at") if summary else None,
            "markets": summary.get("markets_available", []) if summary else [],
            "rows_inserted": 0,
            "prediction_readiness": readiness,
        }
    try:
        rows_inserted = fetch_and_save_odds(match_id, db)
    except Exception as exc:
        logger.warning("[Odds] 1xBet refresh failed for match %s: %s", match_id, exc, exc_info=True)
        summary = build_1xbet_odds_summary(db, match_id)
        return {
            "match_id": match_id,
            "status": "FAILED",
            "bookmaker": "1xBet",
            "reason": "ODDS_REFRESH_FAILED",
            "latest_snapshot_at": summary.get("latest_snapshot_at") if summary else None,
            "markets": summary.get("markets_available", []) if summary else [],
            "rows_inserted": 0,
            "prediction_readiness": _build_match_prediction_readiness(db, match_id),
        }
    summary = build_1xbet_odds_summary(db, match_id)
    if rows_inserted <= 0:
        return {
            "match_id": match_id,
            "status": "FAILED",
            "bookmaker": "1xBet",
            "reason": "ODDS_NOT_FOUND",
            "latest_snapshot_at": summary.get("latest_snapshot_at") if summary else None,
            "markets": summary.get("markets_available", []) if summary else [],
            "rows_inserted": 0,
            "prediction_readiness": _build_match_prediction_readiness(db, match_id),
        }
    return {
        "match_id": match_id,
        "status": "SUCCESS",
        "bookmaker": "1xBet",
        "latest_snapshot_at": summary.get("latest_snapshot_at"),
        "markets": summary.get("markets_available", []),
        "rows_inserted": rows_inserted,
        "prediction_readiness": _build_match_prediction_readiness(db, match_id),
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

    rows = q.order_by(Prediction.value_bet_edge.desc()).yield_per(500)

    result = []
    for p, m in rows:
        if not matches_final_best_bet(
            p.prediction_type, p.prediction_value, _match_to_dict(m)["best_bet"]
        ):
            continue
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
        if len(result) >= limit:
            break

    return {"total": len(result), "items": result}


# ── CLV (Closing Line Value) ─────────────────────────────────────────────────

@router.post("/odds/close/{match_id}")
def fetch_closing_odds_endpoint(match_id: int, db: Session = Depends(get_db)):
    """Re-fetch odds sebagai closing snapshot (menjelang/saat kickoff)."""
    from backend.services.odds_service import fetch_closing_odds
    updated = fetch_closing_odds(match_id, db)
    return {"match_id": match_id, "predictions_updated": updated}


@router.post("/odds/close-batch")
def fetch_closing_odds_batch(
    window_back_h: float = 0.25,
    window_fwd_h: float = 5.0 / 60.0,
    limit: int = 30,
    db: Session = Depends(get_db),
):
    """Capture closing odds untuk semua match yang kickoff dalam window
    [now − window_back_h, now + window_fwd_h] dan punya prediksi ber-odds_at_prediction
    tapi belum punya odds_at_close.

    Window default adalah T−15 sampai T+5 menit agar exact-line O/U evaluator
    hanya menerima snapshot yang layak disebut closing. Jalankan tiap lima menit
    melalui cron eksternal. Abort batch saat IP ke-flag (SofascoreChallengeError).
    """
    from backend.services.odds_service import fetch_closing_odds
    now = datetime.utcnow()
    lo, hi = now - timedelta(hours=window_back_h), now + timedelta(hours=window_fwd_h)
    matches = (
        db.query(Match)
        .join(Prediction, Prediction.match_id == Match.id)
        .filter(
            Match.match_date >= lo, Match.match_date <= hi,
            Prediction.odds_at_prediction.isnot(None),
            Prediction.odds_at_close.is_(None),
        )
        .distinct().limit(limit).all()
    )
    results = []
    for m in matches:
        try:
            n = fetch_closing_odds(m.id, db)
            results.append({"match_id": m.id, "match": f"{m.home_team} vs {m.away_team}", "predictions_updated": n})
        except SofascoreChallengeError as e:
            results.append({"match_id": m.id, "error": f"challenge — batch aborted: {e}"})
            break
        except Exception as e:
            results.append({"match_id": m.id, "error": str(e)})
    return {
        "window_utc": [lo.isoformat(), hi.isoformat()],
        "matches_found": len(matches),
        "results": results,
    }


@router.get("/matches/{match_id}/prediction-features")
def get_prediction_features(
    match_id: int,
    include_lambda_trace: bool = False,
    db: Session = Depends(get_db),
):
    """
    Return structured prediction feature snapshot for a match.
    Read-only — no DB write, no prediction generation, no LLM call.

    ?include_lambda_trace=true  also computes graph shadow lambda trace
    (uses default legacy λ=1.3 as placeholder when no stored prediction λ).
    """
    from backend.core.prediction.feature_builder import build_prediction_features
    features = build_prediction_features(db, match_id, mode="snapshot")
    if features.get("match", {}).get("match_id") is None and not features.get("match"):
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail=f"Match {match_id} not found")

    if include_lambda_trace:
        from backend.core.prediction.lambda_trace import build_lambda_trace
        from backend.models.database import Prediction
        # Try to read stored lambda from last prediction row
        prows = (
            db.query(Prediction)
            .filter(Prediction.match_id == match_id, Prediction.market_type == "1x2")
            .order_by(Prediction.created_at.desc())
            .first()
        )
        stored_lam_h = stored_lam_a = None
        if prows and prows.poisson_data:
            import json as _json
            try:
                _pd = _json.loads(prows.poisson_data) if isinstance(prows.poisson_data, str) else (prows.poisson_data or {})
                stored_lam_h = _pd.get("lambda_home")
                stored_lam_a = _pd.get("lambda_away")
            except Exception:
                pass
        features["lambda_trace_v1"] = build_lambda_trace(
            match_id=match_id,
            legacy_lambda_home=float(stored_lam_h) if stored_lam_h else None,
            legacy_lambda_away=float(stored_lam_a) if stored_lam_a else None,
            graph_features=features,
            mode="shadow",
            include_shadow_probabilities=True,
        )
    return features


# NOTE: /clv/summary HARUS dideklarasi SEBELUM /clv/{match_id} — FastAPI match
# route berurutan; kalau dibalik, "summary" ke-parse sebagai match_id → 422.
@router.get("/clv/summary")
def get_clv_summary(lookback_days: int = 90, db: Session = Depends(get_db)):
    """Aggregate CLV stats across all matches."""
    from backend.services.odds_service import compute_clv_summary
    return compute_clv_summary(db, lookback_days)


@router.get("/clv/{match_id}")
def get_match_clv(match_id: int, db: Session = Depends(get_db)):
    """Hitung CLV per market untuk satu match."""
    from backend.services.odds_service import compute_clv
    clv = compute_clv(match_id, db)
    return {"match_id": match_id, "clv": clv}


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
    _queue_sofascore_provider_task(background_tasks, _save_all_sofascore_stats)
    return {"message": f"Sofascore team stats scraping semua {len(SOFASCORE_LEAGUES)} liga dimulai"}


@router.post("/scrape/sofascore/stats/uefa-feeders")
def trigger_sofascore_uefa_feeders(background_tasks: BackgroundTasks):
    """Scrape statistik tim liga domestik Eropa (feeder UEFA) — lebih cepat dari /all."""
    valid = [l for l in _UEFA_DOMESTIC_LEAGUES if l in SOFASCORE_LEAGUES]
    _queue_sofascore_provider_task(
        background_tasks,
        _save_uefa_feeder_stats,
        valid,
    )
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
    _queue_sofascore_provider_task(
        background_tasks,
        _save_uefa_feeder_stats,
        valid,
    )
    return {"message": f"Scraping {len(valid)} liga ({continent}) dimulai", "leagues": valid}


@router.post("/scrape/sofascore/stats/continents/all")
def trigger_sofascore_all_continents(background_tasks: BackgroundTasks):
    """Scrape statistik tim untuk semua benua (europe + asia + americas)."""
    valid = []
    for leagues in LEAGUES_BY_CONTINENT.values():
        valid.extend([l for l in leagues if l in SOFASCORE_LEAGUES and l not in valid])
    _queue_sofascore_provider_task(
        background_tasks,
        _save_uefa_feeder_stats,
        valid,
    )
    return {"message": f"Scraping {len(valid)} liga (semua benua) dimulai", "leagues": valid}


@router.post("/scrape/sofascore/stats/{league}")
def trigger_sofascore_team_stats(
    league: str,
    background_tasks: BackgroundTasks,
    season: str | None = None,
):
    """Scrape statistik tim dari Sofascore untuk satu liga (background task).

    `season` opsional: override canonical_season() saat backfill snapshot
    musim yang bukan musim berjalan (mis. dipanggil off-window rollover,
    mis. 25/26 setelah canonical sudah geser ke 26/27) — tanpa ini row
    existing tak ketemu → fuzzy-match query kosong → semua tim jatuh ke
    jalur "create new row" (baris duplikat kosong, ws_xga/xG lama terpisah).
    """
    if league not in SOFASCORE_LEAGUES:
        raise HTTPException(
            status_code=400,
            detail=f"League '{league}' tidak tersedia. Pilihan: {list(SOFASCORE_LEAGUES.keys())}",
        )
    _queue_sofascore_provider_task(
        background_tasks,
        _save_sofascore_team_stats,
        league,
        None,
        season,
    )
    return {"message": f"Sofascore team stats scraping untuk {league} dimulai", "season": season}


def _tier_league_list(tier: str) -> list[str]:
    """Daftar liga Sofascore per tier. Tier C dilayani mekanisme SAMA dgn Tier B —
    dua-duanya bersumber Sofascore; bedanya hanya ketersediaan kolom sc_*."""
    from backend.scraper.espn import TIER_B_LEAGUES, TIER_C_LEAGUES

    t = (tier or "").upper()
    if t == "B":
        return list(TIER_B_LEAGUES)
    if t == "C":
        return list(TIER_C_LEAGUES)
    raise HTTPException(status_code=400, detail="tier harus 'B' atau 'C'")


def _run_xg_refresh_core(
    league: str,
    job_id: int,
    worker_db: Session,
    worker_jobs: ScrapeJobService,
    *,
    mark_final: bool = True,
) -> dict:
    """Core xG refresh for one league. Updates the given job and optionally marks it final."""
    from datetime import datetime as _dt, timedelta as _td
    from backend.scraper.sofascore_http import SofascoreChallengeError

    current = worker_jobs.get_scrape_job(job_id)
    if current is None or current.status == "CANCELLED":
        return {"league": league, "status": "cancelled"}

    since = (_dt.utcnow() - _td(days=30)).strftime("%Y-%m-%d")
    try:
        response = scrape_batch_match_stats(
            league,
            limit=15,
            since_date=since,
            skip_fotmob=True,
            db=worker_db,
        )
        pending = int(response.get("pending", 0) or 0)
        processed = int(response.get("processed", 0) or 0)
        if processed < pending:
            raise SofascoreChallengeError(
                f"incomplete match-stat batch: {processed}/{pending}"
            )
        result = {
            "league": league,
            "phase": "match_xg",
            "deferred": False,
            "response": response,
        }
        worker_jobs.update_scrape_job_progress(
            job_id,
            processed_delta=1,
            success_delta=1,
            result=result if mark_final else None,
        )
        if mark_final:
            worker_jobs.mark_scrape_job_success(job_id, result=result)
        logger.info(
            "[SofaXG] OK %s: pending=%d saved=%s teams_updated=%s",
            league, pending, response.get("saved", 0), response.get("teams_updated"),
        )
        return {"league": league, "status": "success", "result": result}
    except SofascoreChallengeError as exc:
        reason = f"CHALLENGE: {exc}"
        result = {
            "league": league,
            "phase": "match_xg",
            "deferred": True,
            "deferred_reason": reason,
        }
        worker_jobs.update_scrape_job_progress(
            job_id,
            processed_delta=1,
            skipped_delta=1,
            result=result if mark_final else None,
            error_summary=reason,
        )
        if mark_final:
            worker_jobs.mark_scrape_job_partial(
                job_id,
                result=result,
                error_summary=reason,
            )
        logger.warning("[SofaXG] Deferred %s: %s", league, reason)
        return {"league": league, "status": "deferred", "result": result}
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        result = {
            "league": league,
            "phase": "match_xg",
            "deferred": False,
            "error": reason,
        }
        worker_jobs.update_scrape_job_progress(
            job_id,
            processed_delta=1,
            failed_delta=1,
            result=result if mark_final else None,
            error_summary=reason,
        )
        if mark_final:
            worker_jobs.mark_scrape_job_failed(
                job_id,
                result=result,
                error_summary=reason,
            )
        logger.exception("[SofaXG] Failed %s: %s", league, reason)
        return {"league": league, "status": "failed", "result": result}


@router.post("/scrape/sofascore/xg/{league}")
def trigger_sofascore_xg_refresh(
    league: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Queue a bounded, retryable SofaScore match-xG refresh for one league.

    Seasonal team statistics and match-level xG have different provider cost
    and failure modes.  This deliberately keeps the xG work outside the bulk
    team-stats job: a provider challenge defers only this league and never
    downgrades a completed seasonal roster scrape.
    """
    known_leagues = set(_tier_league_list("B")) | set(_tier_league_list("C"))
    if league not in known_leagues:
        raise HTTPException(status_code=404, detail=f"Liga Sofascore tidak dikenal: {league}")

    scope_key = f"sofascore-xg:{league}"
    job_service = ScrapeJobService(db)
    with _sofascore_tier_job_lock:
        job_service.fail_stale_scrape_jobs(
            job_type="MATCH_XG_REFRESH",
            scope_type="competition",
            scope_key_prefix="sofascore-xg:",
            stale_after_seconds=30 * 60,
        )
        job = job_service.find_active_scrape_job(
            job_type="MATCH_XG_REFRESH",
            scope_type="competition",
            scope_key=scope_key,
        )
        if job is not None:
            response = scrape_job_to_dict(job)
            response.update({
                "message": f"Refresh xG Sofascore {league} masih berjalan",
                "league": league,
                "deduplicated": True,
            })
            return response
        if not _sofascore_provider_bulk_lock.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail="Sofascore provider sedang dipakai job lain; coba lagi nanti",
            )
        try:
            job = job_service.create_scrape_job(
                job_type="MATCH_XG_REFRESH",
                scope_type="competition",
                scope_key=scope_key,
                payload={
                    "provider": "sofascore",
                    "league": league,
                    "limit": 15,
                    "lookback_days": 30,
                },
                total_items=1,
                start_immediately=True,
                worker_id=f"fastapi-background:{os.getpid()}",
            )
        except Exception:
            _sofascore_provider_bulk_lock.release()
            raise
    job_id = job.id

    def _run_xg_refresh_guarded():
        worker_db = None
        try:
            worker_db = SessionLocal()
            worker_jobs = ScrapeJobService(worker_db)
            _run_xg_refresh_core(league, job_id, worker_db, worker_jobs, mark_final=True)
        finally:
            if worker_db is not None:
                worker_db.close()
            _sofascore_provider_bulk_lock.release()

    try:
        background_tasks.add_task(_run_xg_refresh_guarded)
    except Exception as exc:
        _sofascore_provider_bulk_lock.release()
        job_service.mark_scrape_job_failed(
            job_id,
            error_summary=f"background dispatch failed: {exc}",
        )
        raise HTTPException(
            status_code=500,
            detail="Sofascore xG background job could not be dispatched",
        ) from exc
    response = scrape_job_to_dict(job)
    response.update({
        "message": f"Refresh xG Sofascore {league} dimulai",
        "league": league,
    })
    return response


def _queue_tier_xg_refresh(
    background_tasks: BackgroundTasks,
    tiers: str,
    db: Session,
    *,
    include_tsdl: bool,
) -> dict:
    """Queue sequential xG refresh for selected tiers.

    One background job processes each league one at a time, releasing the
    global Sofascore provider lock between leagues so other work can run.

    ``include_tsdl=True`` menambahkan langkah fallback TSDL per liga. TSDL hanya
    mengisi tim yang belum punya xG (policy Tier B menaruh Sofascore di atas
    TSDL) dan dijalankan terlepas dari hasil Sofascore — supaya challenge
    provider tidak mematikan sumber murah yang andal.

    Query params:
        tiers: comma-separated tier letters, e.g. "B" or "B,C".
    """
    tier_parts = [t.strip().upper() for t in tiers.split(",") if t.strip().upper() in ("B", "C")]
    if not tier_parts:
        raise HTTPException(status_code=400, detail="tiers harus 'B' dan/atau 'C'")

    league_sets = []
    for tier in tier_parts:
        league_sets.extend(_tier_league_list(tier))
    known_leagues = sorted(set(league_sets))
    if not known_leagues:
        raise HTTPException(status_code=404, detail="Tidak ada liga Tier B/C")

    scope_key = "sofascore-xg:all"
    job_service = ScrapeJobService(db)
    with _sofascore_tier_job_lock:
        job_service.fail_stale_scrape_jobs(
            job_type="MATCH_XG_REFRESH",
            scope_type="competition",
            scope_key_prefix="sofascore-xg:",
            stale_after_seconds=30 * 60,
        )
        job = job_service.find_active_scrape_job(
            job_type="MATCH_XG_REFRESH",
            scope_type="competition",
            scope_key=scope_key,
        )
        if job is not None:
            response = scrape_job_to_dict(job)
            response.update({
                "message": "Refresh xG semua liga masih berjalan",
                "deduplicated": True,
            })
            return response
        job = job_service.create_scrape_job(
            job_type="MATCH_XG_REFRESH",
            scope_type="competition",
            scope_key=scope_key,
            payload={
                "provider": "sofascore",
                "leagues": known_leagues,
                "limit": 15,
                "lookback_days": 30,
                "include_tsdl": include_tsdl,
            },
            total_items=len(known_leagues),
            start_immediately=True,
            worker_id=f"fastapi-background:{os.getpid()}",
        )
    job_id = job.id

    def _run_xg_all_refresh():
        worker_db = None
        results: list[dict] = []
        try:
            worker_db = SessionLocal()
            worker_jobs = ScrapeJobService(worker_db)
            current = worker_jobs.get_scrape_job(job_id)
            if current is None or current.status == "CANCELLED":
                return
            for league in known_leagues:
                status = "lock_timeout"
                acquired = _sofascore_provider_bulk_lock.acquire(blocking=True, timeout=60)
                if not acquired:
                    logger.warning("[SofaXG-All] lock timeout untuk %s", league)
                    worker_jobs.update_scrape_job_progress(
                        job_id,
                        processed_delta=1,
                        skipped_delta=1,
                        error_summary="lock timeout",
                    )
                else:
                    try:
                        res = _run_xg_refresh_core(
                            league, job_id, worker_db, worker_jobs, mark_final=False
                        )
                        status = str(res.get("status"))
                    finally:
                        _sofascore_provider_bulk_lock.release()
                entry: dict = {"league": league, "status": status}
                # TSDL dijalankan terlepas dari hasil Sofascore: sumber murah ini
                # tak boleh mati hanya karena Sofascore kena challenge.
                if include_tsdl:
                    try:
                        entry["tsdl"] = _tsdl_xg_gap_fill(worker_db, league)
                    except Exception as exc:
                        logger.warning("[SofaXG-All] TSDL gap-fill gagal %s: %s", league, exc)
                        entry["tsdl"] = {"error": f"{type(exc).__name__}: {exc}"}
                results.append(entry)
                # Jeda antar-liga agar tidak membanjiri provider
                time.sleep(2)

            statuses = [r["status"] for r in results]
            success_count = statuses.count("success")
            deferred_count = statuses.count("deferred")
            failed_count = statuses.count("failed")
            result = {"leagues": results}
            if failed_count == 0 and deferred_count == 0:
                worker_jobs.mark_scrape_job_success(job_id, result=result)
            elif success_count > 0:
                worker_jobs.mark_scrape_job_partial(job_id, result=result)
            else:
                worker_jobs.mark_scrape_job_failed(job_id, error_summary="Semua liga gagal/deferred", result=result)
        except Exception as exc:
            logger.exception("[SofaXG-All] Failed: %s", exc)
            if worker_db is not None:
                worker_jobs = ScrapeJobService(worker_db)
                worker_jobs.mark_scrape_job_failed(
                    job_id,
                    error_summary=f"{type(exc).__name__}: {exc}",
                )
        finally:
            if worker_db is not None:
                worker_db.close()

    try:
        background_tasks.add_task(_run_xg_all_refresh)
    except Exception as exc:
        job_service.mark_scrape_job_failed(
            job_id,
            error_summary=f"background dispatch failed: {exc}",
        )
        raise HTTPException(
            status_code=500,
            detail="Sofascore xG batch background job could not be dispatched",
        ) from exc
    response = scrape_job_to_dict(job)
    label = "Sofascore + TSDL" if include_tsdl else "Sofascore"
    response.update({
        "message": f"Refresh xG {len(known_leagues)} liga ({label}) dimulai",
        "league_count": len(known_leagues),
        "include_tsdl": include_tsdl,
    })
    return response


@router.post("/scrape/xg-all")
def trigger_tier_xg_refresh_all(
    background_tasks: BackgroundTasks,
    tiers: str = "B",
    db: Session = Depends(get_db),
):
    """Refresh xG Tier B/C dalam SATU proses.

    Sofascore match-xG (primer, bounded 15 laga/30 hari) lalu fallback TSDL
    (hanya mengisi tim yang belum punya xG).
    """
    return _queue_tier_xg_refresh(background_tasks, tiers, db, include_tsdl=True)


@router.post("/scrape/sofascore/xg-all")
def trigger_sofascore_xg_all_refresh(
    background_tasks: BackgroundTasks,
    tiers: str = "B,C",
    db: Session = Depends(get_db),
):
    """Queue sequential SofaScore match-xG refresh for selected tiers.

    Query params:
        tiers: comma-separated tier letters, e.g. "B" or "B,C". Default "B,C".
    """
    return _queue_tier_xg_refresh(background_tasks, tiers, db, include_tsdl=False)


@router.get("/tiers/{tier}/coverage")
def get_tier_coverage(tier: str, db: Session = Depends(get_db)):
    """Evaluasi coverage data per liga untuk satu tier, data-driven dari DB.

    Tier A melaporkan registry, snapshot WhoScored, identitas, dan xG/xGA.
    Tier B/C melaporkan readiness season, identitas, roster, xG, dan match
    context secara terpisah tanpa fallback diam-diam ke musim lama.
    """
    if (tier or "").upper() == "A":
        from backend.services.tier_a_coverage_service import build_tier_a_coverage

        return build_tier_a_coverage(db)
    requested_tier = (tier or "").upper()
    _tier_league_list(requested_tier)  # preserve the route's existing 400 contract
    from backend.services.tier_bc_coverage_service import build_tier_coverage

    return build_tier_coverage(db, requested_tier)


@router.post("/scrape/sofascore/stats-all/{tier}")
def trigger_sofascore_stats_all_tier(
    tier: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Bulk scrape Sofascore team stats untuk SEMUA liga satu tier (B/C, background).

    Satu curl_cffi session di-share antar liga (throttle global sofascore_http).
    Guard per-liga; SofascoreChallengeError → ABORT sisa batch (IP ke-flag,
    lanjut menghajar cuma memperparah flag).
    """
    _leagues = _tier_league_list(tier)   # validasi tier di helper
    _tier = tier.upper()
    _tag = f"Tier{_tier}/Bulk"
    _scope_key = f"sofascore-tier-{_tier.lower()}"
    job_service = ScrapeJobService(db)
    with _sofascore_tier_job_lock:
        recovered = job_service.fail_stale_scrape_jobs(
            job_type="TEAM_STATS",
            scope_type="all",
            scope_key_prefix="sofascore-tier-",
            stale_after_seconds=2 * 60 * 60,
        )
        if recovered:
            logger.warning(
                "%s recovered %d stale Sofascore provider lease(s)",
                _tag,
                recovered,
            )
        job = job_service.find_active_scrape_job(
            job_type="TEAM_STATS",
            scope_type="all",
            scope_key=_scope_key,
        )
        if job is None:
            if not _sofascore_provider_bulk_lock.acquire(blocking=False):
                raise HTTPException(
                    status_code=409,
                    detail="Sofascore stats batch lain masih berjalan",
                )
            try:
                job = job_service.create_scrape_job(
                    job_type="TEAM_STATS",
                    scope_type="all",
                    scope_key=_scope_key,
                    payload={
                        "provider": "sofascore",
                        "executor": "fastapi_background",
                        "tier": _tier,
                        "leagues": _leagues,
                    },
                    # Bulk ini hanya memuat statistik musiman tim. Match-level
                    # xG berjalan sebagai job per-liga terpisah agar challenge
                    # provider tidak menahan atau menurunkan hasil roster ini.
                    total_items=len(_leagues),
                    start_immediately=True,
                    worker_id=f"fastapi-background:{os.getpid()}",
                )
            except IntegrityError:
                # Partial unique index menjadi arbiter lintas proses. Worker
                # lain mungkin menang setelah find_active di atas.
                _sofascore_provider_bulk_lock.release()
                db.rollback()
                job = job_service.find_active_scrape_job(
                    job_type="TEAM_STATS",
                    scope_type="all",
                    scope_key=_scope_key,
                )
                if job is None:
                    raise HTTPException(
                        status_code=409,
                        detail="Sofascore Tier B/C batch lain masih berjalan",
                    )
                response = scrape_job_to_dict(job)
                response.update({
                    "message": f"Bulk Sofascore Tier {_tier} masih berjalan",
                    "job_id": job.id,
                    "tier": _tier,
                    "leagues": len(_leagues),
                    "deduplicated": True,
                })
                return response
            except Exception:
                _sofascore_provider_bulk_lock.release()
                raise
        else:
            response = scrape_job_to_dict(job)
            response.update({
                "message": f"Bulk Sofascore Tier {_tier} masih berjalan",
                "job_id": job.id,
                "tier": _tier,
                "leagues": len(_leagues),
                "deduplicated": True,
            })
            return response
    job_id = job.id

    def _run_bulk():
        from backend.scraper.sofascore_http import (
            make_session,
            SofascoreChallengeError,
            inter_league_pause,
        )

        job_db = None
        job_service = None
        session = None
        ok: list[str] = []
        failed: dict[str, str] = {}
        partial_team_stats: dict[str, dict] = {}
        stale_leagues: dict[str, dict] = {}
        unresolved_absent_leagues: dict[str, list[str]] = {}
        ingestion_runs: dict[str, str] = {}
        processed_work = 0
        total_work = len(_leagues)
        challenge_aborted = False

        def _progress_result(current_league: str, phase: str) -> dict:
            return {
                "current_league": current_league,
                "phase": phase,
                "successful_leagues": ok,
                "partial_team_stats": partial_team_stats,
                "stale_leagues": stale_leagues,
                "unresolved_absent_leagues": unresolved_absent_leagues,
                "ingestion_runs": ingestion_runs,
                "failed": failed,
            }

        def _cancelled() -> bool:
            if job_db is None or job_service is None:
                return False
            job_db.expire_all()
            current = job_service.get_scrape_job(job_id)
            return current is None or current.status == "CANCELLED"

        def _skip_remaining_work(reason: str) -> None:
            nonlocal processed_work
            remaining = max(total_work - processed_work, 0)
            if not remaining or job_service is None:
                return
            current = job_service.update_scrape_job_progress(
                job_id,
                processed_delta=remaining,
                skipped_delta=remaining,
                result={
                    **_progress_result("", "aborted"),
                    "abort_reason": reason,
                },
                error_summary=reason,
            )
            if current.status == "RUNNING":
                processed_work += remaining

        try:
            job_db = SessionLocal()
            job_service = ScrapeJobService(job_db)
            if _cancelled():
                return
            session = make_session()

            for lg in _leagues:
                if _cancelled():
                    return
                try:
                    save_summary = _save_sofascore_team_stats(
                        lg,
                        session,
                        scrape_job_id=job_id,
                    )
                    expected = int((save_summary or {}).get("expected_teams") or 0)
                    fetched = int((save_summary or {}).get("fetched_teams") or expected)
                    saved = int((save_summary or {}).get("saved_teams") or fetched)
                    reported_snapshot_count = (save_summary or {}).get("snapshot_count")
                    snapshot_count = int(
                        saved if reported_snapshot_count is None else reported_snapshot_count
                    )
                    absent = int((save_summary or {}).get("absent_teams") or 0)
                    absent_names = list(
                        (save_summary or {}).get("absent_team_names") or []
                    )
                    verified_nonparticipant = int(
                        (save_summary or {}).get("verified_nonparticipant_teams") or 0
                    )
                    # Peserta yang belum memainkan satu laga pun tidak bisa
                    # punya statistik musim — itu sampel nol, bukan lubang
                    # coverage. Dihitung terpisah dari non-peserta supaya
                    # laporannya tetap membedakan "tak ikut" dari "belum main".
                    verified_zero_played = int(
                        (save_summary or {}).get("verified_zero_played_teams") or 0
                    )
                    verified_zero_played_names = list(
                        (save_summary or {}).get("verified_zero_played_team_names") or []
                    )
                    unresolved_absent = int(
                        (save_summary or {}).get("unresolved_absent_teams")
                        if (save_summary or {}).get("unresolved_absent_teams") is not None
                        else absent
                    )
                    unresolved_names = list(
                        (save_summary or {}).get("unresolved_absent_team_names")
                        or (absent_names if unresolved_absent else [])
                    )
                    accountable = max(
                        expected - verified_nonparticipant - verified_zero_played, 0
                    )
                    target_season = (save_summary or {}).get("target_season")
                    provider_season = (save_summary or {}).get("provider_season")
                    season_stale = bool(
                        target_season
                        and provider_season
                        and target_season != provider_season
                    )
                    ingestion_run_id = (save_summary or {}).get("ingestion_run_id")
                    if ingestion_run_id:
                        ingestion_runs[lg] = str(ingestion_run_id)
                    if unresolved_absent:
                        unresolved_absent_leagues[lg] = unresolved_names
                    # Sebab kegagalan HARUS ikut terlaporkan, bukan cuma
                    # jumlahnya: "provider tak punya data" (aksi: tak ada) dan
                    # "transport gagal" (aksi: cek IP/jaringan) menuntut respons
                    # BERBEDA. Turunan `accountable - fetched` dipakai hanya bila
                    # produsen summary lama tak mengirim kunci ini.
                    _rep_unavail = (save_summary or {}).get("unavailable_teams")
                    unavailable = (
                        int(_rep_unavail) if _rep_unavail is not None
                        else max(accountable - fetched, 0)
                    )
                    incomplete = (
                        unresolved_absent > 0
                        or unavailable > 0
                        or (
                            accountable > 0
                            and (
                                fetched < accountable
                                or saved < fetched
                                or snapshot_count < saved
                            )
                        )
                    )
                    if verified_nonparticipant:
                        logger.info(
                            "%s %s: %d roster entry independently verified as "
                            "non-participant",
                            _tag, lg, verified_nonparticipant,
                        )
                    if verified_zero_played:
                        logger.info(
                            "%s %s: %d peserta belum memainkan satu laga pun "
                            "(sampel nol, bukan lubang coverage): %s",
                            _tag, lg, verified_zero_played,
                            verified_zero_played_names,
                        )
                    if season_stale:
                        stale_leagues[lg] = {
                            **(save_summary or {}),
                            "error": (
                                f"provider season stale: provider={provider_season}, "
                                f"target={target_season}"
                            ),
                        }
                        progress = job_service.update_scrape_job_progress(
                            job_id,
                            processed_delta=1,
                            skipped_delta=1,
                            result=_progress_result(lg, "team_stats_stale"),
                            error_summary=stale_leagues[lg]["error"],
                        )
                        logger.warning("%s stale %s: %s", _tag, lg, stale_leagues[lg]["error"])
                    elif incomplete:
                        partial_team_stats[lg] = {
                            **save_summary,
                            "error": (
                                f"incomplete team coverage: fetched={fetched}/"
                                f"accountable={accountable} (roster={expected}, "
                                f"verified_nonparticipant={verified_nonparticipant}, "
                                f"verified_zero_played={verified_zero_played}, "
                                f"unresolved_absent={unresolved_absent}, "
                                f"unavailable={unavailable}), saved={saved}, "
                                f"snapshots={snapshot_count}"
                            ),
                        }
                        progress = job_service.update_scrape_job_progress(
                            job_id,
                            processed_delta=1,
                            failed_delta=1,
                            result=_progress_result(lg, "team_stats"),
                            error_summary=partial_team_stats[lg]["error"],
                        )
                        logger.warning(
                            "%s partial %s: fetched=%d/%d accountable=%d "
                            "verified_nonparticipant=%d unresolved_absent=%d "
                            "unavailable=%d saved=%d snapshots=%d",
                            _tag, lg, fetched, expected, accountable,
                            verified_nonparticipant, unresolved_absent,
                            unavailable, saved, snapshot_count,
                        )
                    else:
                        ok.append(lg)
                        progress = job_service.update_scrape_job_progress(
                            job_id,
                            processed_delta=1,
                            success_delta=1,
                            result=_progress_result(lg, "team_stats"),
                        )
                        logger.info(f"{_tag} OK {lg}")
                    if progress.status != "RUNNING":
                        return
                    processed_work += 1
                except SofascoreChallengeError as exc:
                    failed[lg] = f"CHALLENGE: {exc}"
                    progress = job_service.update_scrape_job_progress(
                        job_id,
                        processed_delta=1,
                        failed_delta=1,
                        result=_progress_result(lg, "team_stats"),
                        error_summary=failed[lg],
                    )
                    if progress.status != "RUNNING":
                        return
                    processed_work += 1
                    challenge_aborted = True
                    logger.error(
                        f"{_tag} gagal {lg}: Sofascore challenge; abort seluruh request lanjutan"
                    )
                    break
                except Exception as exc:
                    failed[lg] = f"{type(exc).__name__}: {exc}"
                    progress = job_service.update_scrape_job_progress(
                        job_id,
                        processed_delta=1,
                        failed_delta=1,
                        result=_progress_result(lg, "team_stats"),
                        error_summary=failed[lg],
                    )
                    if progress.status != "RUNNING":
                        return
                    processed_work += 1
                    logger.warning(f"{_tag} gagal {lg}: {type(exc).__name__}: {exc}")
                # Jeda antar-liga (kecuali saat abort challenge / job selesai) —
                # tempo konstan lintas puluhan liga itu pola yang mudah di-flag.
                inter_league_pause()

            if challenge_aborted:
                _skip_remaining_work("Sofascore challenge; remaining requests skipped")

            if _cancelled():
                return
            result = {
                "successful_leagues": ok,
                "partial_team_stats": partial_team_stats,
                "stale_leagues": stale_leagues,
                "unresolved_absent_leagues": unresolved_absent_leagues,
                "ingestion_runs": ingestion_runs,
                "failed": failed,
                "challenge_aborted": challenge_aborted,
            }
            errors = {
                **failed,
                **{
                    f"team_stats:{league}": detail["error"]
                    for league, detail in partial_team_stats.items()
                },
                **{
                    f"team_stats:{league}": detail["error"]
                    for league, detail in stale_leagues.items()
                },
            }
            error_summary = "; ".join(
                f"{league}: {error}" for league, error in errors.items()
            )
            has_team_data = bool(ok or partial_team_stats or stale_leagues)
            if errors and not has_team_data:
                job_service.mark_scrape_job_failed(
                    job_id,
                    result=result,
                    error_summary=error_summary,
                )
            elif errors:
                job_service.mark_scrape_job_partial(
                    job_id,
                    result=result,
                    error_summary=error_summary,
                )
            else:
                job_service.mark_scrape_job_success(job_id, result=result)
        except Exception as exc:
            logger.exception(f"{_tag} fatal error: {exc}")
            if job_service is not None:
                try:
                    fatal_result = {
                        "successful_leagues": ok,
                        "partial_team_stats": partial_team_stats,
                        "stale_leagues": stale_leagues,
                        "unresolved_absent_leagues": unresolved_absent_leagues,
                        "ingestion_runs": ingestion_runs,
                        "failed": failed,
                        "challenge_aborted": challenge_aborted,
                        "fatal_error": f"{type(exc).__name__}: {exc}",
                    }
                    if ok or partial_team_stats or stale_leagues:
                        job_service.mark_scrape_job_partial(
                            job_id,
                            error_summary=str(exc),
                            result=fatal_result,
                        )
                    else:
                        job_service.mark_scrape_job_failed(
                            job_id,
                            error_summary=str(exc),
                            result=fatal_result,
                        )
                except Exception:
                    logger.exception(f"{_tag} tidak dapat menandai job {job_id} terminal")
            else:
                # Session worker gagal dibuka; gunakan session terpisah agar job
                # tidak tertahan RUNNING selama proses API masih hidup.
                try:
                    recovery_db = SessionLocal()
                    try:
                        ScrapeJobService(recovery_db).mark_scrape_job_failed(
                            job_id,
                            error_summary=f"worker initialization failed: {exc}",
                        )
                    finally:
                        recovery_db.close()
                except Exception:
                    logger.exception(f"{_tag} recovery job {job_id} juga gagal")
        finally:
            try:
                if session is not None:
                    session.close()
            except Exception:
                pass
            if job_db is not None:
                job_db.close()

    def _run_bulk_guarded():
        try:
            _run_bulk()
        finally:
            _sofascore_provider_bulk_lock.release()

    try:
        background_tasks.add_task(_run_bulk_guarded)
    except Exception as exc:
        _sofascore_provider_bulk_lock.release()
        job_service.mark_scrape_job_failed(
            job_id,
            error_summary=f"background dispatch failed: {exc}",
        )
        raise HTTPException(
            status_code=500,
            detail="Sofascore background job could not be dispatched",
        ) from exc
    response = scrape_job_to_dict(job)
    response.update({
        "message": f"Bulk Sofascore team stats {len(_leagues)} liga Tier {_tier} dimulai",
        "job_id": job_id,
        "tier": _tier,
        "leagues": len(_leagues),
        "deduplicated": False,
    })
    return response


@router.post("/scrape/sofascore/full/{league}")
def trigger_sofascore_full_flow(
    league: str,
    background_tasks: BackgroundTasks,
    season: str | None = None,
):
    """Scrape ALL Sofascore data untuk satu liga: team stats, lineups, match stats, H2H.

    Phases:
    1. Team stats (season-level: possession, shots, rating)
    2. Lineups (per match, Sofascore primary + FotMob fallback)
    3. Match stats (finished matches: possession, shots, corners, cards)
    4. H2H (recent head-to-head records)

    Runs as background task. Returns immediately with task status.
    """
    from backend.scraper.sofascore import LEAGUES as SOFASCORE_LEAGUES

    if league not in SOFASCORE_LEAGUES:
        raise HTTPException(
            status_code=400,
            detail=f"League '{league}' tidak tersedia di Sofascore. Pilihan: {list(SOFASCORE_LEAGUES.keys())}",
        )

    background_tasks.add_task(_run_sofascore_full_flow, league, season)
    return {
        "message": f"Sofascore full flow (team stats + lineups + match stats + H2H) untuk {league} dimulai",
        "league": league,
        "season": season,
    }


def _run_sofascore_full_flow(league: str, season: str | None):
    """Internal: run full Sofascore flow, log results."""
    from backend.scraper.sofascore_unified import scrape_sofascore_full_flow

    logger.info(f"[API] Starting full Sofascore flow for {league} season {season}")
    try:
        results = scrape_sofascore_full_flow(league, season)
        logger.info(f"[API] Full flow completed: {results}")
        # Hook: Phase 3 full-flow menambah MatchStatistics → langsung refresh
        # venue-xG agregat liga ini (input λ; dulu manual via compute-xg-all).
        try:
            _db = SessionLocal()
            try:
                _n = _compute_venue_xg_from_stats(league, _db)
                logger.info(f"[API] Full flow venue-xG recompute {league}: {_n} tim ter-update")
            finally:
                _db.close()
        except Exception as e:
            logger.warning(f"[API] Full flow venue-xG recompute gagal ({league}): {e}")
    except Exception as e:
        logger.error(f"[API] Full flow failed: {e}", exc_info=True)


def _leagues_for_tier(tier: str) -> list[str]:
    """Daftar liga untuk satu tier ('A'|'B'|'C'). 400 bila tier tak dikenal."""
    token = (tier or "").strip().upper()
    if token == "A":
        return list(TIER_A_LEAGUES)
    if token in ("B", "C"):
        return _tier_league_list(token)
    raise HTTPException(status_code=400, detail="tier harus 'A', 'B', atau 'C'")


def _select_xg_recompute_leagues(
    available: list[str],
    *,
    leagues: str | None = None,
    tier: str | None = None,
) -> tuple[list[str], list[str], str]:
    """Pilih liga mana yang di-recompute; `leagues`/`tier` mempersempit cakupan.

    Mengembalikan `(selected, unknown, scope)`.
      - `unknown` = liga yang diminta tapi TIDAK punya MatchStatistics ber-xG di DB
        (dilaporkan apa adanya, bukan error — datanya memang belum ada).
      - `scope` = "leagues" | "tier:A" | "all".
    """
    requested: list[str] | None = None
    scope = "all"
    if leagues:
        requested = [item.strip() for item in leagues.split(",") if item.strip()]
        scope = "leagues"
    if tier:
        tier_leagues = _leagues_for_tier(tier)
        # Tier dan daftar liga boleh dipakai bersamaan: irisan keduanya.
        requested = (
            tier_leagues if requested is None
            else [name for name in requested if name in set(tier_leagues)]
        )
        scope = f"tier:{(tier or '').strip().upper()}"
    if requested is None:
        return sorted(available), [], scope
    known = set(available)
    selected = sorted(name for name in set(requested) if name in known)
    unknown = sorted(name for name in set(requested) if name not in known)
    return selected, unknown, scope


@router.post("/scrape/sofascore/compute-xg-all")
def compute_xg_all_leagues(
    db: Session = Depends(get_db),
    season: str | None = None,
    leagues: str | None = None,
    tier: str | None = None,
):
    """
    Aggregate xG venue split + var_goals dari MatchStatistics → TeamStats.
    Tidak scrape apapun — hanya recompute dari data yang sudah ada.

    Default (tanpa filter) menyapu SEMUA liga yang punya MatchStatistics ber-xG —
    puluhan liga sekaligus. Untuk pemakaian rutin, batasi cakupannya:
      - `leagues`: nama liga dipisah koma, mis. `?leagues=Championship,Serie A`
      - `tier`: "A" | "B" | "C", mis. `?tier=A` (dipakai untuk mengisi var_goals
        Tier A yang tidak punya alur batch sendiri)

    season: window musim (mis. "2025-2026"). None = musim berjalan per liga.
    """
    available = [
        row[0] for row in
        db.query(Match.league)
        .join(MatchStatistics, Match.id == MatchStatistics.match_id)
        .filter(MatchStatistics.home_xg.isnot(None))
        .distinct()
        .all()
    ]
    selected, unknown, scope = _select_xg_recompute_leagues(
        available, leagues=leagues, tier=tier
    )
    if not selected:
        return {
            "message": "Tidak ada liga yang cocok untuk di-recompute",
            "leagues": [], "teams_updated": 0,
            "unknown_leagues": unknown, "scope": scope,
        }

    total = 0
    results = {}
    for league in selected:
        n = _compute_venue_xg_from_stats(league, db, season=season)
        results[league] = n
        total += n
        logger.info(f"[ComputeXG] {league}: {n} teams updated")

    return {
        "leagues_processed": len(selected),
        "teams_updated": total,
        "detail": results,
        "season": season,
        "scope": scope,
        "unknown_leagues": unknown,
    }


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
        "home_bench":     _json.loads(lineup.home_bench     or "[]"),
        "away_bench":     _json.loads(lineup.away_bench     or "[]"),
        "home_form":      _json.loads(lineup.home_form) if lineup.home_form else None,
        "away_form":      _json.loads(lineup.away_form) if lineup.away_form else None,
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
        _m = db.query(Match).filter(Match.id == match_id).first()
        # nama tim Match kita → scrape_h2h flip record/form bila orientasi event terbalik (audit #5)
        h2h = scrape_h2h(event_id,
                         home_team=_m.home_team if _m else None,
                         away_team=_m.away_team if _m else None)
        events_count = len(h2h.get("events", []))
        home_form_count = len(h2h.get("home_form", []))
        away_form_count = len(h2h.get("away_form", []))
        logger.info(f"[H2H] Hasil: {h2h.get('home_wins')}W-{h2h.get('draws')}D-{h2h.get('away_wins')}L, events={events_count}, home_form={home_form_count}, away_form={away_form_count}")

        # Fallback FotMob: Sofascore h2h kosong (ke-flag) → pakai teamForm FotMob
        if _m and not h2h.get("home_form") and not h2h.get("events"):
            logger.info(f"[H2H] Sofascore kosong → fallback FotMob teamForm...")
            try:
                from backend.scraper.fotmob_match import scrape_match_by_teams
                fm = scrape_match_by_teams(_m.home_team, _m.away_team, _m.match_date)
                fm_h2h = (fm or {}).get("h2h") or {}
                if fm_h2h.get("home_form") or fm_h2h.get("away_form"):
                    h2h = fm_h2h
                    logger.info(f"[H2H] FotMob form: home {len(fm_h2h.get('home_form',[]))} / away {len(fm_h2h.get('away_form',[]))}")
            except Exception as e:
                logger.warning(f"[H2H] FotMob fallback gagal: {e}")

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
            # Sofascore gagal/ke-flag → FotMob fallback LANGSUNG (resolve sendiri via
            # HTTP search, tak butuh event_id Sofascore). Isi lineup + H2H form.
            logger.warning(f"[Sofascore] Event ID tak ditemukan (flag?) → coba FotMob fallback...")
            try:
                from backend.scraper.fotmob_match import scrape_match_by_teams
                fm = scrape_match_by_teams(match.home_team, match.away_team, match.match_date)
                fm_lu = (fm or {}).get("lineups") or {}
                fb_h, fb_a = fm_lu.get("home") or {}, fm_lu.get("away") or {}
                fm_h2h = (fm or {}).get("h2h") or {}
                if fb_h.get("starting") or fb_a.get("starting") or fm_h2h.get("home_form"):
                    lu = db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()
                    if not lu:
                        lu = MatchLineup(match_id=match_id); db.add(lu)
                    if fb_h.get("starting"):
                        lu.home_formation = fb_h.get("formation")
                        lu.home_starting = _json.dumps(fb_h["starting"], ensure_ascii=False)
                        lu.home_bench = _json.dumps(fb_h.get("bench", []), ensure_ascii=False)
                        lu.home_missing = _json.dumps(fb_h.get("missing", []), ensure_ascii=False)
                    if fb_a.get("starting"):
                        lu.away_formation = fb_a.get("formation")
                        lu.away_starting = _json.dumps(fb_a["starting"], ensure_ascii=False)
                        lu.away_bench = _json.dumps(fb_a.get("bench", []), ensure_ascii=False)
                        lu.away_missing = _json.dumps(fb_a.get("missing", []), ensure_ascii=False)
                    if fm_h2h.get("home_form") or fm_h2h.get("away_form"):
                        lu.h2h_data = _json.dumps(fm_h2h, ensure_ascii=False)
                        if fm_h2h.get("home_form"):
                            lu.home_form = _json.dumps(fm_h2h["home_form"], ensure_ascii=False)
                        if fm_h2h.get("away_form"):
                            lu.away_form = _json.dumps(fm_h2h["away_form"], ensure_ascii=False)
                        _save_h2h_to_headtohead(fm_h2h, db)
                    lu.scraped_at = datetime.utcnow()
                    db.commit()
                    logger.info(
                        f"[FotMob] Fallback saved ({fm.get('lineup_type','?')}): "
                        f"{match.home_team} [{lu.home_formation}] XI {len(fb_h.get('starting',[]))} | "
                        f"{match.away_team} [{lu.away_formation}] XI {len(fb_a.get('starting',[]))} | "
                        f"form {len(fm_h2h.get('home_form',[]))}/{len(fm_h2h.get('away_form',[]))}"
                    )
                else:
                    logger.info(f"[FotMob] Tidak ada lineup/form di FotMob untuk match {match_id}")
            except Exception as e:
                logger.warning(f"[FotMob] Fallback gagal: {e}")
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
        lineup.home_bench     = _json.dumps(home_l.get("bench",    []),  ensure_ascii=False)
        lineup.away_bench     = _json.dumps(away_l.get("bench",    []),  ensure_ascii=False)
        _h2h_d = data.get("h2h", {}) or {}
        if _h2h_d.get("home_form"):
            lineup.home_form  = _json.dumps(_h2h_d.get("home_form"), ensure_ascii=False)
        if _h2h_d.get("away_form"):
            lineup.away_form  = _json.dumps(_h2h_d.get("away_form"), ensure_ascii=False)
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

        # Fallback FotMob: jika Sofascore lineup kosong (ke-flag / terlalu awal).
        # fotmob_match: resolve via HTTP search (no-signing) + scrape __NEXT_DATA__
        # (Playwright). Ganti get_last_lineup lama (pakai /api/matches yang kini 404).
        # Sekalian isi H2H form bila h2h Sofascore juga kosong.
        _h2h_empty = not (data.get("h2h") or {}).get("home_form")
        if not home_l.get("formation") and not away_l.get("formation"):
            logger.info(f"[Sofascore] Lineup kosong → fallback FotMob (resolve + __NEXT_DATA__)...")
            try:
                from backend.scraper.fotmob_match import scrape_match_by_teams
                fm = scrape_match_by_teams(match.home_team, match.away_team, match.match_date)
                fm_lu = (fm or {}).get("lineups") or {}
                fb_home, fb_away = fm_lu.get("home") or {}, fm_lu.get("away") or {}
                if fb_home.get("starting") or fb_away.get("starting"):
                    if fb_home.get("starting"):
                        lineup.home_formation = fb_home.get("formation")
                        lineup.home_starting  = _json.dumps(fb_home["starting"], ensure_ascii=False)
                        lineup.home_bench = _json.dumps(fb_home.get("bench", []), ensure_ascii=False)
                        lineup.home_missing = _json.dumps(fb_home.get("missing", []), ensure_ascii=False)
                    if fb_away.get("starting"):
                        lineup.away_formation = fb_away.get("formation")
                        lineup.away_starting  = _json.dumps(fb_away["starting"], ensure_ascii=False)
                        lineup.away_bench = _json.dumps(fb_away.get("bench", []), ensure_ascii=False)
                        lineup.away_missing = _json.dumps(fb_away.get("missing", []), ensure_ascii=False)
                    # H2H form fallback (FotMob teamForm) bila Sofascore h2h kosong
                    fm_h2h = (fm or {}).get("h2h") or {}
                    if _h2h_empty and (fm_h2h.get("home_form") or fm_h2h.get("away_form")):
                        lineup.h2h_data = _json.dumps(fm_h2h, ensure_ascii=False)
                        if fm_h2h.get("home_form"):
                            lineup.home_form = _json.dumps(fm_h2h["home_form"], ensure_ascii=False)
                        if fm_h2h.get("away_form"):
                            lineup.away_form = _json.dumps(fm_h2h["away_form"], ensure_ascii=False)
                        _save_h2h_to_headtohead(fm_h2h, db)
                        logger.info(f"[FotMob] H2H form fallback: home {len(fm_h2h.get('home_form',[]))} / away {len(fm_h2h.get('away_form',[]))}")
                    db.commit()
                    logger.info(
                        f"[FotMob] Fallback saved ({fm.get('lineup_type','?')}): "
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


from pydantic import BaseModel, ConfigDict, Field

class WhoScoredUrlBody(BaseModel):
    # Field di-rename dari `validate` → `do_validate` karena `validate` menimpa
    # method bawaan BaseModel (Pydantic UserWarning). Alias menjaga JSON key publik
    # tetap "validate"; populate_by_name biar nama field juga diterima.
    model_config = ConfigDict(populate_by_name=True)
    url: str
    do_validate: bool = Field(default=True, alias="validate")


class WhoScoredIdScanLeagueBody(BaseModel):
    provider: str = "whoscored"
    league_key_internal: str
    country: str | None = None
    competition_name: str | None = None
    season: str | None = None
    seed_url: str
    scan_matches: bool = True
    scan_teams: bool = True
    scan_stages: bool = True
    expected_teams: int | None = None


class WhoScoredIdScanBatchBody(BaseModel):
    leagues: list[WhoScoredIdScanLeagueBody]


class TeamStatsScrapeRequest(BaseModel):
    scope_type: str
    scope_key: str | None = None
    competition_type: str | None = None
    mode: str = "missing_only"
    dry_run: bool = False


class FifaRankingScrapeRequest(BaseModel):
    ranking_type: str = "men"
    source: str = "fotmob"
    mode: str = "missing_only"
    dry_run: bool = False


class MatchContextScrapeRequest(BaseModel):
    mode: str = "missing_only"
    dry_run: bool = False
    url: str | None = None


class TierATeamStatsJobRequest(BaseModel):
    league_keys: list[str] | None = None


@router.post("/scrape/whoscored/team-stats/jobs", status_code=202)
def queue_tier_a_team_stats_job(
    body: TierATeamStatsJobRequest,
    db: Session = Depends(get_db),
):
    """Queue one provider-wide, sequential WhoScored Tier A scrape job."""
    from backend.core.tier_a_catalog import TIER_A_LEAGUES

    catalog_keys = [league.league_key for league in TIER_A_LEAGUES]
    requested_keys = body.league_keys
    if requested_keys is not None and not requested_keys:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "EMPTY_TIER_A_LEAGUE_SELECTION",
                "message": "league_keys tidak boleh kosong",
            },
        )

    league_keys = catalog_keys if requested_keys is None else list(dict.fromkeys(requested_keys))
    unknown_keys = [key for key in league_keys if key not in catalog_keys]
    if unknown_keys:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "UNKNOWN_TIER_A_LEAGUE",
                "message": "Ada league key yang tidak terdaftar di katalog Tier A",
                "league_keys": unknown_keys,
            },
        )

    service = ScrapeJobService(db)
    active = service.find_active_scrape_job_by_type(job_type="TIER_A_TEAM_STATS")
    if active is not None:
        payload = scrape_job_to_dict(active)
        payload["deduplicated"] = True
        return payload

    is_all = league_keys == catalog_keys
    scope_type = "all" if is_all or len(league_keys) > 1 else "competition"
    scope_key = (
        "whoscored-tier-a"
        if is_all
        else league_keys[0]
        if len(league_keys) == 1
        else "whoscored-tier-a-subset"
    )
    try:
        job = service.create_scrape_job(
            "TIER_A_TEAM_STATS",
            scope_type,
            scope_key,
            "force_refresh",
            {"provider": "whoscored", "league_keys": league_keys},
            total_items=len(league_keys),
        )
    except IntegrityError:
        # The partial unique index closes the race between concurrent requests.
        db.rollback()
        active = service.find_active_scrape_job_by_type(job_type="TIER_A_TEAM_STATS")
        if active is None:  # pragma: no cover - defensive database inconsistency
            raise
        payload = scrape_job_to_dict(active)
        payload["deduplicated"] = True
        return payload
    enqueue_tier_a_team_stats_job(job.id)
    payload = scrape_job_to_dict(job)
    payload["deduplicated"] = False
    return payload


def _queue_planned_scrape_job(
    db: Session,
    *,
    job_type: str,
    scope_type: str,
    scope_key: str | int | None,
    mode: str,
    plan: dict,
):
    svc = ScrapeJobService(db)
    job = svc.create_scrape_job(
        job_type,
        scope_type,
        scope_key,
        mode,
        {"plan": plan},
        total_items=plan.get("estimated_items", 0),
    )
    return job


@router.post("/scrape/fifa-rankings")
def scrape_fifa_rankings(body: FifaRankingScrapeRequest, db: Session = Depends(get_db)):
    if body.source != "fotmob" or body.ranking_type != "men":
        raise HTTPException(status_code=400, detail="only FotMob men's FIFA ranking is supported")
    if body.mode not in {"missing_only", "force_refresh", "dry_run"}:
        raise HTTPException(status_code=400, detail="unsupported FIFA ranking scrape mode")
    if body.dry_run or body.mode == "dry_run":
        result = scrape_fifa_ranking_men(db, mode=body.mode, dry_run=True)
        return {
            "status": "DRY_RUN",
            "ranking_type": "men",
            "source": "fotmob",
            "estimated_rows": result.get("total_rows", 0),
            "mapped_count": result.get("mapped_count", 0),
            "unmapped_count": result.get("unmapped_count", 0),
            "ambiguous_count": result.get("ambiguous_count", 0),
            "candidate_count": result.get("candidate_count", 0),
        }
    job = ScrapeJobService(db).create_scrape_job(
        "FIFA_RANKING",
        "all",
        "men",
        body.mode,
        {"source": "fotmob", "ranking_type": "men"},
        total_items=1,
    )
    return {"status": "QUEUED", "job_id": job.id, "job_type": "FIFA_RANKING"}


@router.get("/fifa-rankings/men/latest")
def read_latest_fifa_ranking_men(db: Session = Depends(get_db)):
    return get_latest_fifa_ranking_men(db)


@router.get("/fifa-rankings/men/team/{canonical_team_id}")
def read_fifa_ranking_for_team(canonical_team_id: int, db: Session = Depends(get_db)):
    return get_fifa_ranking_for_team(db, canonical_team_id)


@router.get("/fifa-rankings/men/audit")
def read_fifa_ranking_audit(db: Session = Depends(get_db)):
    return audit_fifa_ranking_mapping(db)


@router.post("/scrape/team-stats")
def scrape_team_stats_dashboard(
    body: TeamStatsScrapeRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    planner = ScrapePlannerService(db)
    try:
        plan = planner.build_team_stats_scope_plan(body.scope_type, body.scope_key, body.mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if plan.get("status") != "READY":
        return plan
    if body.dry_run or body.mode == "dry_run":
        return {
            "status": "DRY_RUN",
            "scope_type": body.scope_type,
            "scope_key": body.scope_key,
            "competition_type": body.competition_type,
            "estimated_items": plan.get("estimated_items", 0),
            "items": plan.get("steps", []),
        }
    job = _queue_planned_scrape_job(
        db,
        job_type="TEAM_STATS_SCOPE",
        scope_type=body.scope_type,
        scope_key=body.scope_key,
        mode=body.mode,
        plan={**plan, "competition_type": body.competition_type},
    )
    job_id = job.id

    def _run():
        from backend.tools.scrape_job_worker import run_job
        run_job(job_id)

    background_tasks.add_task(_run)
    return {
        "status": "QUEUED",
        "job_id": job_id,
        "scope_type": body.scope_type,
        "scope_key": body.scope_key,
    }


@router.post("/scrape/match/{match_id}/lineup")
def scrape_match_lineup_job(
    match_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    plan = ScrapePlannerService(db).build_match_lineup_plan(match_id)
    if plan.get("status") != "READY":
        return plan
    job = _queue_planned_scrape_job(
        db,
        job_type="MATCH_LINEUP",
        scope_type="match",
        scope_key=match_id,
        mode="missing_only",
        plan=plan,
    )
    job_id = job.id

    def _run():
        from backend.tools.scrape_job_worker import run_job
        run_job(job_id)

    background_tasks.add_task(_run)
    return {"status": "QUEUED", "job_id": job_id, "match_id": str(match_id)}


@router.post("/scrape/match/{match_id}/player-stats")
def scrape_match_player_stats_job(
    match_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    plan = ScrapePlannerService(db).build_match_player_stats_plan(match_id)
    if plan.get("status") != "READY":
        return plan
    job = _queue_planned_scrape_job(
        db,
        job_type="MATCH_PLAYER_STATS",
        scope_type="match",
        scope_key=match_id,
        mode="missing_only",
        plan=plan,
    )
    job_id = job.id

    def _run():
        from backend.tools.scrape_job_worker import run_job
        run_job(job_id)

    background_tasks.add_task(_run)
    return {"status": "QUEUED", "job_id": job_id, "match_id": str(match_id)}


@router.post("/scrape/match/{match_id}/history-context")
def scrape_match_history_context_job(
    match_id: int,
    background_tasks: BackgroundTasks,
    body: MatchContextScrapeRequest | None = None,
    db: Session = Depends(get_db),
):
    body = body or MatchContextScrapeRequest()
    if body.mode not in {"missing_only", "force_refresh", "dry_run"}:
        raise HTTPException(status_code=400, detail="unsupported match context scrape mode")
    plan = ScrapePlannerService(db).build_match_history_context_plan(match_id, url_override=body.url)
    if body.dry_run or body.mode == "dry_run":
        return {"status": "DRY_RUN", "match_id": str(match_id), "plan": plan}
    if plan.get("status") != "READY":
        return plan
    job = _queue_planned_scrape_job(
        db,
        job_type="MATCH_HISTORY_CONTEXT",
        scope_type="match",
        scope_key=match_id,
        mode=body.mode,
        plan=plan,
    )
    job_id = job.id

    def _run():
        from backend.tools.scrape_job_worker import run_job
        run_job(job_id)

    background_tasks.add_task(_run)
    return {"status": "QUEUED", "job_id": job_id, "match_id": str(match_id), "job_type": "MATCH_HISTORY_CONTEXT"}


@router.post("/scrape/match/{match_id}/manager-context")
def scrape_match_manager_context_job(
    match_id: int,
    background_tasks: BackgroundTasks,
    body: MatchContextScrapeRequest | None = None,
    db: Session = Depends(get_db),
):
    body = body or MatchContextScrapeRequest()
    if body.mode not in {"missing_only", "force_refresh", "dry_run"}:
        raise HTTPException(status_code=400, detail="unsupported match context scrape mode")
    plan = ScrapePlannerService(db).build_match_manager_context_plan(match_id)
    if body.dry_run or body.mode == "dry_run":
        return {"status": "DRY_RUN", "match_id": str(match_id), "plan": plan}
    if plan.get("status") != "READY":
        return plan
    job = _queue_planned_scrape_job(
        db,
        job_type="MATCH_MANAGER_CONTEXT",
        scope_type="match",
        scope_key=match_id,
        mode=body.mode,
        plan=plan,
    )
    job_id = job.id

    def _run():
        from backend.tools.scrape_job_worker import run_job
        run_job(job_id)

    background_tasks.add_task(_run)
    return {"status": "QUEUED", "job_id": job_id, "match_id": str(match_id), "job_type": "MATCH_MANAGER_CONTEXT"}


@router.post("/scrape/match/{match_id}/lineup-and-stats")
def scrape_match_lineup_and_stats_job(
    match_id: int,
    background_tasks: BackgroundTasks,
    mode: str = "force_refresh",
    db: Session = Depends(get_db),
):
    """Refresh lineup + player season stats (FotMob profiles). Default force_refresh."""
    planner = ScrapePlannerService(db)
    lineup_plan = planner.build_match_lineup_plan(match_id)

    def _sofascore_lineup_fallback(plan: dict):
        # Tier B/C: mapping FotMob absen → flow lineup Sofascore per-match
        # (find_and_scrape, tanpa mapping; FotMob fallback by-name di dalamnya).
        # Pola sama fallback /scrape/match/{id}/all.
        if plan.get("status") not in ("TEAM_MAPPING_REQUIRED", "MATCH_PROVIDER_MAPPING_REQUIRED"):
            return None
        match = db.query(Match).filter(Match.id == match_id).first()
        if not match:
            return None
        background_tasks.add_task(_run_sofascore_scrape, match_id)
        logger.info(
            f"[LineupStats/Fallback] match {match_id} ({match.league}): plan "
            f"{plan.get('status')} → flow lineup Sofascore"
        )
        return {
            "status": "QUEUED",
            "mode": "SOFASCORE_FALLBACK",
            "match_id": str(match_id),
            "note": "Mapping provider tak tersedia untuk liga ini — lineup di-scrape via Sofascore",
            "plan_status": plan.get("status"),
            "missing": plan.get("missing", []),
        }

    if lineup_plan.get("status") != "READY":
        fb = _sofascore_lineup_fallback(lineup_plan)
        if fb:
            return fb
        return lineup_plan
    player_plan = planner.build_match_player_stats_plan(match_id)
    if player_plan.get("status") != "READY":
        fb = _sofascore_lineup_fallback(player_plan)
        if fb:
            return fb
        return player_plan

    # Merge steps: lineup first, then player stats (dedup lineup step jika sudah ada)
    steps = lineup_plan.get("steps", [])
    for s in player_plan.get("steps", []):
        if not any(x.get("action") == s.get("action") and x.get("provider") == s.get("provider") for x in steps):
            steps.append(s)

    combined_plan = {**lineup_plan, "steps": steps, "estimated_items": len(steps)}
    job = _queue_planned_scrape_job(
        db,
        job_type="MATCH_LINEUP",
        scope_type="match",
        scope_key=match_id,
        mode=mode,
        plan=combined_plan,
    )
    job_id = job.id

    def _run():
        from backend.tools.scrape_job_worker import run_job
        run_job(job_id)

    background_tasks.add_task(_run)
    return {"status": "QUEUED", "job_id": job_id, "match_id": str(match_id), "mode": mode}


def _autoresolve_fotmob_team_mapping(db: Session, match_id: int, pair: dict | None = None) -> bool:
    """Self-heal `TEAM_MAPPING_REQUIRED`: resolve `fotmob_team_id` per tim lalu
    persist (TeamProviderId AUTO_VERIFIED).

    Tujuan: match-detail TETAP FotMob-only (tak jatuh ke Sofascore) untuk liga yang
    tim-nya belum ter-mapping (mis. Danish Superliga — Sønderjyske tanpa fotmob id).

    DUA jalur, deterministik dulu:
    (1) FIXTURE-PAIR (`matchSuggest`) — payload memuat homeTeamId+awayTeamId+tanggal
        → divalidasi pakai LAWAN + TANGGAL yang kita sudah tahu, bukan sekadar
        kemiripan nama. Juga lolos kasus teamSuggest cuma memunculkan tim wanita
        (BK Häcken: teamSuggest → hanya (W); fixture-pair → 8428 putra).
    (2) NAMA (`teamSuggest`) — fallback bila fixture tak ter-resolve.
    Sisi yang sudah punya baris fotmob dilewati (jangan timpa keputusan manual).
    Return True bila ada mapping baru dipersist."""
    from backend.scraper.fotmob_match import resolve_fotmob_team_id, resolve_fotmob_team_ids_via_fixture
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        return False
    tsvc = TeamIdentityService(db)
    changed = False

    def _has_fotmob(cid) -> bool:
        return db.query(TeamProviderId).filter(
            TeamProviderId.canonical_team_id == int(cid),
            TeamProviderId.provider == "fotmob",
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        ).first() is not None

    # Jalur 1: sekali panggil untuk kedua sisi (hemat + deterministik).
    # `pair` boleh di-inject caller (batch backfill me-resolve paralel di luar,
    # lalu persist lewat fungsi ini agar logika relink/konflik tak terduplikasi).
    if pair is None and any(cid and not _has_fotmob(cid)
           for cid in (match.home_canonical_team_id, match.away_canonical_team_id)):
        try:
            pair = resolve_fotmob_team_ids_via_fixture(
                match.home_team, match.away_team, match.match_date
            )
        except Exception as e:
            logger.warning(f"[scrape-all] resolve team-ids via fixture gagal match={match_id}: {e}")

    for side, cid, tname in (
        ("home", match.home_canonical_team_id, match.home_team),
        ("away", match.away_canonical_team_id, match.away_team),
    ):
        if not cid:
            continue
        existing = db.query(TeamProviderId).filter(
            TeamProviderId.canonical_team_id == int(cid),
            TeamProviderId.provider == "fotmob",
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        ).first()
        if existing:
            continue
        res = None
        if pair:
            res = {
                "team_id": pair["home_team_id"] if side == "home" else pair["away_team_id"],
                "name": tname,
                "league": pair.get("league"),
                "score": 1.0,  # tervalidasi lawan+tanggal, bukan tebak nama
                "via": "fixture_pair",
            }
        else:
            try:
                res = resolve_fotmob_team_id(tname, league_hint=match.league)
            except Exception as e:
                logger.warning(f"[scrape-all] resolve fotmob team-id gagal {side}={tname} match={match_id}: {e}")
                continue
        if not res:
            continue
        # Konflik canonical-duplikat: fotmob id ini bisa sudah ter-mapping ke canonical
        # LAIN (mis. 'Sønderjyske' id-1529 hasil impor FotMob vs 'Sønderjyske Fodbold'
        # id-1655 yang dipakai fixture ESPN). Bila canonical pemegang itu ORPHAN (0
        # match) → relink baris ke canonical kita (merge aman). Bila dia dipakai match
        # → JANGAN curi diam-diam; log + skip (loud-miss, butuh review manual).
        owner = db.query(TeamProviderId).filter(
            TeamProviderId.provider == "fotmob",
            TeamProviderId.provider_team_id == str(res["team_id"]),
        ).first()
        if owner is not None and int(owner.canonical_team_id) != int(cid):
            owner_matches = db.query(Match).filter(
                (Match.home_canonical_team_id == owner.canonical_team_id)
                | (Match.away_canonical_team_id == owner.canonical_team_id)
            ).count()
            if owner_matches > 0:
                logger.warning(
                    f"[scrape-all] fotmob_team_id={res['team_id']} sudah dipakai canonical "
                    f"{owner.canonical_team_id} ({owner_matches} match) — SKIP relink "
                    f"{side}={tname} match={match_id} (butuh review manual)"
                )
                continue
            _old_cid = int(owner.canonical_team_id)
            try:
                owner.canonical_team_id = int(cid)
                owner.provider_team_name = res.get("name") or tname
                owner.status = "AUTO_VERIFIED"
                owner.source = "fotmob_suggest_team_relink"
                db.commit()
                changed = True
                logger.info(f"[scrape-all] relink fotmob_team_id={res['team_id']} dari canonical "
                            f"orphan {_old_cid} → {cid} ({side}={tname}) match={match_id}")
            except Exception as e:
                db.rollback()
                logger.warning(f"[scrape-all] relink fotmob team-id gagal {side}={tname} match={match_id}: {e}")
            continue
        try:
            tsvc.upsert_provider_mapping(
                canonical_team_id=int(cid),
                provider="fotmob",
                provider_team_id=str(res["team_id"]),
                provider_team_name=res.get("name") or tname,
                confidence=float(res.get("score") or 0.9),
                status="AUTO_VERIFIED",
                source=f"fotmob_{res.get('via') or 'suggest_team'}",
            )
            db.commit()
            changed = True
            logger.info(f"[scrape-all] auto-resolved fotmob_team_id={res['team_id']} "
                        f"({side}={tname} → '{res.get('name')}') match={match_id}")
        except Exception as e:
            db.rollback()
            logger.warning(f"[scrape-all] persist fotmob team-id gagal {side}={tname} match={match_id}: {e}")

    # Bonus dari jalur fixture-pair: payload matchSuggest SUDAH memuat id match-nya
    # (fixture yang sama yang dipakai memvalidasi kedua team-id via lawan+tanggal).
    # Persist sekalian — tanpa ini plan tetap MATCH_PROVIDER_MAPPING_REQUIRED dan
    # `_autoresolve_fotmob_match_mapping` harus mengulang pencarian yang sama.
    # `date_ok=False` → fixture yang ketemu antara dua tim ini BUKAN pertandingan yang
    # kita maksud (tanggal beda >2 hari, mis. tanggal DB placeholder). Team-id tetap
    # sahih (leg mana pun sama), tapi match-id JANGAN dipersist — biarkan
    # `_autoresolve_fotmob_match_mapping` yang mencari kandidat dgn tanggal benar.
    if pair and pair.get("match_id") and pair.get("date_ok"):
        from backend.services.match_identity_service import MatchIdentityService
        msvc = MatchIdentityService(db)
        if not msvc.resolve_match_provider_id(match_id, "fotmob"):
            try:
                msvc.upsert_match_provider_id(
                    match_id=match_id,
                    provider="fotmob",
                    provider_match_id=str(pair["match_id"]),
                    provider_match_name=f"{match.home_team} vs {match.away_team}",
                    confidence=float(pair.get("score") or 1.5) / 2.0,
                    status="AUTO_VERIFIED",
                    source="fotmob_fixture_pair",
                )
                db.commit()
                changed = True
                logger.info(f"[scrape-all] auto-resolved fotmob_match_id={pair['match_id']} "
                            f"via fixture-pair match={match_id}")
            except Exception as e:
                db.rollback()
                logger.warning(f"[scrape-all] persist fotmob match-id gagal match={match_id}: {e}")
    return changed


def _autoresolve_fotmob_match_mapping(db: Session, match_id: int) -> str | None:
    """Self-heal `fotmob_match_id`: resolve + persist bila ada kandidat AUTO_VERIFIED
    (exact team-ids + tanggal dekat). Dipakai endpoint scrape-all agar button tak 'diam'
    untuk match yang baru ter-resolve dari placeholder (knockout) — match-provider-id
    dulu tak terbentuk saat tim masih placeholder. Ambiguous candidate TIDAK di-auto-link
    (biarkan user review manual). Return fotmob_match_id baru, atau None bila tak ada/aman."""
    from backend.services.match_identity_service import MatchIdentityService
    svc = MatchIdentityService(db)
    if svc.resolve_match_provider_id(match_id, "fotmob"):
        return None  # sudah ter-resolve
    try:
        cand = svc.best_fotmob_match_candidate(match_id)
    except Exception as e:
        logger.warning(f"[scrape-all] fotmob candidate search gagal match={match_id}: {e}")
        return None
    if not cand or not cand.get("provider_match_id") or str(cand.get("status")) != "AUTO_VERIFIED":
        return None
    try:
        svc.upsert_match_provider_id(
            match_id=match_id,
            provider="fotmob",
            provider_match_id=str(cand["provider_match_id"]),
            provider_match_name=cand.get("provider_match_name"),
            confidence=float(cand.get("confidence") or 0),
            status="AUTO_VERIFIED",
            source=str(cand.get("source") or "fotmob_search"),
        )
        db.commit()
        logger.info(
            f"[scrape-all] auto-resolved fotmob_match_id={cand['provider_match_id']} "
            f"untuk match={match_id} ({cand.get('reason')})"
        )
        return str(cand["provider_match_id"])
    except Exception as e:
        db.rollback()
        logger.warning(f"[scrape-all] auto-resolve fotmob match-id gagal match={match_id}: {e}")
        return None


def _run_match_all_data(job_id: int, match_id: int):
    """Background: build plan → autoresolve FotMob (team-id by-nama + match-id via
    suggest/team-fixtures) → eksekusi graph (run_job) — semua di luar request handler
    agar tombol tak nge-hang. Update job utk polling.

    FOTMOB-ONLY: tak ada fallback Sofascore; mapping gagal = job FAILED bersuara.
    """
    from backend.models.database import SessionLocal
    db = SessionLocal()
    svc = ScrapeJobService(db)
    try:
        planner = ScrapePlannerService(db)
        plan = planner.build_match_all_data_plan(match_id)
        # Self-heal (FotMob-only, tanpa Sofascore): (1) resolve fotmob_team_id per tim
        # by-nama (TEAM_MAPPING_REQUIRED) DULU — discovery match butuh team-id; lalu
        # (2) resolve fotmob_match_id (suggest / team-fixtures) → rebuild.
        if plan.get("status") != "READY":
            _autoresolve_fotmob_team_mapping(db, match_id)
            _autoresolve_fotmob_match_mapping(db, match_id)
            plan = planner.build_match_all_data_plan(match_id)

        if plan.get("status") == "READY":
            # Attach plan ke job (payload) lalu jalankan worker graph — run_job
            # meng-claim QUEUED→RUNNING + eksekusi + finish (SUCCESS/PARTIAL/FAILED).
            job = svc.get_scrape_job(job_id)
            if job:
                job.payload_json = {"plan": plan}
                job.total_items = plan.get("estimated_items", 0)
                db.commit()
            from backend.tools.scrape_job_worker import run_job
            run_job(job_id)
            return

        # FOTMOB-ONLY (keputusan user): TIDAK ada lagi fallback Sofascore untuk
        # match-detail. Bila mapping tetap tak resolve setelah self-heal di atas,
        # job GAGAL dengan alasan eksplisit (loud-miss) — odds 1xBet tetap
        # di-refresh karena jalur odds independen dari Sofascore.
        match = db.query(Match).filter(Match.id == match_id).first()
        svc.mark_scrape_job_running(job_id)
        odds_note = None
        try:
            fetch_and_save_odds(match_id, db)
            odds_note = "odds 1xBet di-refresh"
        except Exception as e:
            odds_note = f"odds refresh gagal: {e}"
            logger.warning(f"[ScrapeAll] odds refresh gagal match {match_id}: {e}")
        logger.warning(
            f"[ScrapeAll] match {match_id} ({getattr(match, 'league', '?')}): plan graph "
            f"{plan.get('status')} missing={plan.get('missing', [])} → FotMob-only, "
            f"TIDAK fallback Sofascore ({odds_note})"
        )
        svc.mark_scrape_job_failed(
            job_id,
            result={**plan, "odds": odds_note, "mode": "FOTMOB_ONLY"},
            error_summary=f"plan {plan.get('status')}: {plan.get('missing', [])} "
                          f"(FotMob-only — tak ada fallback Sofascore)",
        )
    except Exception as e:
        logger.error(f"[ScrapeAll] match {match_id} job {job_id} gagal: {e}")
        try:
            svc.mark_scrape_job_failed(job_id, error_summary=str(e))
        except Exception:
            pass
    finally:
        db.close()


def _scheduled_match_ids_in_window(
    db: Session,
    *,
    day_offset: int = 0,
    hour_from: int | None = None,
    hour_to: int | None = None,
) -> tuple[str, str, list[int]]:
    """Scheduled matches inside ONE WIB calendar day, optionally one hour band.

    Deliberately single-day: `day_offset` shifts which day (0 = today, 1 =
    besok), there is no `days_ahead`.  The original fixed-scope contract existed
    to stop a multi-day dashboard filter from launching an enormous scrape;
    shifting the day and narrowing the hours only ever makes the batch SMALLER,
    so that guard survives intact.

    Still does not inherit the dashboard's league or team-search filters — the
    button's contract stays "every scheduled match in this time window".

    Returns `(date_key, window_key, match_ids)`; `window_key` identifies the hour
    band so a 00–03 batch is not deduplicated against a whole-day batch.
    """
    start = _now_wib().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
        days=day_offset
    )
    end = start + timedelta(days=1)
    query = db.query(Match.id).filter(
        Match.status == "scheduled",
        Match.match_date >= start,
        Match.match_date < end,
    )
    for criterion in _hour_window_criteria(hour_from, hour_to):
        query = query.filter(criterion)

    match_ids = [
        int(row[0])
        for row in query.order_by(Match.match_date.asc(), Match.id.asc()).all()
    ]
    window_key = (
        "all"
        if hour_from is None and hour_to is None
        else f"h{hour_from if hour_from is not None else 0:02d}-{hour_to if hour_to is not None else 24:02d}"
    )
    return start.date().isoformat(), window_key, match_ids


def _run_match_batch_all_data(batch_job_id: int, match_ids: list[int]) -> None:
    """Run today's match-detail scrape sequentially and expose one parent job.

    FotMob match pages can fan out into many player-profile requests, so a batch
    deliberately processes one match at a time.  Each child keeps its normal
    MATCH_ALL_DATA job/result for diagnosis; the parent only aggregates progress.
    """
    from backend.models.database import SessionLocal

    db = SessionLocal()
    service = ScrapeJobService(db)
    results: list[dict] = []
    try:
        parent = service.get_scrape_job(batch_job_id)
        if not parent or parent.status == "CANCELLED":
            return
        service.mark_scrape_job_running(batch_job_id)

        for match_id in match_ids:
            parent = service.get_scrape_job(batch_job_id)
            if not parent or parent.status == "CANCELLED":
                return

            child = service.create_scrape_job(
                "MATCH_ALL_DATA",
                "match",
                match_id,
                "missing_only",
                {"batch_job_id": batch_job_id, "phase": "resolving"},
            )
            _run_match_all_data(child.id, match_id)

            # `_run_match_all_data` uses its own session.  Expire this session
            # before reading the child's final status.
            db.expire_all()
            child = service.get_scrape_job(child.id)
            child_status = child.status if child else "FAILED"
            item = {
                "match_id": str(match_id),
                "job_id": child.id if child else None,
                "status": child_status,
                "error_summary": child.error_summary if child else "child job not found",
            }
            results.append(item)
            failed = child_status in {"FAILED", "CANCELLED"}
            service.update_scrape_job_progress(
                batch_job_id,
                processed_delta=1,
                success_delta=0 if failed else 1,
                failed_delta=1 if failed else 0,
                result={"items": results},
                error_summary=item["error_summary"] if failed else None,
            )

        parent = service.get_scrape_job(batch_job_id)
        if not parent or parent.status == "CANCELLED":
            return
        failed_count = sum(1 for item in results if item["status"] in {"FAILED", "CANCELLED"})
        partial_count = sum(1 for item in results if item["status"] == "PARTIAL_SUCCESS")
        result = {
            "items": results,
            "summary": {
                "total_matches": len(results),
                "successful_matches": len(results) - failed_count,
                "failed_matches": failed_count,
                "partial_matches": partial_count,
            },
        }
        if failed_count == len(results) and results:
            service.mark_scrape_job_failed(
                batch_job_id,
                result=result,
                error_summary=f"all {failed_count} match scrape job(s) failed",
            )
        elif failed_count:
            service.mark_scrape_job_partial(
                batch_job_id,
                result=result,
                error_summary=f"{failed_count} match scrape job(s) failed",
            )
        else:
            service.mark_scrape_job_success(batch_job_id, result=result)
    except Exception as exc:
        logger.exception("[ScrapeToday] batch job %s failed", batch_job_id)
        try:
            parent = service.get_scrape_job(batch_job_id)
            if parent and parent.status != "CANCELLED":
                service.mark_scrape_job_failed(
                    batch_job_id,
                    result={"items": results},
                    error_summary=str(exc),
                )
        except Exception:
            pass
    finally:
        db.close()


@router.post("/scrape/matches/window/all")
@router.post("/scrape/matches/today/all")  # alias lama: default = hari ini, semua jam
def scrape_match_window_all_data_job(
    background_tasks: BackgroundTasks,
    day_offset: int = 0,
    hour_from: int | None = None,
    hour_to: int | None = None,
    db: Session = Depends(get_db),
):
    """Queue every *scheduled* match in ONE WIB day, optionally one hour band.

    Contoh: jam 23 WIB mau menyiapkan laga dini hari besok →
    `?day_offset=1&hour_from=0&hour_to=3`.

    Tetap BUKAN endpoint rentang-tanggal generik: tak ada `days_ahead`, jadi satu
    klik tak pernah bisa menyeret filter multi-hari dashboard ke dalam scrape
    yang mahal.  Menggeser hari + mempersempit jam hanya MENGECILKAN batch.

    Jam memakai `_hour_window_criteria` yang SAMA dengan `GET /matches` → yang
    di-scrape persis yang terlihat di layar (minus filter liga/pencarian, yang
    memang sengaja tak diwarisi).
    """
    if not 0 <= day_offset <= 7:
        raise HTTPException(status_code=400, detail="day_offset harus 0-7 (satu hari saja)")
    for name, value in (("hour_from", hour_from), ("hour_to", hour_to)):
        if value is not None and not 0 <= value <= 24:
            raise HTTPException(status_code=400, detail=f"{name} harus 0-24")
    if hour_from is not None and hour_to is not None and hour_from >= hour_to:
        raise HTTPException(status_code=400, detail="hour_from harus lebih kecil dari hour_to")

    date_key, window_key, match_ids = _scheduled_match_ids_in_window(
        db, day_offset=day_offset, hour_from=hour_from, hour_to=hour_to
    )
    if not match_ids:
        return {
            "status": "NO_MATCHES",
            "date": date_key,
            "window": window_key,
            "total_items": 0,
        }

    scope_key = f"scheduled:{date_key}:{window_key}"
    jobs = ScrapeJobService(db)
    active = jobs.find_active_scrape_job(
        job_type="MATCH_ALL_DATA_BATCH",
        scope_type="all",
        scope_key=scope_key,
    )
    if active:
        return {
            "status": active.status,
            "job_id": active.id,
            "date": date_key,
            "window": window_key,
            "total_items": active.total_items,
            "reused": True,
        }

    # Mark RUNNING before returning so an external generic worker cannot claim a
    # batch job that is owned by this request's BackgroundTask.
    job = jobs.create_scrape_job(
        "MATCH_ALL_DATA_BATCH",
        "all",
        scope_key,
        "missing_only",
        {"date": date_key, "window": window_key, "match_ids": match_ids},
        total_items=len(match_ids),
        start_immediately=True,
        worker_id="api-background:match-window-batch",
    )
    background_tasks.add_task(_run_match_batch_all_data, job.id, match_ids)
    return {
        "status": "QUEUED",
        "job_id": job.id,
        "date": date_key,
        "window": window_key,
        "total_items": len(match_ids),
    }


@router.post("/scrape/match/{match_id}/all")
def scrape_match_all_data_job(
    match_id: int,
    background_tasks: BackgroundTasks,
    mode: str = "force_refresh",
    db: Session = Depends(get_db),
):
    # Fix hang (2026-07): build_match_all_data_plan + _autoresolve_fotmob (kini juga
    # discovery team-fixtures Playwright ~20s) dulu jalan SINKRON di request handler
    # → tombol nge-hang 30-40s → $fetch frontend timeout. Sekarang: buat job SEGERA
    # (insert DB cepat), return job_id, SEMUA kerja berat (plan+autoresolve+eksekusi
    # graph ATAU fallback Sofascore) di background _run_match_all_data → frontend
    # poll /scrape/jobs/{id} spt biasa (respons selalu {QUEUED, job_id}).
    if mode not in {"missing_only", "force_refresh", "dry_run"}:
        raise HTTPException(status_code=400, detail="mode harus missing_only, force_refresh, atau dry_run")
    job = ScrapeJobService(db).create_scrape_job(
        "MATCH_ALL_DATA", "match", match_id, mode, {"phase": "resolving"},
    )
    job_id = job.id
    background_tasks.add_task(_run_match_all_data, job_id, match_id)
    return {"status": "QUEUED", "job_id": job_id, "match_id": str(match_id)}


@router.get("/matches/{match_id}/history-context")
def read_match_history_context(match_id: int, db: Session = Depends(get_db)):
    return get_match_history_context(db, match_id)


@router.get("/matches/{match_id}/h2h")
def read_match_h2h(match_id: int, db: Session = Depends(get_db)):
    """H2H tab: recent form + previous meetings, semua source (fotmob + whoscored)."""
    from backend.models.database import MatchRecentForm, MatchPreviousMeeting, HeadToHead
    from backend.services.whoscored_match_context_service import _form_payload, _meeting_payload

    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    # recent form: semua source, urut by form_order
    forms = (
        db.query(MatchRecentForm)
        .filter(MatchRecentForm.match_id == str(match_id))
        .order_by(MatchRecentForm.context_side, MatchRecentForm.form_order)
        .all()
    )
    home_form = [_form_payload(r) for r in forms if r.context_side == "home"]
    away_form = [_form_payload(r) for r in forms if r.context_side == "away"]
    form_source = forms[0].source if forms else None

    # previous meetings: dari MatchPreviousMeeting (WhoScored)
    meetings = (
        db.query(MatchPreviousMeeting)
        .filter(MatchPreviousMeeting.match_id == str(match_id))
        .order_by(MatchPreviousMeeting.meeting_order)
        .all()
    )
    meeting_payloads = [_meeting_payload(r) for r in meetings]
    meeting_source = meetings[0].source if meetings else None

    # fallback: HeadToHead table (Sofascore H2H)
    if not meeting_payloads:
        h2h_rows = (
            db.query(HeadToHead)
            .filter(
                ((HeadToHead.home_team == match.home_team) & (HeadToHead.away_team == match.away_team))
                | ((HeadToHead.home_team == match.away_team) & (HeadToHead.away_team == match.home_team))
            )
            .order_by(HeadToHead.match_date.desc())
            .limit(10)
            .all()
        )
        if h2h_rows:
            meeting_payloads = [
                {
                    "order": i,
                    "date": r.match_date.isoformat() if r.match_date else None,
                    "competition": r.competition,
                    "home_team_name": r.home_team,
                    "away_team_name": r.away_team,
                    "home_score": r.home_score,
                    "away_score": r.away_score,
                    "is_neutral": None,
                }
                for i, r in enumerate(h2h_rows)
            ]
            meeting_source = "sofascore_h2h"

    return {
        "match_id": str(match_id),
        "status": "AVAILABLE" if (home_form or away_form or meeting_payloads) else "NOT_SCRAPED",
        "home_team": match.home_team,
        "away_team": match.away_team,
        "form_source": form_source,
        "meeting_source": meeting_source,
        "counts": {
            "home_form": len(home_form),
            "away_form": len(away_form),
            "previous_meetings": len(meeting_payloads),
        },
        "recent_form": {
            "home": home_form,
            "away": away_form,
        },
        "previous_meetings": meeting_payloads,
    }


@router.get("/matches/{match_id}/manager-context")
def read_match_manager_context(match_id: int, db: Session = Depends(get_db)):
    return get_match_manager_context(db, match_id)


@router.get("/matches/{match_id}/lineup")
def read_match_lineup(match_id: int, db: Session = Depends(get_db)):
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    teams = db.query(FotMobMatchLineup).filter(
        FotMobMatchLineup.match_id == str(match_id)
    ).all()
    players = db.query(FotMobMatchLineupPlayer).filter(
        FotMobMatchLineupPlayer.match_id == str(match_id)
    ).order_by(
        FotMobMatchLineupPlayer.side,
        FotMobMatchLineupPlayer.lineup_role,
        FotMobMatchLineupPlayer.id,
    ).all()
    if not teams and not players:
        return {
            "match_id": str(match_id),
            "status": "NOT_AVAILABLE",
            "home_team": match.home_team,
            "away_team": match.away_team,
            "counts": {"total_players": 0, "starters": 0, "substitutes": 0},
            "home": {"team_name": match.home_team, "starters": [], "substitutes": []},
            "away": {"team_name": match.away_team, "starters": [], "substitutes": []},
        }
    team_by_side = {row.side: row for row in teams}

    def _player_payload(row: FotMobMatchLineupPlayer) -> dict:
        # reason/expected_return utk pemain missing (injured/suspended) dari raw_json.
        _rj = row.raw_json if isinstance(row.raw_json, dict) else {}
        return {
            "fotmob_player_id": row.fotmob_player_id,
            "player_name": row.player_name,
            "shirt_number": row.shirt_number,
            "position": row.position,
            "position_label": row.position_label,
            "lineup_role": row.lineup_role,
            "rating": row.rating,
            "minutes_played": row.minutes_played,
            "reason": _rj.get("reason") or None,
            "expected_return": _rj.get("expected_return") or None,
        }

    def _side_payload(side: str, fallback_name: str) -> dict:
        team = team_by_side.get(side)
        side_players = [row for row in players if row.side == side]
        return {
            "canonical_team_id": team.canonical_team_id if team else None,
            "fotmob_team_id": team.fotmob_team_id if team else None,
            "team_name": team.team_name if team else fallback_name,
            "formation": team.formation if team else None,
            "manager_name": (team.manager_name or team.coach_name) if team else None,
            "fotmob_manager_id": team.fotmob_manager_id if team else None,
            "starters": [_player_payload(row) for row in side_players if row.lineup_role == "starter"],
            "substitutes": [_player_payload(row) for row in side_players if row.lineup_role == "substitute"],
            "missing": [_player_payload(row) for row in side_players if row.lineup_role == "missing"],
        }

    return {
        "match_id": str(match_id),
        "status": "AVAILABLE",
        "source": "fotmob",
        "fotmob_match_id": (teams[0].fotmob_match_id if teams else players[0].fotmob_match_id),
        "home_team": match.home_team,
        "away_team": match.away_team,
        "counts": {
            "total_players": len(players),
            "starters": sum(1 for row in players if row.lineup_role == "starter"),
            "substitutes": sum(1 for row in players if row.lineup_role == "substitute"),
            "home_players": sum(1 for row in players if row.side == "home"),
            "away_players": sum(1 for row in players if row.side == "away"),
        },
        "home": _side_payload("home", match.home_team),
        "away": _side_payload("away", match.away_team),
    }


@router.get("/matches/{match_id}/player-stats")
def read_match_player_stats(match_id: int, db: Session = Depends(get_db)):
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    rows = db.query(FotMobMatchPlayerStats).filter(
        FotMobMatchPlayerStats.match_id == str(match_id)
    ).order_by(
        FotMobMatchPlayerStats.side,
        FotMobMatchPlayerStats.player_name,
    ).all()
    lineup_ids = {
        row.fotmob_player_id
        for row in db.query(FotMobMatchLineupPlayer.fotmob_player_id).filter(
            FotMobMatchLineupPlayer.match_id == str(match_id)
        ).all()
    }
    has_match_event_metrics = any(row.rating is not None or row.minutes_played is not None for row in rows)
    stats_type = "MATCH_EVENT_STATS" if has_match_event_metrics else "PREMATCH_PLAYER_PROFILE_STATS"

    def _row_payload(row: FotMobMatchPlayerStats) -> dict:
        return {
            "fotmob_player_id": row.fotmob_player_id,
            "player_name": row.player_name,
            "canonical_team_id": row.canonical_team_id,
            "fotmob_team_id": row.fotmob_team_id,
            "side": row.side,
            "starter": row.starter,
            "substitute": row.substitute,
            "in_lineup": row.fotmob_player_id in lineup_ids,
            "position": row.position,
            "position_label": row.position_label,
            "rating": row.rating,
            "minutes_played": row.minutes_played,
            "goals": row.goals,
            "assists": row.assists,
            "shots": row.shots,
            "shots_on_target": row.shots_on_target,
            "xg": row.xg,
            "xa": row.xa,
            "passes": row.passes,
            "accurate_passes": row.accurate_passes,
            "pass_accuracy": row.pass_accuracy,
            "chances_created": row.chances_created,
            "tackles": row.tackles,
            "interceptions": row.interceptions,
            "clearances": row.clearances,
            "saves": row.saves,
            "source": row.source,
        }

    home = [_row_payload(row) for row in rows if row.side == "home"]
    away = [_row_payload(row) for row in rows if row.side == "away"]
    return {
        "match_id": str(match_id),
        "status": "AVAILABLE" if rows else "NOT_AVAILABLE",
        "source": "fotmob",
        "fotmob_match_id": rows[0].fotmob_match_id if rows else None,
        "stats_type": stats_type,
        "stats_type_label": "Pre-match player profile stats" if stats_type == "PREMATCH_PLAYER_PROFILE_STATS" else "Match event stats",
        "counts": {
            "rows": len(rows),
            "home": len(home),
            "away": len(away),
            "players_with_rating": sum(1 for row in rows if row.rating is not None),
            "players_with_minutes": sum(1 for row in rows if row.minutes_played is not None),
            "players_in_lineup": sum(1 for row in rows if row.fotmob_player_id in lineup_ids),
            "extra_squad_rows": sum(1 for row in rows if row.fotmob_player_id not in lineup_ids),
        },
        "home": home,
        "away": away,
    }


@router.get("/scrape/jobs/{job_id}")
def get_scrape_job_status(job_id: int, db: Session = Depends(get_db)):
    job = ScrapeJobService(db).get_scrape_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Scrape job not found")
    return scrape_job_to_dict(job)


@router.get("/scrape/jobs")
def list_scrape_job_statuses(
    status: str | None = None,
    job_type: str | None = None,
    limit: int = 50,
    db: Session = Depends(get_db),
):
    jobs = ScrapeJobService(db).list_scrape_jobs(status=status, job_type=job_type, limit=limit)
    return {"items": [scrape_job_to_dict(job) for job in jobs]}


@router.post("/scrape/jobs/{job_id}/cancel")
def cancel_scrape_job(job_id: int, db: Session = Depends(get_db)):
    service = ScrapeJobService(db)
    before = service.get_scrape_job(job_id)
    if not before:
        raise HTTPException(status_code=404, detail="Scrape job not found")
    if before.status in {"SUCCESS", "FAILED", "PARTIAL_SUCCESS", "CANCELLED"}:
        payload = scrape_job_to_dict(before)
        payload["cancel_status"] = "NOT_CANCELLED_TERMINAL"
        return payload
    try:
        job = service.cancel_scrape_job(job_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Scrape job not found")
    payload = scrape_job_to_dict(job)
    payload["cancel_status"] = (
        "CANCELLED"
        if job.status == "CANCELLED"
        else "NOT_CANCELLED_TERMINAL"
    )
    return payload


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
                best_bet = _visible_best_bet(match, json.loads(match.best_bet))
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
    # Layer 1 marks an already-stale prematch job as analysis-only.  The
    # prediction service repeats the check at execution because a valid queued
    # job can become stale while waiting behind another match.
    from backend.core.prediction_llm_budget import evaluate_prematch_temporal_eligibility
    stale_ids: set[int] = set()
    db = SessionLocal()
    try:
        for mid in match_ids:
            match = db.query(Match).filter(Match.id == mid).first()
            if match and match.status != "finished" and match.match_date:
                temporal = evaluate_prematch_temporal_eligibility(kickoff_at=match.match_date)
                if temporal["temporal_status"] == "KICKOFF_DEADLINE_EXPIRED":
                    stale_ids.add(mid)
    finally:
        db.close()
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
                    "queued_at": datetime.now(timezone.utc).isoformat(),
                    "started_at": None,
                    "done_at": None,
                    "error": None,
                    # A user can still request historical/model analysis after
                    # the prematch boundary, but it must never be presented as
                    # an executable prematch recommendation.
                    "analysis_only": mid in stale_ids,
                    "temporal_status": (
                        "KICKOFF_DEADLINE_EXPIRED" if mid in stale_ids else "ELIGIBLE"
                    ),
                })
                _seq_queue.put(mid)
        _seq_state["is_running"] = any(
            item["status"] in ("waiting", "processing") for item in _seq_state["items"]
        )
    logger.info(
        "[SeqQueue] Enqueued %s matches → queue size=%s%s",
        len(match_ids), _seq_queue.qsize(),
        f"; analysis_only_temporal={sorted(stale_ids)}" if stale_ids else "",
    )
    snapshot = _seq_snapshot()
    snapshot["analysis_only_temporal"] = sorted(stale_ids)
    return snapshot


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
    return _evaluate_finished_matches(db)


@router.get("/health/ollama")
def health_ollama_legacy(model: str = _DEFAULT_MODEL):
    """LEGACY (Ollama lokal sudah tak dipakai sejak 2026-07-20) — pakai
    `GET /health/llm`. Dipertahankan agar caller lama tak 404."""
    import os as _os
    if _os.getenv("LLM_PROVIDER", "openai").lower() != "ollama":
        return {"deprecated": True, "use": "/health/llm",
                "provider": _os.getenv("LLM_PROVIDER", "openai").lower(),
                "note": "LLM lokal tidak dipakai; provider aktif bukan ollama"}
    return check_ollama_connection(model=model)


def _get_league_tier(league_name: str, db: Session) -> str:
    """
    Determine league tier from configured product membership.
    - Tier A and B: registry membership (coverage is reported separately)
    - Tier C: every other competition

    Args:
        league_name: Display name like "Premier League" (stored in TeamStats.league)
    """
    from backend.core.tier_a_catalog import get_tier_a_league_by_name
    from backend.models.database import TeamStats

    # Registry membership is the product tier. Coverage is reported separately
    # and must never make configured Tier A leagues disappear during rollover.
    if get_tier_a_league_by_name(league_name) is not None:
        return "A"

    # Tier B is likewise an explicit, scrape-verified product roster.  Do not
    # let an old Sofascore-shaped TeamStats row silently keep a removed league
    # in Tier B, or make a newly added league wait for its first DB write to
    # appear as Tier B in the Dashboard.
    if league_name in TIER_B_LEAGUES:
        return "B"

    # Get most recent season stats (fallback from current to last complete);
    # exclude sentinel backtest (ASCII "PIT" > "2026" → kepilih duluan di desc).
    latest_stats = db.query(TeamStats).filter(
        TeamStats.league == league_name,
        TeamStats.season.notin_(["PIT", "NT_PIT"]),
    ).order_by(TeamStats.season.desc()).first()

    if not latest_stats:
        return 'C'

    # Check data sources — nilai HARUS > 0: 0.0 itu sentinel "kolom sumber kosong",
    # bukan data (TSDL pernah menulis xG 0.0 sekelas liga → Uruguayan Primera
    # ke-label Tier C padahal xG-nya nihil). Lihat guard di scrape_xg_only.
    def _pos(v) -> bool:
        return v is not None and float(v) > 0

    has_sofascore = _pos(latest_stats.sc_xg_per_match) or _pos(latest_stats.sc_shots_off_target_pm)
    has_tsdl = _pos(latest_stats.xg_per_match)

    # Provider-shaped data is coverage evidence, not product-tier membership.
    # Nonmembers remain Tier C even when a historical Sofascore row exists.
    if has_sofascore:
        return 'C'

    if has_tsdl:
        return 'C'  # TSDL only = Tier C

    return 'C'  # No xG data = Tier C

@router.get("/leagues")
def get_leagues(db: Session = Depends(get_db)):
    """Daftar liga tersedia, dikelompokkan per benua → negara → liga, dengan tier."""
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
                tier = _get_league_tier(name, db)
                country_map.setdefault(country, []).append({
                    "name": name,
                    "id": slug_map[name],
                    "is_cup": name in cup_set,
                    "tier": tier,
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
            tier = _get_league_tier(name, db)
            others.setdefault(country, []).append({
                "name": name, "id": slug, "is_cup": name in cup_set, "tier": tier,
            })
    if others:
        result.append({
            "continent": "Lainnya",
            "countries": [{"country": c, "competitions": comps} for c, comps in others.items()],
        })

    # NT competitions sebagai benua "Internasional"
    nt_comps = [
        {"name": name, "id": slug, "is_cup": True, "tier": _get_league_tier(name, db)}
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

    # Brier scores per market
    from backend.core.eval.calibration import compute_brier_score
    brier_rows = (
        db.query(Prediction.prediction_type, Prediction.confidence, AccuracyLog.was_correct)
        .join(AccuracyLog, AccuracyLog.prediction_id == Prediction.id)
        .filter(AccuracyLog.was_correct.isnot(None), Prediction.confidence.isnot(None))
        .all()
    )
    brier_by_market: dict = {}
    for ptype, conf, correct in brier_rows:
        brier_by_market.setdefault(ptype, []).append((float(conf), int(correct)))
    brier_scores = {mkt: compute_brier_score(samples) for mkt, samples in brier_by_market.items()}
    all_brier_samples = [(float(r[1]), int(r[2])) for r in brier_rows]
    brier_overall = compute_brier_score(all_brier_samples)

    return {
        "overall": overall,
        "per_type": per_type,
        "per_league": per_league,
        "recent": recent_list,
        "brier_scores": brier_scores,
        "brier_overall": brier_overall,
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
    Scrape stats per pemain dari FotMob player profile pages.
    Dua alur berjalan berurutan:
    (1) Simpan ke PlayerStats (season stats, source='fotmob') — existing behavior.
    (2) Simpan ke FotMobMatchPlayerStats (source='fotmob_player_profile') dari
        lineup DB yang sudah ada — pre-match safe, tak perlu match page post-scrape.
    Return task_id untuk polling GET /scrape/players/task/{task_id}.
    """
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")
    task_id = str(uuid.uuid4())
    _player_tasks[task_id] = {"status": "processing", "match_id": match_id, "started_at": time.time()}
    background_tasks.add_task(_run_player_stats_scrape_fotmob, match_id, task_id)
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


@router.post("/scrape/whoscored/league")
def scrape_whoscored_league_endpoint(
    league: str,
    background_tasks: BackgroundTasks,
    season: str | None = None,
):
    """
    Scrape SELURUH skuad satu liga dari WhoScored dalam satu sesi browser
    (roster di-discover live dari halaman tournament → stage reguler). Background task —
    biarkan jalan, poll progress di GET /scrape/whoscored/league/task/{task_id}.
    Cup TIDAK didukung di sini (roster tak tetap → pakai per-tim/match).
    `season` opsional (default canonical_season liga). Hasil → PlayerStats (source=whoscored).
    """
    from backend.scraper.whoscored import WHOSCORED_TOURNAMENTS

    if league not in WHOSCORED_TOURNAMENTS:
        raise HTTPException(
            status_code=400,
            detail=f"Liga '{league}' tidak ada di WHOSCORED_TOURNAMENTS. "
                   f"Tersedia: {sorted(WHOSCORED_TOURNAMENTS)}",
        )
    task_id = str(uuid.uuid4())
    _ws_league_tasks[task_id] = {
        "status": "running", "league": league, "season": None,
        "done": 0, "total": 0, "current": None,
        "teams_scraped": 0, "saved": 0, "failed": [], "reason": None,
        "started_at": time.time(),
    }
    background_tasks.add_task(_run_whoscored_league_scrape, task_id, league, season)
    return {
        "task_id": task_id,
        "league": league,
        "note": "background — poll GET /scrape/whoscored/league/task/{task_id}",
    }


@router.get("/scrape/whoscored/league/task/{task_id}")
def get_whoscored_league_task(task_id: str):
    t = _ws_league_tasks.get(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="task tidak ditemukan")
    return t


@router.post("/scrape/whoscored/url/{match_id}")
def save_whoscored_url(
    match_id: int,
    body: WhoScoredUrlBody,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Validate and save WhoScored match URL for this match."""
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")

    result = validate_and_persist_whoscored_url(db, match_id, body.url, validate=body.do_validate)
    if result.get("status") == "MATCH_URL_MISMATCH":
        raise HTTPException(status_code=400, detail=result)
    if result.get("status") == "INVALID_URL":
        raise HTTPException(status_code=400, detail=result)
    return result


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


# ─── WhoScored match context (Previous Meetings + Fixtures) ──────────────────

def _run_match_context_scrape(match_id: int, url: str, task_id: str, mode: str = "missing_only") -> None:
    """Background task: scrape WhoScored match context, persist DB, and store task status."""
    db = SessionLocal()
    try:
        _ws_ctx_tasks[task_id] = {"status": "running", "match_id": match_id}
        result = scrape_and_store_whoscored_match_context(db, match_id, whoscored_url=url, mode=mode)
        task_status = "done" if result.get("status") in {"SUCCESS", "PARTIAL_SUCCESS", "SKIPPED_CACHE_HIT"} else "error"
        _ws_ctx_tasks[task_id] = {
            "status": task_status,
            "match_id": match_id,
            "error_summary": result.get("error") or result.get("reason"),
            "data": result,
        }
        logger.info(f"[WS-MatchCtx] Task {task_id} done — "
                    f"pm={result.get('previous_meetings_count', 0)} "
                    f"hf={result.get('home_recent_form_count', 0)} "
                    f"af={result.get('away_recent_form_count', 0)}")
    except Exception as e:
        logger.error(f"[WS-MatchCtx] Task {task_id} failed: {e}")
        _ws_ctx_tasks[task_id] = {"status": "error", "match_id": match_id, "detail": str(e)}
    finally:
        db.close()


class WhoScoredMatchContextBody(BaseModel):
    url: str | None = None  # override whoscored_url dari DB jika diisi
    mode: str = "missing_only"
    dry_run: bool = False


@router.post("/scrape/whoscored/match-context/{match_id}")
def scrape_whoscored_match_context(
    match_id: int,
    body: WhoScoredMatchContextBody = WhoScoredMatchContextBody(),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    db: Session = Depends(get_db),
):
    """
    Scrape Previous Meetings (H2H) + Fixtures dari WhoScored match page.

    Menggunakan whoscored_url dari Match (set via POST /scrape/whoscored/url/{match_id}).
    Bisa override URL via body.url.

    Proses dijalankan sebagai background task.
    Poll status via GET /api/predict/task/{task_id}.

    Response: {"task_id": str, "status": "started"}
    """
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")

    url = (body.url or "").strip() or (match.whoscored_url or "").strip()
    if not url:
        return {
            "status": "MATCH_PROVIDER_MAPPING_REQUIRED",
            "match_id": str(match_id),
            "missing": ["whoscored_match_id", "whoscored_url"],
        }
    if body.mode not in {"missing_only", "force_refresh", "dry_run"}:
        raise HTTPException(status_code=400, detail="unsupported match context scrape mode")
    if body.url:
        validation_result = validate_and_persist_whoscored_url(db, match_id, url, validate=True)
        if validation_result.get("status") == "MATCH_URL_MISMATCH":
            return validation_result
        if validation_result.get("status") not in {"SAVED", "SAVED_CANDIDATE"}:
            return validation_result
    if body.dry_run or body.mode == "dry_run":
        return scrape_and_store_whoscored_match_context(db, match_id, whoscored_url=url, mode="dry_run", dry_run=True)

    task_id = f"ws_ctx_{match_id}_{int(__import__('time').time())}"
    _ws_ctx_tasks[task_id] = {"status": "queued", "match_id": match_id}
    background_tasks.add_task(_run_match_context_scrape, match_id, url, task_id, body.mode)

    return {
        "task_id":    task_id,
        "status":     "started",
        "match_id":   match_id,
        "url":        url,
    }


@router.get("/scrape/whoscored/match-context/{match_id}")
def get_whoscored_match_context_status(
    match_id: int,
    task_id: str | None = None,
):
    """
    Cek status/hasil scraping match context WhoScored.

    Jika task_id diberikan: return hasil task spesifik.
    Tanpa task_id: return task terbaru untuk match_id ini.
    """
    if task_id:
        task = _ws_ctx_tasks.get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail=f"Task {task_id} tidak ditemukan")
        return task

    # Find latest task for this match_id
    prefix = f"ws_ctx_{match_id}_"
    matching = [(k, v) for k, v in _ws_ctx_tasks.items() if k.startswith(prefix)]
    if not matching:
        raise HTTPException(status_code=404, detail=f"Belum ada task context untuk match {match_id}")

    latest_key = max(matching, key=lambda x: x[0])
    return {"task_id": latest_key[0], **latest_key[1]}


# ─── Legacy WhoScored presets outside the Tier A catalog ────────────────────
# Tier A must never be added here: its season/stage IDs are resolved dynamically
# by tier_a_whoscored_service from stable region/tournament locators.
_WS_LEAGUE_MAP: dict[str, tuple[int, int, int, int]] = {
    #           (stage_id, region_id, tournament_id, season_id)
    "esp.2":      (24623, 206,  63, 10804),   # La Liga 2 25/26 (REGULER; playoff=25512)
    "ita.2":      (24726, 108,  19, 10866),   # Serie B 25/26 (REGULER; playoff=25453/25454)
    "ger.3":      (24481,  81, 308, 10723),   # 3. Liga 25/26
    # FIFA World Cup 2026 — stage 25505 = group-stage aggregate (48 tim, satu tabel).
    # stage_id BISA bergeser saat turnamen lanjut ke knockout; endpoint auto-discover
    # stage baru via discover_team_stats_stage() bila stage stale (redirect).
    "fifa.world": (25505, 247, 36,   10498),   # FIFA World Cup 2026
}

# Competition display name + season string per league key (untuk metadata record).
_WS_LEAGUE_META: dict[str, tuple[str, str]] = {
    # competition name HARUS == TeamStats.league (dipakai filter persist club)
    "esp.2":      ("La Liga 2",      "2025-2026"),
    "ita.2":      ("Serie B",        "2025-2026"),
    "ger.3":      ("3. Liga",        "2025-2026"),
    "fifa.world": ("FIFA World Cup", "2026"),
}

# WhoScored team-name → ESPN/produksi name (HANYA yang beda; sisanya exact match).
# Dipakai saat persist xG/xGA WhoScored ke TeamStats (join by nama produksi).
_WS_TEAM_NAME_MAP: dict[str, str] = {
    "Turkiye":                 "Türkiye",
    "USA":                     "United States",
    "Bosnia and Herzegovina":  "Bosnia-Herzegovina",
    "Cabo Verde":              "Cape Verde",
    "DR Congo":                "Congo DR",
    "Iran":                    "IR Iran",
}

# WhoScored team-name → ESPN name untuk LIGA KLUB (short-form WhoScored vs nama panjang ESPN
# yang fuzzy gagal aman-kan). Dipakai di _save_whoscored_team_stats_club sebelum normalisasi.
_WS_CLUB_NAME_MAP: dict[str, str] = {
    "West Ham":             "West Ham United",
    "Wolves":               "Wolverhampton Wanderers",
    "Inter":                "Internazionale",
    "Roma":                 "AS Roma",
    "Borussia M.Gladbach":  "Borussia Mönchengladbach",
    "FC Koln":              "FC Cologne",
    "Rennes":               "Stade Rennais",
    "Hull":                 "Hull City",
    "Hearts":               "Heart of Midlothian",
    "Dundee FC":            "Dundee",
    "Genk":                 "Racing Genk",
    "Gent":                 "KAA Gent",
    "St.Truiden":           "Sint-Truidense",
    "Ajax":                 "Ajax Amsterdam",
    "AVS Futebol SAD":      "AVS",
    "FK Akhmat":            "Akhmat Grozny",
    "Los Angeles FC":       "LAFC",
    "Cambridge U":          "Cambridge United",
    "Notts Co.":            "Notts County",
    "Athletico Paranaense": "Athletico-PR",
}


def _save_whoscored_team_stats(
    db: Session, records: list[dict], competition: str,
) -> dict:
    """
    Persist WhoScored team-level xG/xGA ke kolom TERPISAH (ws_xg_per_match/
    ws_xga_per_match/ws_xg_apps/ws_xg_competition) di TeamStats.

    Desain (opsi 2 — kolom terpisah):
    - Sumber INDEPENDEN dari proxy goals-conceded nt_service (avg_ga) → tak bentrok;
      nt_service.recompute tidak menyentuh kolom ws_*.
    - Tulis ke SEMUA row NT milik tim (season=='NT' OR league∈NT_COMPETITIONS) supaya
      read-path (_get_enriched_stats memilih row primary mana pun + EuroBlend) selalu
      membawanya. Untuk WC: row primary biasanya 'National Team', secondary 'FIFA World Cup'.
    - Hanya UPDATE row yang sudah ada — tidak membuat row sparse baru (hindari kekacauan
      season-versioned read path).

    Return: {saved_teams, updated_rows, unmatched[]}.
    """
    nt_keys = set(ESPN_NT_COMPETITIONS.keys())
    saved, updated_rows, unmatched = 0, 0, []

    overall = [
        r for r in records
        if r.get("scope") == "Overall" and r.get("xga_pm") is not None
    ]
    # Split venue (scope Home/Away) — sebelumnya dibuang; simpan ke kolom ws_*
    # supaya jalur baca bisa memakainya alih-alih baseline netral.
    venue_by_ws_name: dict[str, dict[str, dict]] = {}
    for _r in records:
        _scope = str(_r.get("scope") or "")
        _ws_nm = (_r.get("team_name") or "").strip()
        if _scope in ("Home", "Away") and _ws_nm:
            venue_by_ws_name.setdefault(_ws_nm, {})[_scope] = _r
    for r in overall:
        ws_name = (r.get("team_name") or "").strip()
        if not ws_name:
            continue
        espn_name = _WS_TEAM_NAME_MAP.get(ws_name, ws_name)
        rows = (
            db.query(TeamStats)
            .filter(
                TeamStats.team_name == espn_name,
                or_(TeamStats.season == "NT", TeamStats.league.in_(nt_keys)),
            )
            .all()
        )
        if not rows:
            unmatched.append(ws_name)
            continue
        xg_pm  = round(r["xg_pm"], 4)  if r.get("xg_pm")  is not None else None
        xga_pm = round(r["xga_pm"], 4)
        apps   = int(r["apps"]) if r.get("apps") else None
        venue = venue_by_ws_name.get(ws_name) or {}
        home, away = venue.get("Home"), venue.get("Away")
        for ts in rows:
            ts.ws_xg_per_match   = xg_pm
            ts.ws_xga_per_match  = xga_pm
            ts.ws_xg_apps        = apps
            ts.ws_xg_competition = competition
            ts.ws_xg_home_pm  = round(home["xg_pm"], 4) if home and home.get("xg_pm") is not None else None
            ts.ws_xga_home_pm = round(home["xga_pm"], 4) if home and home.get("xga_pm") is not None else None
            ts.ws_xg_away_pm  = round(away["xg_pm"], 4) if away and away.get("xg_pm") is not None else None
            ts.ws_xga_away_pm = round(away["xga_pm"], 4) if away and away.get("xga_pm") is not None else None
            ts.ws_xg_home_apps = int(home["apps"]) if home and home.get("apps") else None
            ts.ws_xg_away_apps = int(away["apps"]) if away and away.get("apps") else None
            updated_rows += 1
        saved += 1

    db.commit()
    logger.info(
        f"[WS-STATS] Persist '{competition}': {saved} tim → {updated_rows} row "
        f"(unmatched={unmatched})"
    )
    return {"saved_teams": saved, "updated_rows": updated_rows, "unmatched": unmatched}


def _ws_norm_team(s: str) -> str:
    """Normalisasi nama tim untuk match WhoScored↔ESPN: strip aksen/umlaut (ue/oe/ae/ß),
    buang token organisasi (FC/SC/SV/…), lowercase. Dipakai persist team-stats liga klub."""
    import unicodedata, re as _re2
    s = (s or "").replace("ß", "ss")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = s.replace("ue", "u").replace("oe", "o").replace("ae", "a").replace("ss", "s")
    s = _re2.sub(r"[^a-z0-9 ]", " ", s)
    drop = {"fc", "sc", "cf", "cd", "sd", "sv", "vfl", "vfb", "tsv", "msv", "spvgg",
            "ssv", "afc", "ac", "us", "calcio", "club", "de", "la", "el"}
    toks = [t for t in s.split() if t not in drop and not t.isdigit()]
    return " ".join(toks).strip()


def _ws_match_score(a: str, b: str) -> float:
    """Skor kemiripan dua nama ter-normalisasi: max(difflib, token-containment).
    Containment menangani nama-inti yang jadi substring (mis. 'braunschweig' ⊆
    'eintracht braunschweig'); guard token distinctif ≥5 char cegah false-positive."""
    import difflib
    if a == b:
        return 1.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    sa, sb = set(a.split()), set(b.split())
    if sa and sb:
        shared = sa & sb
        if any(len(t) >= 5 for t in shared):
            ratio = max(ratio, len(shared) / min(len(sa), len(sb)))
    return ratio


def _save_whoscored_team_stats_club(
    db,
    records,
    league_display: str,
    season: str,
    *,
    commit: bool = True,
):
    """
    Persist xG/xGA WhoScored ke kolom ws_* TeamStats untuk liga KLUB (bukan NT).
    UPDATE-ONLY (tidak buat baris baru — lindungi read-path season-versioned). Match
    nama WhoScored→ESPN via normalisasi + fuzzy (threshold 0.86, audit #4). Log unmatched.
    """
    rows = (
        db.query(TeamStats)
        .filter(TeamStats.league == league_display, TeamStats.season == season)
        .all()
    )
    if not rows:
        logger.warning(f"[WS-STATS/club] '{league_display}' season {season}: 0 baris TeamStats "
                       f"→ tak ada yang di-update (scrape base stats dulu)")
        return {"saved_teams": 0, "updated_rows": 0, "unmatched": "ALL (no rows)"}

    overall = [r for r in records if r.get("scope") == "Overall" and r.get("xga_pm") is not None]
    # Snapshot persistence resolves identity from the stable WhoScored team ID.
    # Keep the legacy TeamStats writer on that same seam: name matching still
    # locates the compatibility row, but a verified provider ID is authoritative
    # for its canonical identity.  Without this, e.g. WhoScored Barcelona (65)
    # updated a row that still pointed at Barcelona SC (Ecuador).
    provider_ids = {
        str(r.get("team_id") or r.get("teamId"))
        for r in overall
        if r.get("team_id") not in (None, "") or r.get("teamId") not in (None, "")
    }
    canonical_by_provider_id: dict[str, int] = {}
    if provider_ids:
        verified = (
            db.query(TeamProviderId)
            .join(TeamCanonical, TeamCanonical.id == TeamProviderId.canonical_team_id)
            .filter(
                TeamProviderId.provider == "whoscored",
                TeamProviderId.provider_team_id.in_(provider_ids),
                TeamProviderId.status.in_(VERIFIED_STATUSES),
                TeamCanonical.status != "MERGED",
            )
            .all()
        )
        canonical_by_provider_id = {
            str(mapping.provider_team_id): int(mapping.canonical_team_id)
            for mapping in verified
        }

    norm_index = {ts: _ws_norm_team(ts.team_name) for ts in rows}
    saved, unmatched, matched_log, identity_repairs = 0, [], [], []
    used_ids = set()

    def _apply(r, ts, ratio):
        nonlocal saved
        used_ids.add(ts.id)
        canonical_id = r.get("_canonical_team_id")
        if canonical_id is not None and ts.canonical_team_id != canonical_id:
            identity_repairs.append({
                "team_name": ts.team_name,
                "old_canonical_team_id": ts.canonical_team_id,
                "canonical_team_id": canonical_id,
                "provider_team_id": r.get("_provider_team_id"),
            })
            ts.canonical_team_id = canonical_id
        ts.ws_xg_per_match   = round(r["xg_pm"], 4) if r.get("xg_pm") is not None else None
        ts.ws_xga_per_match  = round(r["xga_pm"], 4)
        ts.ws_xg_apps        = int(r["apps"]) if r.get("apps") else None
        ts.ws_xg_competition = league_display
        saved += 1
        matched_log.append(f"{r['_ws_name']}→{ts.team_name}({ratio:.2f})")

    # Pre-norm records (skip empty names, apply short-form alias).
    recs = []
    for r in overall:
        ws_name = (r.get("team_name") or "").strip()
        if not ws_name:
            continue
        ws_name = _WS_CLUB_NAME_MAP.get(ws_name, ws_name)  # alias short-form → ESPN
        provider_team_id = r.get("team_id") or r.get("teamId")
        provider_team_id = str(provider_team_id) if provider_team_id not in (None, "") else None
        r = {
            **r,
            "_ws_name": ws_name,
            "_wn": _ws_norm_team(ws_name),
            "_provider_team_id": provider_team_id,
            "_canonical_team_id": canonical_by_provider_id.get(provider_team_id),
        }
        recs.append(r)

    # ── Fase 1: EXACT norm-equality dulu (kunci) — cegah containment nyerobot
    # pasangan induk/anak (mis. 'Dundee United' vs 'Dundee': containment=1.0 seri
    # dengan exact → greedy bisa salah-tuker; exact-first bikin deterministik & benar).
    pending = []
    for r in recs:
        exact = [ts for ts, tn in norm_index.items() if ts.id not in used_ids and tn == r["_wn"]]
        if len(exact) == 1:
            _apply(r, exact[0], 1.0)
        else:
            pending.append(r)

    # ── Fase 2: fuzzy (containment/difflib) untuk sisa, dari TS yang belum kepakai.
    for r in pending:
        best, best_ratio = None, 0.0
        for ts, tn in norm_index.items():
            if ts.id in used_ids:
                continue
            ratio = _ws_match_score(r["_wn"], tn)
            if ratio > best_ratio:
                best, best_ratio = ts, ratio
        if not best or best_ratio < 0.86:
            unmatched.append(f"{r['_ws_name']}({best_ratio:.2f})")
            continue
        _apply(r, best, best_ratio)
    if commit:
        db.commit()
    logger.info(f"[WS-STATS/club] '{league_display}' {season}: {saved}/{len(overall)} tim ke-update "
                f"| unmatched={unmatched} | identity_repairs={len(identity_repairs)}")
    return {
        "saved_teams": saved,
        "updated_rows": saved,
        "unmatched": unmatched,
        "matched": matched_log,
        "identity_repairs": identity_repairs,
    }


# The compatibility names remain public for older callers/tests, but their
# implementation now lives beside the one-league runner used by API and worker.
from backend.services.tier_a_team_stats_runner import (
    normalize_team_name as _ws_norm_team,
    run_tier_a_team_stats,
    save_whoscored_team_stats_club as _save_whoscored_team_stats_club,
    team_name_match_score as _ws_match_score,
)


@router.post("/scrape/whoscored/team-stats")
def scrape_whoscored_team_stats(
    league: str | None = None,
    stage_id: int | None = None,
    region_id: int | None = None,
    tournament_id: int | None = None,
    season_id: int | None = None,
    competition: str = "",
    season: str = "",
    scopes: str = "Overall,Home,Away",
    include_xg_venue: bool = True,
    persist: bool = False,
    db: Session = Depends(get_db),
):
    """Scrape WhoScored with season-safe Tier A identity and atomic writes."""
    import re as _re
    import time as _time
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter
    from backend.scraper.whoscored_http import (
        WhoScoredChallengeError,
        discover_team_stats_stage,
        close_session as _close_session,
    )
    from backend.core.tier_a_catalog import get_tier_a_league_by_key
    from backend.services.tier_a_whoscored_service import (
        TierAWhoScoredError,
        resolve_stage,
        validate_tier_a_records,
    )

    def _raise_tier_a(error: TierAWhoScoredError):
        raise HTTPException(
            status_code=error.status_code,
            detail=error.detail(),
        ) from error

    tier_a_league = get_tier_a_league_by_key(league) if league else None

    if tier_a_league is not None:
        overrides = {
            "stage_id": stage_id,
            "region_id": region_id,
            "tournament_id": tournament_id,
            "season_id": season_id,
            "competition": competition or None,
            "season": season or None,
        }
        override_fields = [name for name, value in overrides.items() if value is not None]
        if override_fields:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "TIER_A_OVERRIDE_NOT_ALLOWED",
                    "message": (
                        "Identitas provider Tier A ditentukan oleh resolver; "
                        "request hanya boleh mengatur scopes/include_xg_venue/persist."
                    ),
                    "league_key": league,
                    "override_fields": override_fields,
                },
            )
        scope_list = [
            value.strip()
            for value in scopes.split(",")
            if value.strip() in ("Overall", "Home", "Away")
        ] or ["Overall", "Home", "Away"]
        try:
            return run_tier_a_team_stats(
                db,
                league,
                scopes=tuple(scope_list),
                include_xg_venue=include_xg_venue,
                persist=persist,
            )
        except TierAWhoScoredError as error:
            _raise_tier_a(error)

    resolved = None
    target_season = None
    provider_season = None
    discovery_source = "manual"

    if tier_a_league is not None:
        overrides = {
            "stage_id": stage_id,
            "region_id": region_id,
            "tournament_id": tournament_id,
            "season_id": season_id,
            "competition": competition or None,
            "season": season or None,
        }
        override_fields = [name for name, value in overrides.items() if value is not None]
        if override_fields:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "TIER_A_OVERRIDE_NOT_ALLOWED",
                    "message": (
                        "Identitas provider Tier A ditentukan oleh resolver; "
                        "request hanya boleh mengatur scopes/include_xg_venue/persist."
                    ),
                    "league_key": league,
                    "override_fields": override_fields,
                },
            )
        target_season = canonical_season(tier_a_league.name)
        try:
            resolved = resolve_stage(db, league, target_season)
        except TierAWhoScoredError as error:
            _raise_tier_a(error)
        stage_id = resolved.stage_id
        region_id = resolved.region_id
        tournament_id = resolved.tournament_id
        season_id = resolved.season_id
        competition = resolved.competition
        season = resolved.target_season
        provider_season = resolved.provider_season
        discovery_source = resolved.discovery_source
    elif league:
        if league not in _WS_LEAGUE_MAP:
            raise HTTPException(
                400,
                detail=(
                    f"League '{league}' tidak tersedia. Gunakan katalog Tier A, "
                    f"legacy preset {list(_WS_LEAGUE_MAP.keys())}, atau stage_id manual."
                ),
            )
        sid, rid, tid, ssid = _WS_LEAGUE_MAP[league]
        stage_id = stage_id or sid
        region_id = region_id if region_id is not None else rid
        tournament_id = tournament_id if tournament_id is not None else tid
        season_id = season_id if season_id is not None else ssid
        preset_competition, preset_season = _WS_LEAGUE_META.get(league, (league, "unknown"))
        competition = competition or preset_competition
        season = season or preset_season
        target_season = season
        provider_season = season
        discovery_source = "legacy_preset"

    if not stage_id:
        raise HTTPException(400, detail="Berikan 'league' atau 'stage_id'")
    # Fallback default WhoScored URL components (jalur manual tanpa league)
    if region_id is None:     region_id     = 252
    if tournament_id is None: tournament_id = 2
    if season_id is None:     season_id     = 9618
    target_season = target_season or season or None
    provider_season = provider_season or season or None

    scope_list = [s.strip() for s in scopes.split(",") if s.strip() in ("Overall", "Home", "Away")]
    if not scope_list:
        scope_list = ["Overall", "Home", "Away"]

    def _build_adapter(_stage: int) -> WhoScoredTeamStatsAdapter:
        return WhoScoredTeamStatsAdapter(
            stage_id=_stage,
            region_id=region_id,
            tournament_id=tournament_id,
            season_id=season_id,
            competition=competition or str(_stage),
            season=season or "unknown",
            scopes=tuple(scope_list),
        )

    def _fetch_xga_retry(_stage: int, attempts: int = 5) -> list[dict]:
        """Retry a fresh session until every Overall row contains xG and xGA."""
        last: list[dict] = []
        for i in range(attempts):
            last = _build_adapter(_stage).fetch(close_after=False, include_xg_venue=include_xg_venue)
            overall = [r for r in last if r.get("scope") == "Overall"]
            if not overall or all(
                r.get("xg_pm") is not None and r.get("xga_pm") is not None
                for r in overall
            ):
                return last
            if i < attempts - 1:
                logger.warning(
                    f"[WS-STATS] xga tab miss (attempt {i+1}/{attempts}) league='{league}' "
                    f"stage={_stage} → retry sesi fresh"
                )
                _close_session()
                _time.sleep(6)
        return last

    try:
        records = _fetch_xga_retry(stage_id)
    except WhoScoredChallengeError as e:
        if resolved is not None:
            try:
                resolved = resolve_stage(
                    db,
                    resolved.league_key,
                    resolved.target_season,
                    force_discovery=True,
                )
                stage_id = resolved.stage_id
                region_id = resolved.region_id
                tournament_id = resolved.tournament_id
                season_id = resolved.season_id
                provider_season = resolved.provider_season
                discovery_source = resolved.discovery_source
                records = _fetch_xga_retry(stage_id)
            except TierAWhoScoredError as error:
                _raise_tier_a(error)
            except WhoScoredChallengeError as post_discovery_error:
                _raise_tier_a(TierAWhoScoredError(
                    "PROVIDER_CHALLENGE",
                    "WhoScored challenge tetap aktif setelah discovery ulang.",
                    status_code=503,
                    context={
                        "league_key": league,
                        "target_season": target_season,
                        "provider_season": provider_season,
                        "stage_id": stage_id,
                        "season_id": season_id,
                        "provider_error": str(post_discovery_error),
                    },
                ))
        else:
            # Legacy/manual compatibility: only stage discovery is possible when
            # callers explicitly own the season ID.
            disc_url = None
            try:
                disc_url = discover_team_stats_stage(region_id, tournament_id, season_id)
            except WhoScoredChallengeError:
                pass
            match = _re.search(r"/stages/(\d+)/", disc_url or "", _re.I)
            if match and int(match.group(1)) != stage_id:
                stage_id = int(match.group(1))
                try:
                    records = _fetch_xga_retry(stage_id)
                except WhoScoredChallengeError as post_discovery_error:
                    raise HTTPException(
                        503,
                        detail=f"WhoScored challenge (post-discover): {post_discovery_error}",
                    )
            else:
                raise HTTPException(503, detail=f"WhoScored challenge: {e}")

    overall_records = [
        record
        for record in records
        if record.get("scope") == "Overall" and (record.get("team_name") or "").strip()
    ]
    if resolved is None and (
        not records or (("Overall" in scope_list or persist) and not overall_records)
    ):
        raise HTTPException(
            status_code=502,
            detail="WhoScored returned no usable Overall team stats; refusing false success",
        )

    if resolved is not None:
        try:
            overall_records = validate_tier_a_records(records, resolved)
        except TierAWhoScoredError as error:
            _raise_tier_a(error)

    persist_result = None
    if persist:
        if not competition:
            raise HTTPException(
                400,
                detail="persist=true butuh 'competition' name (atau pakai preset 'league').",
            )
        if competition in ESPN_NT_COMPETITIONS:
            persist_result = _save_whoscored_team_stats(db, records, competition)
        elif resolved is not None:
            from uuid import uuid4
            from backend.services.team_stat_ingestion_service import (
                persist_whoscored_snapshots,
            )

            n_teams = len(overall_records)
            try:
                persist_result = _save_whoscored_team_stats_club(
                    db,
                    records,
                    competition,
                    season,
                    commit=False,
                )
                saved_teams = int(persist_result.get("saved_teams") or 0)
                unmatched = persist_result.get("unmatched") or []
                if saved_teams != n_teams or unmatched:
                    raise TierAWhoScoredError(
                        "TEAM_PERSIST_COUNT_MISMATCH",
                        "Jumlah TeamStats tersimpan tidak sama dengan tim dari provider.",
                        status_code=502,
                        context={
                            "league_key": league,
                            "target_season": target_season,
                            "provider_season": provider_season,
                            "stage_id": stage_id,
                            "season_id": season_id,
                            "n_teams": n_teams,
                            "saved_teams": saved_teams,
                            "unmatched": unmatched,
                        },
                    )
                snapshot_result = persist_whoscored_snapshots(
                    db,
                    records,
                    competition=competition,
                    season=season,
                    stage_key=str(stage_id),
                    ingestion_run_id=f"whoscored:{league}:{uuid4().hex}",
                )
                snapshot_count = int(snapshot_result.get("persisted") or 0)
                if snapshot_count != len(records):
                    raise TierAWhoScoredError(
                        "SNAPSHOT_COUNT_MISMATCH",
                        "Jumlah canonical snapshot tidak sama dengan record provider.",
                        status_code=502,
                        context={
                            "league_key": league,
                            "target_season": target_season,
                            "provider_season": provider_season,
                            "stage_id": stage_id,
                            "season_id": season_id,
                            "n_teams": n_teams,
                            "saved_teams": saved_teams,
                            "unmatched": unmatched,
                            "n_records": len(records),
                            "snapshot_count": snapshot_count,
                        },
                    )
                persist_result["snapshots"] = snapshot_result
                db.commit()
            except TierAWhoScoredError as error:
                db.rollback()
                _raise_tier_a(error)
            except Exception as persistence_error:
                db.rollback()
                _raise_tier_a(TierAWhoScoredError(
                    "PROVIDER_STATS_PERSIST_FAILED",
                    "Transaksi TeamStats dan canonical snapshot gagal.",
                    status_code=500,
                    context={
                        "league_key": league,
                        "target_season": target_season,
                        "provider_season": provider_season,
                        "stage_id": stage_id,
                        "season_id": season_id,
                        "n_teams": n_teams,
                        "provider_error": str(persistence_error),
                    },
                ))
        else:
            if not season:
                raise HTTPException(
                    400,
                    detail="persist=true (liga klub) butuh 'season' (mis. 2025-2026).",
                )
            persist_result = _save_whoscored_team_stats_club(db, records, competition, season)

        if resolved is None:
            # Compatibility path for manual and legacy non-Tier-A presets.
            try:
                from uuid import uuid4
                from backend.services.team_stat_ingestion_service import (
                    persist_whoscored_snapshots,
                )
                snapshot_result = persist_whoscored_snapshots(
                    db,
                    records,
                    competition=competition,
                    season=season or "unknown",
                    stage_key=str(stage_id or ""),
                    ingestion_run_id=f"whoscored:{competition}:{uuid4().hex}",
                )
                db.commit()
                if isinstance(persist_result, dict):
                    persist_result["snapshots"] = snapshot_result
            except Exception as snapshot_error:
                db.rollback()
                raise HTTPException(
                    status_code=500,
                    detail=(
                        "WhoScored legacy stats tersimpan, tetapi canonical "
                        f"snapshot gagal untuk {competition}"
                    ),
                ) from snapshot_error

    _n_overall = len([r for r in records if r["scope"] == "Overall"])
    _n_xga = len([r for r in records if r["scope"] == "Overall" and r.get("xga_pm") is not None])
    warning = None
    if _n_overall > 0 and _n_xga == 0:
        warning = ("Tab xGA tidak ter-capture setelah retry (flaky/IP throttled, atau liga "
                   "genuine tanpa xG) — ws_xga TIDAK tersimpan. Coba ulang saat IP dingin.")
    elif persist and isinstance(persist_result, dict) and persist_result.get("saved_teams", 0) == 0:
        warning = ("Persist 0 baris — nama tim WhoScored tak match TeamStats (cek unmatched) "
                   "atau base TeamStats liga ini kosong (scrape base dulu).")

    return {
        "ok": True,
        "status": "success",
        "league": league,
        "stage_id": stage_id,
        "season_id": season_id,
        "competition": competition,
        "season": season,
        "target_season": target_season,
        "provider_season": provider_season,
        "discovery_source": discovery_source,
        "scopes": scope_list,
        "n_teams": _n_overall,
        "n_teams_xga": _n_xga,
        "warning": warning,
        "n_records": len(records),
        "persisted": persist_result,
        "records": records,
    }


@router.post("/whoscored/id-scan/league")
def whoscored_id_scan_league_endpoint(
    body: WhoScoredIdScanLeagueBody,
    db: Session = Depends(get_db),
):
    """Run WhoScored ID-only discovery for one league/season seed URL."""
    from backend.services.whoscored_id_scanner import LeagueScanSeed, WhoscoredIdScanner

    if body.provider != "whoscored":
        raise HTTPException(400, detail="Only provider='whoscored' is supported")
    try:
        scanner = WhoscoredIdScanner()
        result = scanner.scan_league(
            db,
            LeagueScanSeed(
                league_key_internal=body.league_key_internal,
                country=body.country,
                competition_name=body.competition_name,
                season=body.season,
                seed_url=body.seed_url,
                provider=body.provider,
                scan_matches=body.scan_matches,
                scan_teams=body.scan_teams,
                scan_stages=body.scan_stages,
                expected_teams=body.expected_teams,
            ),
        )
        return result.__dict__
    except ValueError as e:
        raise HTTPException(400, detail=str(e))
    except Exception as e:
        logger.exception("WhoScored ID scan failed")
        raise HTTPException(503, detail=f"WhoScored ID scan failed: {e}")


@router.post("/whoscored/id-scan/batch")
def whoscored_id_scan_batch_endpoint(
    body: WhoScoredIdScanBatchBody,
    db: Session = Depends(get_db),
):
    """Run WhoScored ID-only discovery for multiple league seed URLs."""
    from backend.services.whoscored_id_scanner import LeagueScanSeed, WhoscoredIdScanner

    scanner = WhoscoredIdScanner()
    results = []
    for league in body.leagues:
        if league.provider != "whoscored":
            results.append({"league_key_internal": league.league_key_internal, "ok": False, "error": "unsupported_provider"})
            continue
        try:
            result = scanner.scan_league(
                db,
                LeagueScanSeed(
                    league_key_internal=league.league_key_internal,
                    country=league.country,
                    competition_name=league.competition_name,
                    season=league.season,
                    seed_url=league.seed_url,
                    provider=league.provider,
                    scan_matches=league.scan_matches,
                    scan_teams=league.scan_teams,
                    scan_stages=league.scan_stages,
                    expected_teams=league.expected_teams,
                ),
            )
            results.append(result.__dict__)
        except Exception as e:
            logger.exception("WhoScored ID scan failed for %s", league.league_key_internal)
            results.append({"league_key_internal": league.league_key_internal, "ok": False, "error": str(e)})
    return {"results": results}


@router.get("/whoscored/id-scan/audit")
def whoscored_id_scan_audit_endpoint(
    league_key_internal: str | None = None,
    season: str | None = None,
    db: Session = Depends(get_db),
):
    """Audit WhoScored ID-only discovery completeness."""
    from backend.services.whoscored_id_scanner import audit_id_scan

    return audit_id_scan(db, league_key_internal=league_key_internal, season=season)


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
    from backend.scraper.sofascore import (
        LEAGUES as SOFASCORE_LEAGUE_IDS,
        batch_fetch_match_stats,
        batch_fetch_match_stats_for_season,
        fetch_season_events,
        get_cached_season_events,
        get_season_id,
        set_cached_season_events,
    )

    # Finished matches yang sudah punya record di MatchStatistics (xG ada atau sudah dicoba → skip)
    # Tetapi retry kalau xG masih null (Sofascore kadang update xG belakangan).
    already_done = {
        ms.match_id
        for ms in db.query(MatchStatistics.match_id).filter(MatchStatistics.home_xg.isnot(None)).all()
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
            # Id yang SUDAH tersimpan. Kolomnya bernama legacy dan berisi campuran
            # id ESPN & Sofascore, jadi scraper MEMBUKTIKANNYA dulu lewat
            # `/event/{id}` — bukan menebak dari panjang digit. Sebelumnya nilai
            # ini dibuang dan event-nya dicari ulang lewat nama+tanggal; untuk
            # liga yang pencarian namanya meleset, hasilnya baris statistik KOSONG.
            "known_event_id": m.sofascore_id,
        }
        for m in pending
    ]

    tournament_id = SOFASCORE_LEAGUE_IDS.get(league)
    season_id = None
    if tournament_id:
        try:
            season_id = get_season_id(tournament_id)
        except Exception as e:
            logger.warning(f"[BatchStats] {league}: tidak dapat season_id ({e}), fallback ke scheduled-events")

    if tournament_id and season_id:
        events = get_cached_season_events(tournament_id, season_id)
        if events is None:
            logger.info(f"[BatchStats] {league}: fetching fresh season event list")
            events = fetch_season_events(tournament_id, season_id, raise_on_challenge=True)
            if events:
                set_cached_season_events(tournament_id, season_id, events)
        else:
            logger.info(f"[BatchStats] {league}: using cached season event list")

        if events:
            results = batch_fetch_match_stats_for_season(
                tournament_id,
                season_id,
                match_inputs,
                events=events,
                raise_on_challenge=True,
            )
        else:
            results = batch_fetch_match_stats(
                match_inputs,
                raise_on_challenge=True,
            )
    else:
        results = batch_fetch_match_stats(
            match_inputs,
            raise_on_challenge=True,
        )

    saved = 0
    skipped_unfetched = 0
    for r in results:
        match_id = r["match_id"]
        # Baris `MatchStatistics` berfungsi sebagai penanda "sudah dicoba" —
        # `already_done` di atas men-skip match yang punya baris. Karena itu baris
        # HANYA boleh ditulis ketika responsnya benar-benar diterima. Menandai
        # kegagalan resolusi/jaringan akan MENGUNCI match itu dari batch
        # berikutnya selamanya; arah gagalnya sengaja dibuat aman.
        if not r.get("fetched"):
            skipped_unfetched += 1
            continue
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
    logger.info(
        f"[BatchStats] {league}: {saved}/{len(results)} matches saved"
        + (f" | {skipped_unfetched} tak ter-fetch → SENGAJA tak ditandai, bisa dicoba lagi"
           if skipped_unfetched else "")
    )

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
                        if fb_home.get("bench"):
                            ml.home_bench = _json.dumps(fb_home["bench"], ensure_ascii=False)
                        changed = True
                    if fb_away and fb_away.get("starting"):
                        ml.away_formation = fb_away.get("formation")
                        ml.away_starting  = _json.dumps(fb_away["starting"], ensure_ascii=False)
                        if fb_away.get("bench"):
                            ml.away_bench = _json.dumps(fb_away["bench"], ensure_ascii=False)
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


def _compute_venue_xg_from_stats(league: str, db: Session, season: str | None = None) -> int:
    """
    Dari finished matches suatu liga, hitung dan update TeamStats:
    - xg_home_pm / xga_home_pm / xg_away_pm / xga_away_pm  (dari MatchStatistics.home_xg)
    - var_goals_home / var_goals_away / var_goals_overall    (dari Match.home_score / away_score)
    Return jumlah tim yang di-update.

    Hanya agregasi match dalam window musim (default musim berjalan) dan tulis
    ke baris TeamStats musim itu — tidak mencampur / menimpa musim lain.
    """
    import statistics
    from collections import defaultdict
    from backend.scraper.espn import season_date_bounds

    season = season or canonical_season(league)
    _s_start, _s_end = season_date_bounds(season)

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
        "Baník Ostrava":        "Banik Ostrava",
        "Mladá Boleslav":       "Mlada Boleslav",
        "FC Zlín":              "FC Zlin",
        # ── Ligue 2 (France) ──
        "Saint-Étienne":        "Saint-Etienne",
        "Annecy":               "Annecy FC",
        "Boulogne":             "US Boulogne Côte-d'Opale",
        "Dunkerque":            "USL Dunkerque",
        "Grenoble":             "Grenoble Foot 38",
        "Pau":                  "Pau FC",
        "Red Star FC 93":       "Red Star FC",
        "Rodez Aveyron":        "Rodez AF",
        "Stade Laval":          "Stade Lavallois",
        "AS Nancy Lorraine":    "Nancy",
        # ── HNL (Croatia) ──
        "HNK Rijeka":           "Rijeka",
        # ── Swiss Super League ──
        "BSC Young Boys":          "Young Boys",
        "FC St. Gallen 1879":      "St. Gallen",
        "Grasshopper Club Zürich": "Grasshoppers",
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

    # ── 1. xG venue split dari MatchStatistics (window musim) ─────────────────
    ms_rows = (
        db.query(Match, MatchStatistics)
        .join(MatchStatistics, Match.id == MatchStatistics.match_id)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.match_date >= _s_start,
            Match.match_date <= _s_end,
            MatchStatistics.home_xg.isnot(None),
        )
        .all()
    )

    team_xg: dict[str, dict] = defaultdict(lambda: {
        "overall_xg": [], "overall_xga": [],
        "home_xg": [], "home_xga": [], "away_xg": [], "away_xga": []
    })
    for match, ms in ms_rows:
        team_xg[match.home_team]["overall_xg"].append(ms.home_xg)
        team_xg[match.home_team]["overall_xga"].append(ms.away_xg)
        team_xg[match.away_team]["overall_xg"].append(ms.away_xg)
        team_xg[match.away_team]["overall_xga"].append(ms.home_xg)
        team_xg[match.home_team]["home_xg"].append(ms.home_xg)
        team_xg[match.home_team]["home_xga"].append(ms.away_xg)
        team_xg[match.away_team]["away_xg"].append(ms.away_xg)
        team_xg[match.away_team]["away_xga"].append(ms.home_xg)

    # ── 2. var_goals dari actual goals di match history (window musim) ────────
    goal_rows = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.match_date >= _s_start,
            Match.match_date <= _s_end,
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
    # Tulis hanya ke baris musim ini (jangan timpa baris musim lain)
    all_ts = db.query(TeamStats).filter(
        TeamStats.league == ts_league, TeamStats.season == season
    ).all()
    ts_map = {t.team_name: t for t in all_ts}
    ts_names = list(ts_map.keys())

    def _avg(lst, min_n: int = 1):
        """Mean hanya bila sampelnya cukup; kalau tidak → None (bukan angka).

        None di sini BUKAN kehilangan data: rantai λ jatuh ke `xg_per_match`
        musim penuh yang sumbernya independen (Understat/TSDL/Sofascore season),
        jadi yang hilang cuma pemisahan venue — bukan estimasi xG-nya.
        """
        if not lst or len(lst) < min_n:
            return None
        return round(sum(lst) / len(lst), 3)

    def _var(lst):
        return round(statistics.variance(lst), 3) if len(lst) >= 2 else None

    all_team_names = set(team_xg.keys()) | set(team_goals.keys())
    updated = 0
    thin_xg_suppressed = 0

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

        # xG venue split — sampel tipis TIDAK diterbitkan sebagai rate musim.
        if xg:
            _n = _MIN_VENUE_XG_MATCHES
            for _bucket in ("overall_xg", "home_xg", "away_xg"):
                if 0 < len(xg.get(_bucket, [])) < _n:
                    thin_xg_suppressed += 1
            # `sc_*` juga ditulis NON-DESTRUKTIF. Dulu `_avg()` mengembalikan None
            # saat sampel < `_n`, lalu menulisnya → MENGHAPUS nilai sah yang berasal
            # dari sumber lain (mis. scrape season-stats / run match-xg sebelumnya).
            # Terukur 2026-10-14: satu run `compute-xg-all` menghapus 8+ nilai
            # `sc_xg_per_match` Tier B dan menjatuhkan coverage SuperLiga
            # (OFK Beograd, cuma 1 laga ber-xG) dari 100% → 92.9%.
            _sc_xg, _sc_xga = _avg(xg.get("overall_xg", []), _n), _avg(xg.get("overall_xga", []), _n)
            if _sc_xg is not None:
                ts.sc_xg_per_match = _sc_xg
            if _sc_xga is not None:
                ts.sc_xga_per_match = _sc_xga
            # Kolom venue punya BEBERAPA penulis (match-stats Sofascore di sini, plus
            # TSDL/Understat/WhoScored di jalur lain). Menulis `None` saat sampel
            # tipis akan MENGHAPUS nilai sah dari penulis lain — jadi venue hanya
            # ditulis bila benar-benar terhitung; kalau tidak, nilai lama dibiarkan.
            _home_xg, _home_xga = _avg(xg.get("home_xg", []), _n), _avg(xg.get("home_xga", []), _n)
            _away_xg, _away_xga = _avg(xg.get("away_xg", []), _n), _avg(xg.get("away_xga", []), _n)
            # Aturan pemilik kolom venue (lihat `_venue_column_owner`): match-stats
            # Sofascore pemiliknya di Tier A/B; di Tier C venue milik TSDL, jadi di
            # sini hanya MENGISI nilai kosong. Non-pemilik tak boleh menimpa.
            _venue_fill_only = _venue_write_is_fill_only(league, "sofascore")
            _wrote_home = _wrote_away = False
            for _field, _value, _side in (
                ("xg_home_pm", _home_xg, "home"),
                ("xga_home_pm", _home_xga, "home"),
                ("xg_away_pm", _away_xg, "away"),
                ("xga_away_pm", _away_xga, "away"),
            ):
                if _value is None:
                    continue
                if _venue_fill_only and getattr(ts, _field, None) is not None:
                    continue
                setattr(ts, _field, _value)
                if _side == "home":
                    _wrote_home = True
                else:
                    _wrote_away = True
            # Jumlah laga yang membentuk rata-rata di atas. Wajib disimpan, bukan
            # dihitung ulang saat baca: window musimnya (`season_date_bounds`)
            # ditentukan DI SINI, dan menghitung ulangnya di jalur baca akan
            # melahirkan dua sumber kebenaran untuk satu angka. Ikut ditahan saat
            # venue-nya tidak ditulis, agar penghitung tetap menggambarkan nilainya.
            if _wrote_home:
                ts.xg_home_matches = len(xg.get("home_xg", [])) or None
            if _wrote_away:
                ts.xg_away_matches = len(xg.get("away_xg", [])) or None

        # variance dari actual goals
        home_goals = gls.get("home", [])
        away_goals = gls.get("away", [])
        all_goals  = home_goals + away_goals
        if home_goals:
            ts.var_goals_home = _var(home_goals)
            # Ukuran sampel varians venue WAJIB ikut disimpan: tanpa itu
            # `shrink_nb_variance` tak bisa menilai seberapa tipis angkanya, dan
            # pembaca terpaksa jatuh ke `var_goals_overall` (scope-mixing).
            ts.var_goals_home_matches = len(home_goals)
        if away_goals:
            ts.var_goals_away = _var(away_goals)
            ts.var_goals_away_matches = len(away_goals)
        if all_goals:
            ts.var_goals_overall = _var(all_goals)

        updated += 1

    if thin_xg_suppressed:
        logger.info(
            f"[BatchStats] {league}: {thin_xg_suppressed} agregat xG ditahan "
            f"(sampel < {_MIN_VENUE_XG_MATCHES} laga) → λ pakai xg_per_match musim penuh"
        )
    db.commit()

    # The season-level SofaScore endpoint has no xG fields. Match statistics
    # are the provider-owned xG source, so publish their aggregate as a new
    # canonical snapshot after the legacy materialization is complete.
    xg_snapshot_result = {"persisted": 0, "snapshot_ids": [], "unmapped": []}
    try:
        from uuid import uuid4
        from backend.services.team_stat_ingestion_service import (
            persist_sofascore_match_xg_snapshots,
        )

        latest_covered_match = max(
            (match.match_date for match, _ in ms_rows if match.match_date is not None),
            default=None,
        )
        xg_snapshot_result = persist_sofascore_match_xg_snapshots(
            db,
            league=league,
            season=season,
            team_stats_league=ts_league,
            ingestion_run_id=f"sofascore-match-xg:{league}:{uuid4().hex}",
            coverage_end_at=latest_covered_match,
        )
        db.commit()
    except Exception as snapshot_error:
        db.rollback()
        logger.warning(
            "[BatchStats] canonical SofaScore xG snapshot failed for %s: %s",
            league,
            snapshot_error,
        )
    logger.info(
        f"[BatchStats] Updated {updated} teams in {league} "
        f"(xG overall/venue split + var_goals; "
        f"canonical_xg_snapshots={xg_snapshot_result.get('persisted', 0)})"
    )
    return updated



@router.get("/players/detail")
def get_player_detail(
    name: str,
    team: str | None = None,
    player_id: str | None = None,
    db: Session = Depends(get_db),
):
    """Detail satu pemain (FotMob) by player_id (primary) atau nama (fallback fuzzy).
    Return: info+traits, ringkasan musim, season stats (value+per90+percentile), match log, shotmap."""
    import json as _json
    from difflib import SequenceMatcher

    def _norm(s):
        return (s or "").lower().strip()

    best = None
    br = 0.0

    # Primary: exact fotmob player_id lookup
    if player_id:
        best = db.query(PlayerStats).filter(
            PlayerStats.player_id == player_id,
            PlayerStats.source == "fotmob",
        ).first()
        if best:
            br = 1.0

    # Fallback: fuzzy name match
    if not best:
        nn = _norm(name)
        rows = db.query(PlayerStats).filter(PlayerStats.source == "fotmob").all()
        for r in rows:
            sc = SequenceMatcher(None, nn, _norm(r.player_name)).ratio()
            if nn and (nn in _norm(r.player_name) or _norm(r.player_name) in nn):
                sc = max(sc, 0.9)
            if sc >= 0.8 and team:
                t = _norm(r.team_name)
                if t and (t == _norm(team) or _norm(team) in t or t in _norm(team)):
                    sc += 0.05
            if sc > br:
                best, br = r, sc

    if not best or br < 0.86:
        detail = f"Player '{name}' (ID: {player_id or '?'}) tidak ada di PlayerStats"
        raise HTTPException(status_code=404, detail=detail)

    def _pj(s):
        try:
            return _json.loads(s) if s else None
        except Exception:
            return None

    base = {c.name: getattr(best, c.name) for c in PlayerStats.__table__.columns
            if not c.name.endswith("_json")}
    return {
        **base,
        "season_stats":   _pj(best.season_stats_json) or {},
        "recent_matches": _pj(best.recent_matches_json) or [],
        "shotmap":        _pj(best.shotmap_json) or [],
        "info":           _pj(best.info_json) or {},
    }


@router.get("/match/{match_id}/ws-stats")
def get_ws_team_stats(match_id: int, scope: str = "Overall", db: Session = Depends(get_db)):
    """WhoScored team comparison stats untuk match (from whoscored_wc2026_teams.json).

    JSON v2 structure: teams[name][scope] → record.
    scope param: Overall (default) | Home | Away

    Return: {home_team, away_team, home: {Overall:{}, Home:{}, Away:{}}, away: {...}}
    home/away bisa None kalau tim tidak ada di dataset.
    """
    import json as _json
    from pathlib import Path

    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match tidak ditemukan")

    ws_file = Path(__file__).parents[2] / "whoscored_wc2026_teams.json"
    if not ws_file.exists():
        return {"match_id": match_id, "home_team": match.home_team,
                "away_team": match.away_team, "home": None, "away": None,
                "error": "whoscored_wc2026_teams.json not found"}

    with ws_file.open() as f:
        ws_data = _json.load(f)

    teams = ws_data.get("teams", {})
    fmt_v2 = ws_data.get("format_version", 1) >= 2

    # ESPN → WhoScored name aliases
    _ALIAS = {
        "United States":        "USA",
        "Türkiye":              "Turkiye",
        "South Korea":          "Republic of Korea",
        "Bosnia-Herzegovina":   "Bosnia and Herzegovina",
        "IR Iran":              "Iran",
        "Bosnia and Herzegovina": "Bosnia and Herzegovina",
        "DR Congo":             "DR Congo",
        "Ivory Coast":          "Ivory Coast",
    }

    def _lookup(espn_name: str):
        ws_name = _ALIAS.get(espn_name, espn_name)
        team_data = teams.get(ws_name)
        if team_data is None:
            return None, None, ws_name
        if fmt_v2:
            # v2: {scope: record} — return requested scope as primary + all scopes
            primary = team_data.get(scope) or team_data.get("Overall")
            return primary, team_data, ws_name
        else:
            # v1 backward compat: flat record
            return team_data, {"Overall": team_data}, ws_name

    home_rec, home_all, home_ws = _lookup(match.home_team)
    away_rec, away_all, away_ws = _lookup(match.away_team)

    return {
        "match_id":    match_id,
        "home_team":   match.home_team,
        "away_team":   match.away_team,
        "home_ws":     home_ws,
        "away_ws":     away_ws,
        "scope":       scope,
        # primary scope (for backward compat with frontend using .home / .away)
        "home":        home_rec,
        "away":        away_rec,
        # all scopes available (new)
        "home_scopes": home_all,
        "away_scopes": away_all,
        "scraped_at":  ws_data.get("scraped_at"),
        "sources":     ws_data.get("sources", []),
        "format_version": ws_data.get("format_version", 1),
    }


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
            .filter(PlayerStats.source == "fotmob")   # FOTMOB-ONLY
            .filter(or_(*filters))
            .order_by(PlayerStats.avg_rating.desc())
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


def _run_player_stats_scrape_fotmob(match_id: int, task_id: str | None = None):
    """Background task: scrape player stats dari FotMob player profile pages.

    Dua langkah berurutan — keduanya pakai data lineup DB (FotMobMatchLineupPlayer)
    sehingga TIDAK perlu Playwright match-page (safe pre-match & post-match):

    (1) PlayerStats (source='fotmob') — season stats; join read-path predict by nama.
    (2) FotMobMatchPlayerStats (source='fotmob_player_profile') — season context per
        player, keyed by (match_id, player_id); dipakai audit + UI match graph.

    Alur lama (scrape_match_by_teams → Playwright → lineup from scratch) tetap
    berjalan sebagai fallback bila FotMobMatchLineupPlayer untuk match ini kosong."""
    import time as _t
    from backend.models.database import FotMobMatchLineupPlayer, SessionLocal
    from backend.scraper.fotmob_player import fetch_player_stats, save_player_record
    from backend.services.fotmob_player_stats_service import scrape_player_stats_from_profiles_for_match

    db = SessionLocal()
    try:
        match = db.query(Match).filter(Match.id == match_id).first()
        if not match:
            if task_id in _player_tasks:
                _player_tasks[task_id].update(status="error", error="match not found")
            return

        # Cek apakah lineup sudah ada di DB (lebih efisien — hindari Playwright)
        lineup_rows = db.query(FotMobMatchLineupPlayer).filter(
            FotMobMatchLineupPlayer.match_id == str(match_id)
        ).all()

        if lineup_rows:
            pid_team = {
                str(r.fotmob_player_id): (match.home_team if r.side == "home" else match.away_team)
                for r in lineup_rows if r.fotmob_player_id
            }
        else:
            # Fallback: scrape lineup dari FotMob match page (Playwright)
            from backend.scraper.fotmob_match import scrape_match_by_teams
            res = scrape_match_by_teams(match.home_team, match.away_team, match.match_date)
            lus = (res or {}).get("lineups") or {}
            pid_team = {}
            for side, tname in (("home", match.home_team), ("away", match.away_team)):
                s = lus.get(side) or {}
                for grp in ("starting", "bench", "missing"):
                    for p in (s.get(grp) or []):
                        if p.get("player_id") and p["player_id"] not in pid_team:
                            pid_team[p["player_id"]] = tname

        pids = list(pid_team.keys())
        if not pids:
            logger.warning(f"[PlayerStats] match {match_id}: lineup kosong")
            if task_id in _player_tasks:
                _player_tasks[task_id].update(
                    status="done", saved=0,
                    note="Lineup belum tersedia — scrape lineup dulu via /scrape/fotmob/lineup/{match_id}",
                )
            return

        # ── Langkah 1: PlayerStats (season, source='fotmob') ─────────────────
        saved = 0
        profiles: dict[str, dict] = {}
        for i, pid in enumerate(pids):
            rec = fetch_player_stats(int(pid))
            if rec:
                rec["team_name"] = pid_team.get(pid) or rec.get("team_name")
                profiles[str(pid)] = rec
                if save_player_record(rec, db):
                    saved += 1
            if i < len(pids) - 1:
                _t.sleep(0.8)
        db.commit()
        logger.info(f"[PlayerStats] match {match_id}: PlayerStats {saved}/{len(pids)} disimpan")

        # ── Langkah 2: FotMobMatchPlayerStats dari profiles yang sudah di-fetch ──
        profile_result = scrape_player_stats_from_profiles_for_match(
            db, match_id, mode="missing_only", delay_seconds=0,
        )
        logger.info(f"[PlayerStats] match {match_id}: FotMobMatchPlayerStats "
                    f"{profile_result.get('player_stats_rows_inserted')} inserted / "
                    f"{profile_result.get('player_stats_rows_updated')} updated")

        if task_id in _player_tasks:
            _player_tasks[task_id].update(
                status="done",
                saved=saved,
                source="fotmob",
                match_player_stats=profile_result.get("players_found", 0),
            )
    except Exception as e:
        logger.error(f"[PlayerStats] FotMob error match {match_id}: {e}", exc_info=True)
        if task_id in _player_tasks:
            _player_tasks[task_id].update(status="error", error=str(e))
    finally:
        db.close()


def _run_player_stats_scrape(match_id: int, task_id: str | None = None):
    """
    [DORMANT — digantikan _run_player_stats_scrape_fotmob] Background task:
    WhoScored per tim (WHOSCORED_TEAMS auto-lookup) → upsert.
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


_WS_PLAYER_FIELDS = (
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
)


def _upsert_ws_players(db, players: list[dict], league: str, season_label: str, team_name: str) -> int:
    """Upsert daftar pemain WhoScored ke PlayerStats (source=whoscored), keyed by player_id."""
    from datetime import datetime as _dt
    upserted = 0
    for pd in players:
        pid = pd.get("player_id")
        if not pid:
            continue
        existing = db.query(PlayerStats).filter(
            PlayerStats.player_id == pid,
            PlayerStats.league == league,
            PlayerStats.season == season_label,
            PlayerStats.source == "whoscored",
        ).first()
        if not existing:
            existing = PlayerStats(
                player_id=pid, league=league, season=season_label, source="whoscored",
            )
            db.add(existing)
        for field in _WS_PLAYER_FIELDS:
            val = pd.get(field)
            if val is not None:
                setattr(existing, field, val)
        existing.team_name = team_name  # nama tim dari roster (lebih bersih dari truncated WS name)
        if not existing.player_name:
            existing.player_name = pd.get("player_name") or f"Player {pid}"
        existing.scraped_at = _dt.utcnow()
        upserted += 1
    db.commit()
    return upserted


def _run_whoscored_league_scrape(task_id: str, league: str, season: str | None = None):
    """
    Background: scrape seluruh skuad satu liga (single browser session via
    scrape_whoscored_league) → upsert PlayerStats. Update progress di _ws_league_tasks.
    """
    from backend.models.database import SessionLocal
    from backend.scraper.whoscored import scrape_whoscored_league, WHOSCORED_TEAMS

    db = SessionLocal()
    try:
        season_label = season or canonical_season(league)
        if task_id in _ws_league_tasks:
            _ws_league_tasks[task_id]["season"] = season_label

        # Reverse map id→nama-bagus (key WHOSCORED_TEAMS), fallback ke nama hasil discovery.
        id_to_name: dict[int, str] = {}
        for k, (tid, _slug) in WHOSCORED_TEAMS.items():
            id_to_name.setdefault(tid, k)

        def _progress(done: int, total: int, current: str | None):
            if task_id in _ws_league_tasks:
                _ws_league_tasks[task_id].update(done=done, total=total, current=current)

        result = scrape_whoscored_league(league, progress_cb=_progress)

        saved_total = 0
        for team in result.get("teams", []):
            team_name = id_to_name.get(team["id"], team.get("name") or f"team-{team['id']}")
            saved_total += _upsert_ws_players(db, team.get("players", []), league, season_label, team_name)

        if task_id in _ws_league_tasks:
            _ws_league_tasks[task_id].update(
                status="partial" if result.get("partial") else "done",
                saved=saved_total,
                teams_scraped=result.get("scraped", 0),
                total=result.get("total", 0),
                failed=result.get("failed", []),
                reason=result.get("reason"),
                current=None,
            )
        logger.info(f"[WhoScored/League] '{league}' selesai: {saved_total} pemain disimpan "
                    f"({result.get('scraped')}/{result.get('total')} tim)")
    except Exception as e:
        logger.error(f"[WhoScored/League] Error liga '{league}': {e}", exc_info=True)
        if task_id in _ws_league_tasks:
            _ws_league_tasks[task_id].update(status="error", reason=str(e))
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
            # Sofascore timestamps are normalized to the DB's WIB-naive
            # contract by the scraper; refresh the kickoff when an existing
            # row was created by the old UTC-naive path.
            if f.get("match_date") is not None:
                existing.match_date = f["match_date"]
            existing.home_score = f.get("home_score")
            existing.away_score = f.get("away_score")
            _persist_fixture_competition_context(db, existing, f)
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
                by_teams.home_team_espn_id = f.get("home_team_espn_id") or by_teams.home_team_espn_id
                by_teams.away_team_espn_id = f.get("away_team_espn_id") or by_teams.away_team_espn_id
                _persist_fixture_competition_context(db, by_teams, f)
                updated += 1
            else:
                created = Match(
                    sofascore_id = sc_id,
                    home_team    = f["home_team"],
                    away_team    = f["away_team"],
                    home_team_espn_id = f.get("home_team_espn_id"),
                    away_team_espn_id = f.get("away_team_espn_id"),
                    match_date   = f.get("match_date"),
                    league       = f["league"],
                    league_id    = f.get("league_id", ""),
                    season       = f.get("season", ""),
                    status       = f["status"],
                    home_score   = f.get("home_score"),
                    away_score   = f.get("away_score"),
                )
                db.add(created)
                db.flush()
                _persist_fixture_competition_context(db, created, f)
                saved += 1
    db.commit()
    logger.info(f"[Sofascore Fixtures] {league}: {saved} baru, {updated} diperbarui")


def _resolve_placeholder_names(db: Session, existing: "Match", f: dict) -> None:
    """Saat ESPN mengisi nama placeholder knockout (mis. 'Group A 2nd Place' → 'South
    Africa'), update nama display DAN re-point canonical_team_id ke identitas tim asli.

    Fix bug: dulu hanya nama display yang diupdate, `canonical_team_id` tetap nunjuk
    placeholder yatim (yang tak punya mapping provider) → panel Stats Tim & graph
    governance kena WHOSCORED_TEAM_MAPPING_REQUIRED meski datanya ada. Re-resolve pakai
    best_canonical_id_for_name (pilih canonical dgn verified-mapping terbanyak → identitas
    tim sungguhan di atas placeholder/duplikat).
    """
    _svc = None
    for side in ("home", "away"):
        if not _PLACEHOLDER_RE.search(getattr(existing, f"{side}_team") or ""):
            continue
        real = f[f"{side}_team"]
        setattr(existing, f"{side}_team", real)
        if real and not _PLACEHOLDER_RE.search(real):
            if _svc is None:
                from backend.services.team_identity_service import TeamIdentityService
                _svc = TeamIdentityService(db)
            cid = _svc.best_canonical_id_for_name(real)
            if cid is not None:
                setattr(existing, f"{side}_canonical_team_id", cid)


def _upsert_espn_match(db: Session, f: dict, anchors: dict[str, str], *, context: str = ""):
    """Upsert SATU fixture ESPN. Satu jalur tulis untuk ketiga pemanggil.

    Dulu loop ini disalin tiga kali (`_save_espn_upcoming_only`,
    `_save_espn_fixtures`, `_save_espn_fixtures_nt`) — memasang guard nama di
    tiga tempat berarti tiga sumber kebenaran yang bisa drift, dan yang terlewat
    akan diam-diam tetap melahirkan pecahan nama.

    `anchors` dari `build_team_name_anchors` (lihat `team_name_registry`): nama
    yang MASUK dipetakan ke nama yang sudah mapan untuk `espn_team_id` yang sama,
    sehingga pergantian label provider tak memecah riwayat klub. Nama baris yang
    SUDAH ADA tidak pernah ditulis ulang di sini — menyembuhkan pecahan lama
    adalah tugas `merge_split_team_names.py` yang ber-allow-list.
    """
    espn_id = f["espn_id"]
    home_tid, away_tid = f.get("home_team_espn_id"), f.get("away_team_espn_id")
    home_name = stable_team_name(anchors, home_tid, f["home_team"], context=context)
    away_name = stable_team_name(anchors, away_tid, f["away_team"], context=context)

    existing = db.query(Match).filter(Match.sofascore_id == espn_id).first()
    if existing:
        # Resolve placeholder team names when ESPN returns the real name
        _resolve_placeholder_names(db, existing, f)
        # ESPN mempertahankan event ID saat kickoff di-reschedule. Karena itu ID
        # yang sama bukan alasan untuk mempertahankan waktu lama: refresh harus
        # menjadikan `match_date` provider sebagai sumber kebenaran terbaru.
        if f.get("match_date") is not None:
            existing.match_date = f["match_date"]
        existing.status = f["status"]
        existing.home_score = f.get("home_score")
        existing.away_score = f.get("away_score")
        # Mengisi id tim yang hilang di sinilah yang MEMPERSENJATAI guard untuk
        # scrape berikutnya (kolom ini 0/42.381 terisi per 2026-08-05).
        existing.home_team_espn_id = home_tid or existing.home_team_espn_id
        existing.away_team_espn_id = away_tid or existing.away_team_espn_id
        _persist_fixture_competition_context(db, existing, f)
        return existing

    # Nama yang sudah dinormalisasi membuat pencocokan ini KENA pada baris yang
    # ada alih-alih melahirkan duplikat saat provider berganti label.
    #
    # Window ±12 jam, BUKAN datetime eksak: pencocokan eksak itulah yang selama
    # ini meloloskan 672 baris ganda (605 di antaranya berselisih tepat 7,0 jam —
    # satu sumber menulis UTC, satu WIB). Dua tim yang sama tak mungkin bertanding
    # dua kali dalam 12 jam, jadi window ini tak bisa menyatukan dua pertandingan
    # yang berbeda; sebaliknya, fixture yang jadwalnya digeser beberapa jam kini
    # meng-UPDATE baris yang ada alih-alih melahirkan baris kedua.
    _md = f.get("match_date")
    by_teams_q = db.query(Match).filter(
        Match.home_team == home_name,
        Match.away_team == away_name,
        Match.league == f["league"],
    )
    if _md is not None:
        by_teams_q = by_teams_q.filter(
            Match.match_date >= _md - timedelta(hours=12),
            Match.match_date <= _md + timedelta(hours=12),
        )
    else:
        by_teams_q = by_teams_q.filter(Match.match_date.is_(None))
    by_teams = by_teams_q.first()
    if by_teams:
        by_teams.sofascore_id = espn_id
        # Jalur fallback ini juga menangani fixture lama tanpa ESPN ID. Terapkan
        # waktu terbaru agar reschedule tidak meninggalkan jadwal stale hanya
        # karena fixture awal berasal dari sumber atau skema lama.
        if f.get("match_date") is not None:
            by_teams.match_date = f["match_date"]
        by_teams.status = f["status"]
        by_teams.home_score = f.get("home_score")
        by_teams.away_score = f.get("away_score")
        by_teams.home_team_espn_id = home_tid or by_teams.home_team_espn_id
        by_teams.away_team_espn_id = away_tid or by_teams.away_team_espn_id
        _persist_fixture_competition_context(db, by_teams, f)
        return by_teams

    created = Match(
        sofascore_id=espn_id,
        home_team=home_name,
        away_team=away_name,
        home_team_espn_id=home_tid,
        away_team_espn_id=away_tid,
        match_date=f.get("match_date"),
        league=f["league"],
        league_id=f.get("league_id"),
        season=f.get("season"),
        status=f["status"],
        home_score=f.get("home_score"),
        away_score=f.get("away_score"),
    )
    db.add(created)
    db.flush()
    _persist_fixture_competition_context(db, created, f)
    return created


def _persist_fixture_competition_context(db: Session, match: Match, fixture: dict) -> None:
    # Repair legacy display labels when this fixture is refreshed. Preserve
    # the provider payload passed to append-only observation ingestion.
    if match.league == "K League 1":
        from backend.services.match_season_service import normalized_match_season
        normalized = normalized_match_season(match.league, fixture.get("season") or match.season)
        if normalized:
            match.season = normalized
    try:
        from backend.services.competition_state_ingestion import (
            persist_fixture_competition_evidence,
        )
        result = persist_fixture_competition_evidence(db, match, fixture)
        if result.get("applicable") and not result.get("captured"):
            logger.warning(
                "[%s competition-state] evidence not captured for match_id=%s: %s",
                fixture.get("provider") or "fixture",
                match.id,
                result.get("reason_codes") or [],
            )
    except Exception as exc:
        # The fixture itself remains durable during an additive schema rollout.
        logger.warning(
            "[%s competition-state] persistence failed for match_id=%s: %s",
            fixture.get("provider") or "fixture", match.id, exc,
        )
    try:
        from backend.services.domestic_cup_ingestion_service import (
            persist_fixture_domestic_cup_evidence,
        )
        persist_fixture_domestic_cup_evidence(db, match, fixture)
    except Exception as exc:
        # Fixture ingestion must remain available while an operator is applying
        # the additive context migration. The missing context is visible later
        # as an advisory rather than losing the match itself.
        logger.warning(
            "[%s context] competition context persistence failed for match_id=%s: %s",
            fixture.get("provider") or "fixture", match.id, exc,
        )


def _save_espn_upcoming_only(league: str, db: Session, days_ahead: int | None = None):
    """Simpan upcoming fixtures dari ESPN ke DB + update status match kemarin yang sudah selesai."""
    ahead = days_ahead if days_ahead is not None else (60 if league in ESPN_CUP_LEAGUES else 45)
    upcoming = espn_scrape_fixtures(league, days_ahead=ahead)
    # Fetch 2 hari ke belakang agar match kemarin yang baru selesai ikut ter-update
    past = espn_scrape_past(league, days_back=2)
    anchors = build_team_name_anchors(db, league)
    for f in upcoming + past:
        _upsert_espn_match(db, f, anchors, context=league)
    db.commit()


def _save_espn_fixtures(league: str, db: Session):
    """Simpan upcoming fixtures + past results dari ESPN ke DB."""
    # Cup/knockout: jadwal lebih jarang, pakai window lebih lebar.
    # 14/30 → 45/60 (2026-08-01): window lama memotong jadwal di tengah pekan
    # kompetisi (RPL 17 fixture di DB vs 63 yang ESPN sanggup kembalikan).
    # Angka cup dinaikkan bersamaan supaya invarian "cup lebih lebar dari liga"
    # tidak terbalik — 30 < 45 akan menyempitkan cup diam-diam.
    ahead = 60 if league in ESPN_CUP_LEAGUES else 45
    upcoming = espn_scrape_fixtures(league, days_ahead=ahead)
    past = espn_scrape_past(league, days_back=60)
    all_matches = upcoming + past

    # Anchor nama per-LIGA (klub hanya main di kompetisinya sendiri).
    anchors = build_team_name_anchors(db, league)
    for f in all_matches:
        _upsert_espn_match(db, f, anchors, context=league)
    db.commit()


def _save_sofascore_fixtures_fallback(league: str, db: Session) -> int:
    """Fallback fixture untuk liga yang slug ESPN-nya MATI (400 permanen).

    NAMA fungsi ini sengaja dibedakan dari `_save_sofascore_fixtures` (jalur
    Sofascore umum, dipakai `POST /scrape/sofascore/fixtures`). Keduanya sempat
    bernama sama pada 2026-08-05 → definisi kedua MENUTUPI yang pertama dan
    endpoint itu diam-diam menjalankan fallback ini.

    Kenapa perlu: 5 liga Tier B kehilangan aliran fixture karena ESPN tak melayani
    negaranya (terverifikasi 2026-08-05) — SuperLiga sudah main sejak 19 Jul, HNL
    sejak 1 Agu, K League 1 sedang tengah musim, sementara Ekstraklasa & Egyptian
    Premier League tak pernah punya satu pun match di DB. Statistik timnya SEHAT dan
    masih di-update (itu sebabnya mereka Tier B) — yang hilang cuma pertandingannya,
    sehingga model siap tapi tak ada yang bisa diprediksi.

    Sofascore dipilih karena SUDAH jadi sumber stats liga-liga ini, jadi nama timnya
    berasal dari kamus yang sama dengan `TeamStats` — justru lebih selaras daripada
    ESPN (yang perlu `_TEAM_NAME_MAP`). Terverifikasi: K League 12/12 nama cocok,
    HNL 9/10, SuperLiga 13/14; yang meleset adalah tim promosi yang memang belum
    punya stats, bukan beda format.

    Menulis lewat kontrak yang SAMA dengan `_save_espn_fixtures` (dedup by ID lalu
    by teams+tanggal), sehingga bila ESPN suatu saat melayani liga ini lagi, match
    yang sama akan ke-match by teams+date dan hanya di-update — bukan jadi baris
    kedua. `Match.sofascore_id` memang menyimpan ID ESPN untuk liga lain (penamaan
    legacy), dan mencampur ID dua sumber sudah terjadi sejak lama di kolom itu;
    yang menjaga integritas adalah dedup by teams+date, bukan asal ID-nya.
    """
    from backend.scraper.sofascore import scrape_league_fixtures as _sofa_fx
    rows = _sofa_fx(league, days_ahead=45, days_back=60)
    if not rows:
        logger.info(f"[SofaFixture] {league}: 0 fixture (musim belum dibuat / off-season)")
        return 0

    saved = 0
    for f in rows:
        sid = str(f.get("sofascore_id") or "").strip()
        existing = db.query(Match).filter(Match.sofascore_id == sid).first() if sid else None
        if existing:
            if f.get("match_date") is not None:
                existing.match_date = f["match_date"]
            existing.status = f["status"]
            existing.home_score = f.get("home_score")
            existing.away_score = f.get("away_score")
            continue
        by_teams = db.query(Match).filter(
            Match.home_team == f["home_team"],
            Match.away_team == f["away_team"],
            Match.league == f["league"],
            Match.match_date == f.get("match_date"),
        ).first()
        if by_teams:
            if not by_teams.sofascore_id and sid:
                by_teams.sofascore_id = sid
            by_teams.status = f["status"]
            by_teams.home_score = f.get("home_score")
            by_teams.away_score = f.get("away_score")
        else:
            db.add(Match(
                sofascore_id=sid or None,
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
            saved += 1
    db.commit()
    logger.info(f"[SofaFixture] {league}: {len(rows)} fixture diproses, {saved} baru")
    return saved


def _save_espn_fixtures_nt(competition: str, db: Session):
    """Simpan upcoming fixtures + past results NT dari ESPN ke DB.

    Pakai window lebih lebar dari domestic league:
    - 60 hari ke depan (WC group stage + knockouts ~38 hari)
    - 60 hari ke belakang (agar recent qualifier/friendly hasil ter-update)
    Setelah semua kompetisi diproses, caller harus panggil recompute_nt_stats(db).
    """
    upcoming = espn_scrape_fixtures(competition, days_ahead=60)
    past = espn_scrape_past(competition, days_back=60)

    # Anchor nama lingkup GLOBAL (league=None), bukan per-kompetisi: satu timnas
    # main di Nations League, WC Qualifiers, DAN Friendlies sekaligus, jadi anchor
    # per-kompetisi justru akan MENAMBAH pecahan alih-alih mencegahnya.
    anchors = build_team_name_anchors(db, None)
    for f in upcoming + past:
        _upsert_espn_match(db, f, anchors, context=competition)
    db.commit()


# ESPN → Sofascore search name overrides.
# Hanya diperlukan ketika exact match DAN partial match gagal di Sofascore.
# Jangan tambah mapping kalau Sofascore bisa temukan via partial/fallback.
# Tested via /api/v1/search/teams?q={name} (2025-06).
_NT_NAME_MAP: dict[str, str] = {
    # NOT FOUND tanpa mapping
    "Ivory Coast":            "Côte d'Ivoire",    # Sofascore: "Côte d'Ivoire"
    "United States":          "USA",              # Sofascore: "USA"
    "Republic of Ireland":    "Ireland",          # Sofascore: "Ireland"
    "Bosnia and Herzegovina": "Bosnia & Herzegovina",
    "Bosnia-Herzegovina":     "Bosnia & Herzegovina",
    "Kyrgyz Republic":        "Kyrgyzstan",       # "Kyrgyz Republic" NOT FOUND
    # Ambiguous tanpa mapping (returns wrong team di pool[0])
    "Congo":                  "Congo Republic",   # "Congo" search → DR Congo pertama
    # St. abbreviation — search returns club teams, bukan NT
    "St. Martin":             "Saint Martin",
    # TIDAK perlu mapping (langsung jalan):
    # "Türkiye"  — Sofascore pakai "Türkiye", exact match ✓ (mapping ke "Turkey" justru BROKEN)
    # "Curaçao"  — exact match ✓; "Curacao" (no accent) fallback ke Curaçao ✓
    # "IR Iran"  — partial match: "iran" in "ir iran" ✓
    # "Congo DR" — fallback ke pool[0] = DR Congo ✓
    # "Cape Verde" — fallback ke pool[0] = Cabo Verde ✓
}

_SC_COLS_NT = [
    "avg_goals_for", "avg_goals_against", "matches_played",
    "xg_per_match", "xga_per_match",
    "avg_shots", "avg_shots_on_target", "avg_possession",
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


def _save_sofascore_nt_stats(competition: str, db: Session, cache: dict | None = None):
    """Scrape Sofascore stats (shots, possession, big chances, dll.) untuk semua tim
    di kompetisi NT tertentu, lalu upsert ke TeamStats.

    Dipanggil dari trigger_nt_stats (single competition) dan trigger_nt_all (semua).
    cache: dict bersama lintas-kompetisi (memoize search + event list per tim) —
    cegah tim yang main di banyak kompetisi NT di-scrape berulang.
    """
    from backend.scraper.sofascore_nt_stats import scrape_nt_stats_for_competition

    matches = db.query(Match).filter(Match.league == competition).all()
    team_names: list[str] = list({
        name
        for m in matches
        for name in (m.home_team, m.away_team)
        if name and not _PLACEHOLDER_RE.search(name)
    })
    if not team_names:
        logger.warning(f"[NT Stats] Tidak ada fixtures untuk {competition} — scrape fixtures dulu")
        return

    search_names = [_NT_NAME_MAP.get(n, n) for n in team_names]
    name_reverse: dict[str, str] = {_NT_NAME_MAP.get(n, n): n for n in team_names}

    logger.info(f"[NT Stats] Scraping {len(search_names)} tim untuk {competition}")
    raw_stats = scrape_nt_stats_for_competition(competition, search_names, cache=cache)
    team_stats = {name_reverse.get(k, k): v for k, v in raw_stats.items()}

    if not team_stats:
        logger.warning(f"[NT Stats] Tidak ada data Sofascore untuk {competition}")
        return

    saved = updated = skipped = 0
    for team_name, stats in team_stats.items():
        # Skip baris detail kosong — mis. kompetisi yang belum mulai (WC 2026):
        # Sofascore balas goals tapi possession/shots 0. Jangan bikin baris kosong
        # yang nanti ke-pilih display & nutupin data bagus dari kompetisi lain.
        if not stats.get("avg_possession") and not stats.get("avg_shots"):
            skipped += 1
            continue
        existing = db.query(TeamStats).filter(
            TeamStats.team_name == team_name,
            TeamStats.league == competition,
        ).first()
        if existing:
            for col in _SC_COLS_NT:
                if stats.get(col) is not None:
                    setattr(existing, col, stats[col])
            updated += 1
        else:
            kwargs = {col: stats.get(col) for col in _SC_COLS_NT if stats.get(col) is not None}
            kwargs["team_name"] = team_name
            kwargs["league"]    = competition
            db.add(TeamStats(**kwargs))
            saved += 1

    db.commit()
    logger.info(f"[NT Stats] {competition}: {saved} baru, {updated} diperbarui, {skipped} di-skip (detail kosong)")


def _coerce_standings_int(value, default=0):
    """Normalisasi kolom Integer standings dari batas API (ESPN/Sofascore).

    Sofascore mengirim `scoreDiffFormatted` bertanda (mis. "+12"/"-3") untuk
    goal-difference; tanpa ini SQLite menyimpannya sebagai TEXT di kolom Integer
    dan pembaca hilir menerima string. Position dibiarkan None bila absen (rank
    tak diketahui ≠ 0), angka lain default 0.
    """
    if value is None or value == "":
        return default
    if isinstance(value, str):
        value = value.strip().lstrip("+")
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _upsert_standings(db: Session, standings: list[dict]) -> int:
    """Upsert baris standings (shape ESPN/Sofascore) ke tabel `standings`.

    Dedup by (team_name, league) — `standings` adalah current-state tanpa
    timestamp observasi (lihat `PredictionService._get_standing`), jadi baris
    season lama ditimpa, bukan ditumpuk. Dipakai BERSAMA oleh jalur ESPN dan
    Sofascore supaya keduanya menulis kontrak yang sama.
    """
    for s in standings:
        existing = db.query(Standing).filter(
            Standing.team_name == s["team_name"],
            Standing.league == s["league"],
        ).first()
        fields = {
            "league_id": s.get("league_id"),
            "season": s.get("season"),
            "group_name": s.get("group_name"),
            "position": _coerce_standings_int(s.get("position"), None),
            "matches_played": _coerce_standings_int(s.get("matches_played")),
            "wins": _coerce_standings_int(s.get("wins")),
            "draws": _coerce_standings_int(s.get("draws")),
            "losses": _coerce_standings_int(s.get("losses")),
            "goals_for": _coerce_standings_int(s.get("goals_for")),
            "goals_against": _coerce_standings_int(s.get("goals_against")),
            "goal_difference": _coerce_standings_int(s.get("goal_difference")),
            "points": _coerce_standings_int(s.get("points")),
        }
        if existing:
            for key, value in fields.items():
                setattr(existing, key, value)
        else:
            db.add(Standing(
                league=s["league"],
                team_name=s["team_name"],
                **fields,
            ))
    db.commit()
    return len(standings)


def _save_espn_standings(league: str, db: Session):
    """Simpan klasemen liga dari ESPN, fallback ke Sofascore bila ESPN kosong.

    Ada dua kasus "ESPN kosong": slug mati (400, sudah di-skip di hulu dan
    ditangani `_save_sofascore_standings` langsung) dan slug HIDUP tapi endpoint
    standings-nya mengembalikan 200 tanpa entri — terukur `cze.1` (Fortuna Liga)
    & `rou.1` (Romanian Superliga): fixture jalan, standings-nya 0 baris.
    Fallback di sini menutup kasus kedua tanpa menduplikasi browser untuk slug mati."""
    rows = espn_scrape_standings(league)
    if not rows:
        rows = sofascore_scrape_standings(league)
    _upsert_standings(db, rows)


def _save_sofascore_standings(league: str, db: Session) -> int:
    """Simpan klasemen liga dari Sofascore — fallback untuk liga yang slug
    ESPN-nya MATI (HNL, K League 1, Ekstraklasa, dst.).

    ESPN tak melayani standings liga-liga ini (400 permanen), sementara
    Sofascore SUDAH jadi sumber stats mereka — jadi nama timnya berasal dari
    kamus yang sama dengan `TeamStats`, lebih selaras daripada ESPN."""
    rows = sofascore_scrape_standings(league)
    _upsert_standings(db, rows)
    return len(rows)


# Mapping nama tim Understat → ESPN (untuk mencocokkan dengan data matches)
_TEAM_NAME_MAP = {
    # ── TSDL xG (nama singkat thestatsdontlie → TeamStats) 2026-07 ──
    # Venezuela (Liga FUTVE) — wiring xG TSDL
    "Dep. Tachira":          "Deportivo Táchira",
    "Estudiantes M.":        "Estudiantes de Mérida",
    "Puerto Cabello":        "Academia Puerto Cabello",
    "Caracas":               "Caracas FC",
    "La Guaira":             "Deportivo La Guaira",
    "Metropolitanos":        "Metropolitanos FC",
    "Anzoategui FC":         "Academia Anzoátegui",
    "Monagas":               "Monagas SC",
    "Rayo Zuliano":          "Deportivo Rayo Zuliano",
    # Israel (Ligat ha'Al) — prefix M.=Maccabi H.=Hapoel B.=Beitar.
    # Target harus persis nama roster musim berjalan; "H. Petah Tikva" = Hapoel
    # (bukan Maccabi) sejak kedua klub Petah Tikva sama-sama di liga atas.
    "Ashdod":                "Moadon Sport Ashdod",
    "M. Tel Aviv":           "Maccabi Tel Aviv",
    "Netanya":               "Maccabi Netanya",
    "Sakhnin":               "Bnei Sakhnin",
    "Maccabi Bnei Raina":    "Maccabi Raina",
    "H. Beer Sheva":         "Hapoel Be'er Sheva",
    "Kiryat Shmona":         "Hapoel Ironi Kiryat Shmona",
    "B. Jerusalem":          "Beitar Jerusalem",
    "M. Haifa":              "Maccabi Haifa",
    "M. Petach Tikva":       "Maccabi Petach Tikva",
    "H. Petah Tikva":        "Hapoel Petach Tikva",
    "H. Tel Aviv":           "Hapoel Tel Aviv",
    "H. Haifa":              "Hapoel Haifa",
    "Hapoel Jerusalem":      "Hapoel Jerusalem FC",
    "Hap. Ramat Gan":        "Hapoel Ramat Gan Givataim",
    "Ironi Tiberias":        "Ironi Dorot Tiberias",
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
    # Primera Nacional (SofaScore historical roster → local ESPN labels).
    # `_roster_scoped_team_name` applies these only if the target exists in
    # the exact league-season roster.
    "Agropecuario Argentino": "Agropecuario",
    "Central Norte de Salta": "Central Norte",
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
    "MGS Panserraikos":      "Panserraikos FC",
    "AEL Novibet":           "Larissa FC",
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
    "Jagiellonia":           "Jagiellonia Białystok",
    # Allsvenskan (TSDL → TeamStats, nama Swedia ber-diakritik/suffix klub)
    "Elfsborg":              "IF Elfsborg",
    "Vasteras SK":           "Västerås SK",
    "Sirius":                "IK Sirius",
    "Halmstad":              "Halmstads BK",
    "Goteborg":              "IFK Göteborg",
    "Hacken":                "BK Häcken",
    "Djurgarden":            "Djurgårdens IF",
    "Mjallby":               "Mjällby AIF",
    "Brommapojkarna":        "IF Brommapojkarna",
    "AIK Stockholm":         "AIK",
    "Hammarby":              "Hammarby IF",
    "Malmo FF":              "Malmö FF",
    "Degerfors":             "Degerfors IF",
    "Kalmar":                "Kalmar FF",
    "Orgryte":               "Örgryte IS",
    # Amerika Selatan (TSDL short-form)
    "Santa Fe":              "Independiente Santa Fe",
    "A. Lima":               "Alianza Lima",
    "Junior Barranquilla":   "Atlético Junior",
    "Deportes La Serena":    "La Serena",
    # Egyptian Premier League (Sofascore nama-panjang vs TSDL short-form)
    "Al-Ittihad Alexandria": "Al Ittihad",
    "Al-Masry":              "Al Masry",
    "Cleopatra FC":          "Ceramica Cleopatra",
    "Tala'ea El-Gaish":      "El Gaish",
    "El Gouna FC":           "El Gounah",
    "Ghazl El Mahalla FC":   "Ghazi El Mahallah",
    "Ismailia Electricity Club": "Kahrabaa Ismailia",
    "Pharco FC":             "Pharco",
    "ZED FC":                "ZED",
    # Eerste Divisie (Sofascore nama-panjang vs TeamStats short-form)
    "Jong PSV Eindhoven":    "Jong PSV",
    "Jong AZ Alkmaar":       "Jong AZ",
    "Willem II Tilburg":     "Willem II",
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
    # DUA klub Cajamarca di Liga 1 Peru 2026: TSDL 'Cajamarca' = UTC (short-name
    # umum), 'FC Cajamarca' = klub promosi. Map lama 'Cajamarca'→'FC Cajamarca'
    # bikin double-write ke satu row (data UTC menimpa FC Cajamarca).
    "Cajamarca":             "Universidad Técnica de Cajamarca",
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
    # Thai League 1 — target = nama roster SofaScore musim berjalan
    "Port MTI FC":           "Port FC",
    "Pathum United":         "BG Pathum United",
    "Kanchanaburi":          "Kanchanaburi Power FC",
    "Ayutthaya Utd":         "Ayutthaya United FC",
    "Lamphun Warrior":       "Lamphun Warrior",
    "Prachuap":              "PT Prachuap FC",
    "Chiangrai":             "Chiangrai United",
    "Sukhothai":             "Sukhothai FC",
    "Bangkok Utd":           "True Bangkok United",
    "Ratchaburi":            "Ratchaburi FC",
    "Buriram":               "Buriram United",
    "Muangthong":            "Muangthong United",
    "Chonburi":              "Chonburi FC",
    "Rasisalai Utd":         "Rasisalai United",
    "Pattani":               "Pattani FC",
    "Sisaket United":        "Sisaket United FC",
    "Uthai Thani":           "Uthai Thani FC",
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


def _roster_scoped_team_name(name: str, roster_names: list[str]) -> str:
    """Resolve a legacy display name only inside the requested competition roster.

    ``_TEAM_NAME_MAP`` contains aliases from many countries, so a global lookup is
    ambiguous (for example English Everton versus Everton CD in Chile).  An exact
    roster match always wins; an alias is accepted only when its target is present
    in the same league/season roster.
    """
    raw_name = (name or "").strip()
    by_folded = {
        candidate.strip().casefold(): candidate.strip()
        for candidate in roster_names
        if candidate and candidate.strip()
    }
    exact = by_folded.get(raw_name.casefold())
    if exact:
        return exact
    mapped = _TEAM_NAME_MAP.get(raw_name)
    if mapped:
        scoped = by_folded.get(mapped.casefold())
        if scoped:
            return scoped
    return raw_name


def _fuzzy_best(name: str, candidates: list[str], threshold: float = 0.65) -> str | None:
    """Cari string terbaik dari candidates menggunakan fuzzy matching. Return None jika < threshold."""
    from difflib import SequenceMatcher

    # Stopwords yang tidak boleh jadi basis match (suffix umum nama tim)
    _STOPWORDS = {"fc", "afc", "city", "town", "united", "county", "rovers",
                  "wanderers", "athletic", "albion", "north", "south", "east", "west"}

    # Prefix generik lintas-liga (klub LatAm/Eropa sering pakai kata sama sbg
    # awalan, beda dari _STOPWORDS yang suffix) — SequenceMatcher mentah nge-skor
    # lebih tinggi ke klub SALAH krn prefix bersama, bukan nama-inti tim (audit
    # 2026-07-13: 'Deportes La Serena' vs 'Deportes Limache' = 0.71 > vs 'La
    # Serena' asli = 0.67 → salah-assign senyap). Strip token ini sblm scoring.
    # Artikel pendek (la/el/de/...) ikut di-skip saat cari kata-inti (guard
    # name_first) — "la"/"el" sendiri terlalu generik jadi basis guard.
    _GENERIC_PREFIX = {"deportes", "deportivo", "sporting", "club", "atletico",
                        "atlético", "cd", "sd"}
    _ARTICLES = {"la", "el", "de", "los", "las", "do", "da"}

    def _first_meaningful_word(s: str) -> str:
        """Ambil kata pertama yang bukan stopword/prefix-generik/artikel."""
        skip = _STOPWORDS | _GENERIC_PREFIX | _ARTICLES
        for w in s.lower().split():
            if w not in skip:
                return w
        return s.lower().split()[0]

    def _strip_generic(s: str) -> str:
        toks = [t for t in s.lower().split() if t not in _GENERIC_PREFIX]
        return " ".join(toks) if toks else s.lower()

    best, best_score = None, 0.0
    name_l = name.lower()
    name_first = _first_meaningful_word(name)
    name_stripped = _strip_generic(name_l)

    for c in candidates:
        c_l = c.lower()
        score = max(
            SequenceMatcher(None, name_l, c_l).ratio(),
            SequenceMatcher(None, name_stripped, _strip_generic(c_l)).ratio(),
        )
        if score > best_score:
            best_score, best = score, c

    if best_score < threshold:
        return None

    # Cek kata pertama bermakna harus ada di kandidat (hindari false match seperti
    # "Notts County" → "Newport County" atau "Grimsby Town" → "Shrewsbury Town")
    if best and name_first not in best.lower():
        return None

    return best


def _save_sofascore_team_stats(
    league: str,
    session=None,
    season: str | None = None,
    sofa_season_id: int | None = None,
    scrape_job_id: int | None = None,
    strict_roster_match: bool = False,
    allow_verified_provider_roster_create: bool = False,
):
    """Scrape + upsert Sofascore team stats ke TeamStats yang sudah ada di DB.

    session: curl_cffi session yang bisa di-share antar liga (batch).
    season: override canonical_season() (backfill snapshot musim non-berjalan).
    sofa_season_id: override auto-detect musim SOFASCORE (bukan label DB) —
    perlu saat close-season gap (auto-detect bisa pilih musim yg belum mulai,
    lihat docstring `_scrape` di sofascore_team_stats.py).
    Raise SofascoreChallengeError bila API nge-flag — caller harus abort batch.

    ``strict_roster_match`` is used by historical replays so a stale provider
    roster cannot silently create a row for the wrong competition.  When the
    caller has first ingested the exact, season-scoped SofaScore fixture list,
    it may set ``allow_verified_provider_roster_create``.  In that narrow
    case the provider roster is independently proven to belong to the target
    league/season and creating a provider-named row is safe.  This is useful
    when the old local ESPN spelling is not known yet; it is never enabled by
    the normal current-season dashboard scrape.
    """
    from difflib import SequenceMatcher
    from backend.models.database import SessionLocal
    from backend.scraper.espn import canonical_season_from_name
    _season_override = season   # None = derive dari season DATA yang di-scrape
    # Scrape dulu (boleh raise SofascoreChallengeError) sebelum buka DB → no leak
    stats_list = sofascore_team_stats(league, session=session, season_id=sofa_season_id)
    if not stats_list:
        raise RuntimeError(
            f"Sofascore returned no team stats for {league}; refusing false success"
        )
    # Season LABEL = musim yang DATA-nya SEBENARNYA di-scrape (bukan musim
    # berjalan buta). Season-detect scraper bisa memilih musim lalu saat musim
    # berjalan belum kickoff (Serie B 25/26 saat 26/27 kosong) — blind-stamp
    # canonical_season() dulu bikin dup baris musim-berjalan berisi data musim
    # lalu (mp=38 "bohong" → gate thin-sample mati). Override eksplisit menang.
    if _season_override is not None:
        season = _season_override
    else:
        _scraped_name = next(
            (s.get("season_name") for s in stats_list if s.get("season_name")), None
        )
        season = canonical_season_from_name(league, _scraped_name) or canonical_season(league)
        if _scraped_name:
            logger.info(f"[SofaStats] {league}: season DATA '{_scraped_name}' → label '{season}'")
    db = SessionLocal()
    try:
        # Batasi ke musim berjalan — jangan fuzzy-match ke baris musim lalu
        existing_rows = db.query(TeamStats).filter(
            TeamStats.league == league, TeamStats.season == season
        ).all()

        def _sofa_id_key(value) -> str | None:
            if value is None or value == "":
                return None
            try:
                return str(int(value))
            except (TypeError, ValueError):
                return str(value).strip() or None

        scraped_sofa_ids = {
            key
            for key in (_sofa_id_key(s.get("sofascore_team_id")) for s in stats_list)
            if key
        }
        verified_sofa_provider: dict[str, TeamProviderId] = {}
        canonical_names_by_id: dict[int, str] = {}
        if scraped_sofa_ids:
            provider_rows = db.query(TeamProviderId).filter(
                TeamProviderId.provider == "sofascore",
                TeamProviderId.provider_team_id.in_(scraped_sofa_ids),
                TeamProviderId.status.in_(VERIFIED_STATUSES),
            ).all()
            verified_sofa_provider = {
                str(row.provider_team_id): row
                for row in provider_rows
            }
            canonical_ids = {
                int(row.canonical_team_id)
                for row in provider_rows
                if row.canonical_team_id is not None
            }
            if canonical_ids:
                canonical_names_by_id = {
                    int(row.id): row.canonical_name
                    for row in db.query(TeamCanonical).filter(
                        TeamCanonical.id.in_(canonical_ids)
                    ).all()
                }

        def _row_score_for_provider(row: TeamStats, sofa_id_key: str, canonical_id: int) -> tuple[int, int, int]:
            row_sofa_key = _sofa_id_key(getattr(row, "sofascore_team_id", None))
            return (
                1 if row_sofa_key == sofa_id_key else 0,
                1 if getattr(row, "canonical_team_id", None) == canonical_id else 0,
                int(getattr(row, "id", 0) or 0),
            )

        def _find_verified_provider_row(sofa_id_key: str | None) -> tuple[TeamStats | None, TeamProviderId | None]:
            """Resolve legacy TeamStats via audited SofaScore → canonical mapping first.

            The old path keyed by TeamStats.sofascore_team_id/fuzzy name remains
            as fallback, but Tier B now has verified TeamProviderId rows.  Using
            those rows first prevents a provider payload for one club from being
            written into a similarly named club's TeamStats row.
            """
            if not sofa_id_key:
                return None, None
            provider_row = verified_sofa_provider.get(sofa_id_key)
            if provider_row is None or provider_row.canonical_team_id is None:
                return None, None
            canonical_id = int(provider_row.canonical_team_id)
            candidates = [
                row
                for row in existing_rows
                if getattr(row, "canonical_team_id", None) == canonical_id
                or _sofa_id_key(getattr(row, "sofascore_team_id", None)) == sofa_id_key
            ]
            if not candidates:
                return None, provider_row
            best = max(
                candidates,
                key=lambda row: _row_score_for_provider(row, sofa_id_key, canonical_id),
            )
            best.canonical_team_id = canonical_id
            return best, provider_row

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

        from backend.core.sofascore_team_stats_contract import (
            SOFASCORE_MATERIALIZED_FIELDS,
        )

        absent_team_names = set(
            name.casefold()
            for item in stats_list
            for name in (item.get("_absent_team_names") or [])
        ) | set(
            name.casefold()
            for item in stats_list
            for name in (item.get("_verified_nonparticipant_team_names") or [])
        )
        zero_match_names = [
            item.get("sofascore_team_name")
            for item in stats_list
            if int(item.get("matches_played") or 0) == 0
        ]
        if zero_match_names:
            absent_team_names.update(name.casefold() for name in zero_match_names)
            for item in stats_list:
                existing = list(item.get("_verified_nonparticipant_team_names") or [])
                for name in zero_match_names:
                    if name not in existing:
                        existing.append(name)
                item["_verified_nonparticipant_team_names"] = existing
                item["_verified_nonparticipant_count"] = len(existing)
        saved = 0
        strict_unmapped: list[str] = []
        for s in stats_list:
            sc_name = s.get("sofascore_team_name", "")
            if sc_name.casefold() in absent_team_names:
                s["_mapping_status"] = "ABSENT"
                continue
            if int(s.get("matches_played") or 0) == 0:
                s["_mapping_status"] = "ABSENT"
                continue
            sofa_id_key = _sofa_id_key(s.get("sofascore_team_id"))

            # Prioritas utama: audited provider mapping SofaScore → canonical team.
            # Ini lebih aman daripada fuzzy/name cache karena ID provider yang
            # sudah verified menunjuk canonical team yang stabil.
            best_row, verified_provider_row = _find_verified_provider_row(sofa_id_key)
            if best_row is not None:
                s["_mapping_status"] = "PROVIDER_ID_VERIFIED"

            # Fallback legacy: cocokkan via sofascore_team_id cache dulu
            if best_row is None and sofa_id_key:
                by_provider_id = next(
                    (
                        r for r in existing_rows
                        if _sofa_id_key(getattr(r, "sofascore_team_id", None)) == sofa_id_key
                    ),
                    None,
                )
                # Historical strict mode must repair a legacy bad fuzzy match
                # rather than perpetuate it.  A provider ID is authoritative
                # only when its display name still agrees with the stored row;
                # otherwise let the exact-name path create/re-point safely.
                provider_name_agrees = (
                    by_provider_id is not None
                    and _ws_norm_team(by_provider_id.team_name) == _ws_norm_team(sc_name)
                )
                if by_provider_id is not None and (
                    not (strict_roster_match and allow_verified_provider_roster_create)
                    or provider_name_agrees
                ):
                    best_row = by_provider_id

            # Fallback: fuzzy match ke existing TeamStats rows
            if not best_row:
                existing_names = [r.team_name for r in existing_rows]
                # Alias lintas-negara hanya valid bila target ada di roster liga ini.
                # A historical provider roster is already the authority.  Do
                # not apply the broad legacy alias table here: a mapping such
                # as Athletic Club→Athletico can otherwise overwrite a real,
                # distinct club in the same season.
                mapped_sc = _roster_scoped_team_name(sc_name, existing_names)
                matched_name = (
                    mapped_sc if mapped_sc in existing_names else None
                ) if (strict_roster_match and allow_verified_provider_roster_create) else _fuzzy_best(
                    mapped_sc, existing_names, threshold=0.82
                )
                if not matched_name and mapped_sc != sc_name and not (
                    strict_roster_match and allow_verified_provider_roster_create
                ):
                    matched_name = _fuzzy_best(sc_name, existing_names, threshold=0.82)
                if matched_name:
                    best_row = next(r for r in existing_rows if r.team_name == matched_name)
                else:
                    logger.warning(f"[SofaStats] No match for '{sc_name}' in {league}")

            if best_row:
                if verified_provider_row is not None:
                    best_row.canonical_team_id = int(verified_provider_row.canonical_team_id)
                for field in SOFASCORE_MATERIALIZED_FIELDS:
                    val = s.get(field)
                    if val is not None:
                        setattr(best_row, field, val)
                s["_resolved_team_name"] = best_row.team_name
                saved += 1
                logger.info(f"[SofaStats] Updated {best_row.team_name} ← '{sc_name}'")
            else:
                # Tidak ada row existing → buat baru
                # Resolve hanya terhadap nama tim dari match di liga yang sama.
                roster_names = espn_names + [r.team_name for r in existing_rows]
                espn_name = (
                    sc_name
                    if (strict_roster_match and allow_verified_provider_roster_create)
                    else _roster_scoped_team_name(sc_name, roster_names)
                )
                roster_folded = {name.casefold() for name in roster_names if name}
                if (
                    strict_roster_match
                    and not allow_verified_provider_roster_create
                    and verified_provider_row is None
                    and espn_name.casefold() not in roster_folded
                ):
                    logger.warning(
                        "[SofaStats] Strict historical mapping rejected '%s' in %s; "
                        "no exact/alias roster match",
                        sc_name,
                        league,
                    )
                    s["_mapping_status"] = "UNMAPPED_STRICT"
                    strict_unmapped.append(sc_name)
                    continue
                if (
                    verified_provider_row is None
                    and
                    espn_name.casefold() not in roster_folded
                    and not (strict_roster_match and allow_verified_provider_roster_create)
                ):
                    espn_name = _fuzzy_best(sc_name, espn_names, threshold=0.6) or sc_name
                if verified_provider_row is not None:
                    espn_name = (
                        canonical_names_by_id.get(int(verified_provider_row.canonical_team_id))
                        or verified_provider_row.provider_team_name
                        or sc_name
                    )
                if espn_name != sc_name:
                    logger.info(f"[SofaStats] Name resolved: '{sc_name}' → '{espn_name}' (ESPN)")
                new_row = TeamStats(
                    team_name = espn_name,
                    league    = league,
                    season    = season,
                )
                if verified_provider_row is not None:
                    new_row.canonical_team_id = int(verified_provider_row.canonical_team_id)
                for field in SOFASCORE_MATERIALIZED_FIELDS:
                    val = s.get(field)
                    if val is not None and hasattr(new_row, field):
                        setattr(new_row, field, val)
                db.add(new_row)
                existing_rows.append(new_row)  # hindari duplikat dalam loop yang sama
                s["_resolved_team_name"] = espn_name
                saved += 1
                logger.info(f"[SofaStats] Created new TeamStats: '{espn_name}' ({league})")

        snapshot_records = [
            item for item in stats_list
            if item.get("_mapping_status") not in ("UNMAPPED_STRICT", "ABSENT")
            and int(item.get("matches_played") or 0) > 0
        ]
        non_absent_count = len([item for item in stats_list if item.get("_mapping_status") != "ABSENT"])
        if not strict_roster_match and saved != non_absent_count:
            raise RuntimeError(
                f"Sofascore persist count mismatch for {league}: "
                f"saved={saved}, fetched={len(stats_list)}"
            )

        # The compatibility row and immutable snapshot are one per-league
        # transaction.  A snapshot/storage failure must never leave a legacy row
        # claiming success without its provenance.
        from uuid import uuid4
        from backend.services.canonical_identity_resolver import resolve_canonical_id
        from backend.services.team_stat_ingestion_service import persist_sofascore_snapshots

        ingestion_run_id = f"sofascore:{league}:{uuid4().hex}"
        snapshot_result = persist_sofascore_snapshots(
            db,
            snapshot_records,
            league=league,
            season=season,
            ingestion_run_id=ingestion_run_id,
            scrape_job_id=scrape_job_id,
        )
        if int(snapshot_result.get("persisted") or 0) != saved:
            raise RuntimeError(
                f"Sofascore snapshot count mismatch for {league}: "
                f"snapshots={snapshot_result.get('persisted')}, saved={saved}"
            )

        db.flush()
        persisted_rows = db.query(TeamStats).filter(
            TeamStats.league == league,
            TeamStats.season == season,
        ).all()
        provider_seen: dict[str, int] = {}
        canonical_seen: dict[int, int] = {}
        duplicate_targets: list[str] = []
        for row in persisted_rows:
            if row.sofascore_team_id is not None:
                provider_key = str(row.sofascore_team_id)
                if provider_key in provider_seen:
                    duplicate_targets.append(f"sofascore:{provider_key}")
                provider_seen[provider_key] = int(row.id)
            if row.canonical_team_id is not None:
                canonical_key = int(resolve_canonical_id(db, row.canonical_team_id))
                if canonical_key in canonical_seen:
                    duplicate_targets.append(f"canonical:{canonical_key}")
                canonical_seen[canonical_key] = int(row.id)
        if duplicate_targets:
            raise RuntimeError(
                f"duplicate TeamStats write target for {league} {season}: "
                + ", ".join(sorted(set(duplicate_targets)))
            )

        db.commit()
        logger.info(
            "[SofaStats/Snapshot] %s: %d snapshots, %d identity-unmapped",
            league,
            snapshot_result["persisted"],
            len(snapshot_result["unmapped"]),
        )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    logger.info(f"[SofaStats] Saved {saved}/{non_absent_count} team stats untuk {league}")
    expected = max(
        (
            int(item.get("_expected_team_count") or 0)
            for item in stats_list
        ),
        default=0,
    ) or len(stats_list)
    # Provider 404 only leaves the denominator after an independent, complete
    # exact-season event enumeration proves that the team never participated.
    absent = max(
        (int(item.get("_absent_team_count") or 0) for item in stats_list),
        default=0,
    )
    unavailable = max(
        (int(item.get("_unavailable_team_count") or 0) for item in stats_list),
        default=0,
    )
    absent_names = next(
        (list(item.get("_absent_team_names") or []) for item in stats_list
         if item.get("_absent_team_names")),
        [],
    )
    unavailable_names = next(
        (list(item.get("_unavailable_team_names") or []) for item in stats_list
         if item.get("_unavailable_team_names")),
        [],
    )
    verified_nonparticipant = max(
        (int(item.get("_verified_nonparticipant_count") or 0) for item in stats_list),
        default=0,
    )
    verified_nonparticipant_names = next(
        (list(item.get("_verified_nonparticipant_team_names") or []) for item in stats_list
         if item.get("_verified_nonparticipant_team_names")),
        [],
    )
    verified_zero_played = max(
        (int(item.get("_verified_zero_played_count") or 0) for item in stats_list),
        default=0,
    )
    verified_zero_played_names = next(
        (list(item.get("_verified_zero_played_team_names") or []) for item in stats_list
         if item.get("_verified_zero_played_team_names")),
        [],
    )
    unresolved_absent = max(
        (int(item.get("_unresolved_absent_count") or 0) for item in stats_list),
        default=absent,
    )
    unresolved_absent_names = next(
        (list(item.get("_unresolved_absent_team_names") or []) for item in stats_list
         if item.get("_unresolved_absent_team_names")),
        absent_names,
    )
    participation_evidence_complete = all(
        bool(item.get("_participation_evidence_complete", not absent))
        for item in stats_list
    )
    accountable = max(expected - verified_nonparticipant - verified_zero_played, 0)
    provider_season_name = next(
        (str(item.get("season_name")) for item in stats_list if item.get("season_name")),
        None,
    )
    provider_season_id = next(
        (int(item.get("provider_season_id")) for item in stats_list
         if item.get("provider_season_id") is not None),
        sofa_season_id,
    )
    return {
        "league": league,
        "target_season": canonical_season(league),
        "provider_season": season,
        "provider_season_name": provider_season_name,
        "provider_season_id": provider_season_id,
        "ingestion_run_id": ingestion_run_id,
        "expected_teams": expected,
        "fetched_teams": len(stats_list),
        "saved_teams": saved,
        "snapshot_count": int(snapshot_result.get("persisted") or 0),
        "absent_teams": absent,
        "absent_team_names": absent_names,
        "verified_nonparticipant_teams": verified_nonparticipant,
        "verified_nonparticipant_team_names": verified_nonparticipant_names,
        "verified_zero_played_teams": verified_zero_played,
        "verified_zero_played_team_names": verified_zero_played_names,
        "unresolved_absent_teams": unresolved_absent,
        "unresolved_absent_team_names": unresolved_absent_names,
        "participation_evidence_complete": participation_evidence_complete,
        "unavailable_teams": unavailable,
        "unavailable_team_names": unavailable_names,
        "accountable_teams": accountable,
        "coverage": round(len(stats_list) / expected, 4) if expected else 0.0,
        "accountable_coverage": (
            round(len(stats_list) / accountable, 4) if accountable else 0.0
        ),
        "unmapped": sorted(set(strict_unmapped)),
    }


def _save_all_sofascore_stats():
    """Scrape + simpan Sofascore team stats untuk semua liga secara sequential."""
    with make_session() as session:
        for league in SOFASCORE_LEAGUES:
            try:
                _save_sofascore_team_stats(league, session=session)
                time.sleep(5)
            except SofascoreChallengeError as e:
                logger.error(f"[SofaStats] ABORT batch — IP ter-flag Sofascore: {e}. "
                             f"Stop di '{league}'. Coba lagi nanti (30 menit+).")
                return
            except Exception as e:
                logger.error(f"[SofaStats] Error untuk {league}: {e}")


def _save_uefa_feeder_stats(leagues: list[str]):
    """Scrape + simpan Sofascore team stats khusus liga domestik Eropa feeder UEFA."""
    with make_session() as session:
        for league in leagues:
            try:
                logger.info(f"[SofaStats UEFA] Scraping {league}...")
                _save_sofascore_team_stats(league, session=session)
                time.sleep(8)  # jeda lebih panjang untuk hindari rate-limit
            except SofascoreChallengeError as e:
                logger.error(f"[SofaStats UEFA] ABORT batch — IP ter-flag Sofascore: {e}. "
                             f"Stop di '{league}'. Coba lagi nanti (30 menit+).")
                break  # tetap lanjut ke merge xG untuk liga yang sudah ter-scrape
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
                season = canonical_season(league)
                league_rows = db.query(TeamStats).filter(
                    TeamStats.league == league,
                    TeamStats.season == season,
                ).all()
                updated = 0
                for s in xg_list:
                    existing = _team_stats_row_for_provider_name(
                        league_rows,
                        str(s.get("team_name") or ""),
                    )
                    if existing:
                        _apply_valid_xg_fields(
                            existing, s, fields,
                            fill_only_keys=(
                                _VENUE_XG_COLUMNS
                                if _venue_write_is_fill_only(league, "tsdl")
                                else None
                            ),
                        )
                        updated += 1
                db.commit()
                _dual_write_generic_xg_snapshots(
                    db,
                    xg_list,
                    source=source,
                    league=league,
                    season=season,
                )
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


# ── Kepemilikan kolom xG bersama ──────────────────────────────────────────────
# `xg_home_pm`/`xga_home_pm`/`xg_away_pm`/`xga_away_pm` ditulis BEBERAPA provider
# (match-stats Sofascore, TSDL, Understat). Tanpa aturan pemilik, penulis terakhir
# menang dan nilainya bolak-balik antar-run (terukur 2026-10-14: satu run
# `compute-xg-all` global mengubah venue banyak liga sekaligus).
#
# Pemilik per tier diambil dari `TEAM_STATS_SOURCE_POLICY_V2` family VENUE_XG:
#   Tier A → whoscored (menulis `ws_*`, BUKAN kolom kanonik → pemilik kolomnya
#            praktis sofascore match-stats)
#   Tier B → sofascore (match-stats)
#   Tier C → tsdl (Understat diperlakukan sama — policy memetakannya ke tsdl)
#
# Aturan: PEMILIK boleh menimpa (dan meng-update seiring musim bertambah);
# NON-pemilik hanya MENGISI nilai yang masih kosong.
_VENUE_XG_COLUMNS = frozenset({"xg_home_pm", "xga_home_pm", "xg_away_pm", "xga_away_pm"})
_VENUE_TSDL_OWNED_LEAGUES = frozenset(TIER_C_LEAGUES)


def _venue_column_owner(league: str | None) -> str:
    """Provider pemilik kolom venue kanonik untuk liga ini (lihat policy VENUE_XG)."""
    return "tsdl" if league in _VENUE_TSDL_OWNED_LEAGUES else "sofascore"


def _venue_write_is_fill_only(league: str | None, provider: str) -> bool:
    """True bila `provider` bukan pemilik kolom venue liga ini → hanya boleh mengisi."""
    return _venue_column_owner(league) != provider


def _apply_valid_xg_fields(
    target,
    record: dict,
    fields: set[str],
    *,
    fill_only_keys: frozenset[str] | None = None,
) -> int:
    """Apply provider fields while treating non-positive xG as missing sentinels.

    `fill_only_keys` = key yang TIDAK boleh menimpa nilai yang sudah ada (dipakai
    kolom venue saat penulisnya bukan pemilik — lihat `_venue_column_owner`).
    """
    rejected = 0
    for key in fields:
        value = record.get(key)
        if value is None:
            continue
        if key.startswith(("xg", "xga")):
            if not _valid_xg_provider_value(value):
                rejected += 1
                continue
        if (
            fill_only_keys
            and key in fill_only_keys
            and getattr(target, key, None) is not None
        ):
            continue
        setattr(target, key, value)
    return rejected


def _valid_xg_provider_value(value) -> bool:
    from math import isfinite

    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return isfinite(number) and number > 0


# Nama singkat thestatsdontlie → nama TeamStats musim berjalan. TSDL memakai
# singkatan yang bergeser tiap musim (mis. "FC Copenhagen" vs "FC København"),
# sementara `_TEAM_NAME_MAP` bersama mencampur konvensi banyak provider dan
# target-nya sering menunjuk nama musim lama. Tabel ini memisahkan pemetaan
# TSDL saja; resolusi tetap roster-scoped lewat `_roster_scoped_team_name`.
_TSDL_TEAM_NAME_MAP: dict[str, str] = {
    # Ligue 2
    "Red Star":              "Red Star FC",
    "Rodez":                 "Rodez AF",
    "Laval":                 "Stade Lavallois",
    "St. Etienne":           "Saint-Etienne",
    "Grenoble":              "Grenoble Foot 38",
    "Boulogne":              "US Boulogne Côte-d'Opale",
    "Dunkerque":             "USL Dunkerque",
    "Annecy":                "Annecy FC",
    "Dijon":                 "Dijon FCO",
    # Qatar Stars League
    "Al Duhail":             "Al-Duhail SC",
    "Al Shahaniya":          "Al-Shahaniya",
    "Al Sadd":               "Al-Sadd",
    "Al Gharafa":            "Al-Gharafa",
    "Al Wakrah":             "Al-Wakrah",
    "Lusail":                "Lusail SC",
    # Romanian Superliga
    "Corvinul":              "FC Corvinul Hunedoara",
    "Sepsi Sf. Gheorghe":    "Sepsi OSK Sfântu Gheorghe",
    "Univ. Craiova":         "Universitatea Craiova",
    "Petrolul":              "FC Petrolul Ploiești",
    "Farul Constanta":       "FCV Farul Constanta",
    "U. Cluj":               "FC Universitatea Cluj",
    "CFR Cluj":              "CFR 1907 Cluj",
    "FC Arges":              "FC Arges Pitesti",
    # Saudi Pro League
    "Al Fateh":              "Al Fateh FC",
    "Al Nassr":              "Al Nassr FC",
    "Al-Faysaly":            "Al-Faisaly",
    "Al Fayha":              "Al-Fayha",
    "Al-Taawon":             "Al-Taawoun",
    # Super League (Greece)
    "Iraklis 1908":          "Iraklis",
    "Kifisia":               "Kifisia FC",
    # Danish Superliga
    "FC Copenhagen":         "FC København",
    "Horsens":               "AC Horsens",
    # Egyptian Premier League
    "Al Masry":              "Al-Masry",
    "Al Qanah":              "El Qanah FC",
    "Zamalek":               "Zamalek SC",
    "Al Ahly":               "Al Ahly FC",
    "ZED":                   "ZED FC",
    "Modern Sport":          "Modern Sport FC",
    "Petrojet":              "Montakhab Suez Petrojet",
    "National Bank Egypt":   "National Bank of Egypt",
    "Al Ittihad":            "Al Ittihad Alexandria",
    "El Gaish":              "Tala'ea El Gaish",
    "Ghazi El Mahallah":     "Ghazl El Mahalla FC",
    "Arab Contractors":      "Arab Contractors FC",
    "El Gounah":             "El Gouna FC",
    "Pyramids":              "Pyramids FC",
    "Ceramica Cleopatra":    "Cleopatra FC",
    "Abu Qir Semad":         "Abu Qair Semad",
    # Liga BetPlay
    "Alianza":               "Alianza FC",
    "Bucaramanga":           "Atlético Bucaramanga",
    "Chico":                 "Boyacá Chicó FC",
    "Llaneros":              "Llaneros FC",
}


def _team_stats_row_for_provider_name(
    rows: list[TeamStats],
    provider_team_name: str,
) -> TeamStats | None:
    resolved = _roster_scoped_team_name(
        _TSDL_TEAM_NAME_MAP.get((provider_team_name or "").strip(), provider_team_name),
        [row.team_name for row in rows],
    )
    resolved_key = resolved.casefold()
    return next(
        (row for row in rows if row.team_name.casefold() == resolved_key),
        None,
    )


def _dual_write_generic_xg_snapshots(
    db: Session,
    records: list[dict],
    *,
    source: str,
    league: str,
    season: str,
) -> None:
    """Write canonical xG snapshots after the legacy transaction committed."""
    try:
        from uuid import uuid4
        from backend.services.team_stat_ingestion_service import (
            persist_generic_xg_snapshots,
        )

        result = persist_generic_xg_snapshots(
            db,
            records,
            provider=source,
            league=league,
            season=season,
            ingestion_run_id=f"{source}:{league}:{uuid4().hex}",
        )
        db.commit()
        logger.info(
            "[xG/Snapshot] %s: %d snapshots, %d identity-unmapped (%s)",
            league,
            result["persisted"],
            len(result["unmapped"]),
            source,
        )
    except Exception as snapshot_error:
        db.rollback()
        logger.warning(
            "[xG/Snapshot] dual-write failed for %s/%s (legacy already committed): %s",
            source,
            league,
            snapshot_error,
        )
        raise RuntimeError(
            f"canonical xG snapshot dual-write failed for {source}/{league}"
        ) from snapshot_error


def _row_has_xg(row: TeamStats) -> bool:
    """True bila baris sudah punya xG dari sumber mana pun (Sofascore/TSDL)."""
    return any(
        _valid_xg_provider_value(getattr(row, field, None))
        for field in ("xg_per_match", "sc_xg_per_match", "xg_home_pm", "xg_away_pm")
    )


def _tsdl_xg_gap_fill(db: Session, league: str) -> dict:
    """Isi xG dari TSDL HANYA untuk tim yang belum punya xG.

    Policy Tier B (`TEAM_STATS_SOURCE_POLICY_V2`) menaruh SOFASCORE di atas TSDL,
    jadi TSDL tidak menimpa xG yang sudah ada — hanya melengkapi celah. Dipisah
    dari langkah Sofascore supaya challenge provider tidak mematikan sumber ini.
    """
    if league not in TSDL_LEAGUES:
        return {"source": "tsdl", "skipped": "not_in_tsdl_map"}
    xg_list = scrape_tsdl_xg(league)
    if not xg_list:
        return {"source": "tsdl", "teams": 0, "filled": []}
    season = canonical_season(league)
    rows = db.query(TeamStats).filter(
        TeamStats.league == league,
        TeamStats.season == season,
    ).all()
    filled: list[dict] = []
    for record in xg_list:
        row = _team_stats_row_for_provider_name(
            rows, str(record.get("team_name") or "")
        )
        if row is None or _row_has_xg(row):
            continue
        _apply_valid_xg_fields(row, record, _XG_FIELDS | {"matches_played"})
        filled.append(record)
    db.commit()
    if filled:
        try:
            _dual_write_generic_xg_snapshots(
                db, filled, source="tsdl", league=league, season=season
            )
        except Exception as exc:  # snapshot kanonik bersifat mirror — jangan gagalkan refresh
            logger.warning("[TSDL gap-fill] snapshot dual-write gagal %s: %s", league, exc)
    logger.info(
        "[TSDL gap-fill] %s: %d/%d tim diisi (sisanya sudah punya xG)",
        league, len(filled), len(xg_list),
    )
    return {
        "source": "tsdl",
        "teams": len(xg_list),
        "filled": [str(record.get("team_name")) for record in filled],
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

    season = canonical_season(league)
    existing_rows = db.query(TeamStats).filter(
        TeamStats.league == league,
        TeamStats.season == season,
    ).all()
    match_names = [
        value
        for pair in db.query(Match.home_team, Match.away_team).filter(
            Match.league == league,
        ).distinct()
        for value in pair
        if value
    ]
    roster_names = [row.team_name for row in existing_rows] + match_names
    for provider_record in stats_list:
        s = dict(provider_record)
        # Resolve legacy display names inside this league only.
        s["team_name"] = _roster_scoped_team_name(
            str(provider_record.get("team_name") or ""),
            roster_names,
        )
        # Override season scraper dengan canonical (sumber beda → format beda)
        s["season"] = season
        for field in _XG_FIELDS:
            if field in s and not _valid_xg_provider_value(s[field]):
                del s[field]

        # Upsert key = (team, league, season) → musim depan tidak menimpa musim ini
        existing = db.query(TeamStats).filter(
            TeamStats.team_name == s["team_name"],
            TeamStats.league == s["league"],
            TeamStats.season == season,
        ).first()

        if existing:
            for key, value in s.items():
                # FBref hanya return kolom xG/goals (sama seperti Understat dulu).
                # Kolom Sofascore (sc_*) tidak ada di dict ini, jadi tidak akan tersentuh.
                if value is not None:
                    setattr(existing, key, value)
        else:
            new_row = TeamStats(**s)
            db.add(new_row)
            existing_rows.append(new_row)
            roster_names.append(new_row.team_name)

    db.commit()

    # ── Understat xG layer: merge xG fields untuk liga yang dicovernya ────────
    # FotMob tidak provide xG; Understat cover Big 5 + Russian PL + Eredivisie
    if league in UNDERSTAT_LEAGUES:
        logger.info("Fetching Understat xG for %s", league)
        xg_list = scrape_understat_stats(league)
        if not xg_list:
            logger.warning("Understat returned no data for %s", league)
            return

        league_rows = db.query(TeamStats).filter(
            TeamStats.league == league,
            TeamStats.season == season,
        ).all()
        for s in xg_list:
            existing = _team_stats_row_for_provider_name(
                league_rows,
                str(s.get("team_name") or ""),
            )
            if existing:
                # Update hanya xG fields — jangan overwrite goals/form dari FotMob
                _apply_valid_xg_fields(
                    existing, s, _XG_FIELDS,
                    fill_only_keys=(
                        _VENUE_XG_COLUMNS
                        if _venue_write_is_fill_only(league, "tsdl")
                        else None
                    ),
                )
                logger.debug("Understat xG updated: %s [%s]", existing.team_name, league)
            else:
                logger.debug("Understat: tim tidak ada di DB — skip '%s' [%s]", s["team_name"], league)

        db.commit()
        _dual_write_generic_xg_snapshots(
            db,
            xg_list,
            source="understat",
            league=league,
            season=season,
        )
        logger.info("Understat xG merge done for %s", league)

    # ── thestatsdontlie xG layer: untuk liga yang tidak ada di Understat ──────
    elif league in TSDL_LEAGUES:
        logger.info("Fetching thestatsdontlie xG for %s", league)
        xg_list = scrape_tsdl_xg(league)
        if not xg_list:
            logger.warning("thestatsdontlie returned no data for %s", league)
            return

        league_rows = db.query(TeamStats).filter(
            TeamStats.league == league,
            TeamStats.season == season,
        ).all()
        for s in xg_list:
            existing = _team_stats_row_for_provider_name(
                league_rows,
                str(s.get("team_name") or ""),
            )
            if existing:
                _apply_valid_xg_fields(
                    existing, s, _XG_FIELDS | {"matches_played"},
                    fill_only_keys=(
                        _VENUE_XG_COLUMNS
                        if _venue_write_is_fill_only(league, "tsdl")
                        else None
                    ),
                )
                logger.debug("TSDL xG updated: %s [%s]", existing.team_name, league)
            else:
                logger.debug("TSDL: tim tidak ada di DB — skip '%s' [%s]", s["team_name"], league)

        db.commit()
        _dual_write_generic_xg_snapshots(
            db,
            xg_list,
            source="tsdl",
            league=league,
            season=season,
        )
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


def _visible_best_bet(match, best_bet):
    """Reject stale stored selections without rewriting prediction/settlement history."""
    return best_bet if _stored_best_bet_blocking_reason(match, best_bet) is None else None


def _stored_best_bet_blocking_reason(match, best_bet):
    from backend.services.best_bet_aggressive_service import displayed_contract_allowed
    from backend.core.betting_economics import BB_EXTREME_REFERENCE_EDGE_PP
    if not isinstance(best_bet, dict):
        return 'OUTSIDE_DISPLAYED_MARKETS'
    if getattr(match, 'status', None) == 'scheduled' and best_bet.get('policy_version') == 'displayed_markets_net_ev_v3':
        edge = best_bet.get('reference_edge_pp')
        try:
            if edge is not None and abs(float(edge)) > BB_EXTREME_REFERENCE_EDGE_PP:
                return 'EXTREME_REFERENCE_EDGE'
        except (TypeError, ValueError):
            pass
    cards = {}
    for pred in sorted(getattr(match, 'predictions', []) or [], key=lambda p: (p.created_at or datetime.min, p.id or 0)):
        cards[pred.prediction_type] = {'prediction': pred.prediction_value, 'gated': bool(pred.is_gated)}
    return None if displayed_contract_allowed(cards, best_bet) else 'OUTSIDE_DISPLAYED_MARKETS'


def _match_to_dict(m: Match) -> dict:
    import json as _json
    best_bet = None
    if getattr(m, "best_bet", None):
        try:
            best_bet = _json.loads(m.best_bet)
            # Public API compatibility: economic Best Bet stores the frozen
            # executable quote as `entry_odds`; the UI contract historically
            # consumed `odds`.
            if isinstance(best_bet, dict) and "odds" not in best_bet:
                best_bet["odds"] = best_bet.get("entry_odds")
            if isinstance(best_bet, dict) and best_bet.get("policy_version") == "displayed_markets_net_ev_v3":
                from backend.services.deepseek_best_bet_service import settlement_risk_summary
                safe_summary = settlement_risk_summary(best_bet)
                if safe_summary:
                    best_bet["deepseek_risk_summary"] = safe_summary
        except Exception:
            pass
    best_bet_suppressed = None
    if getattr(m, "best_bet_suppressed", None):
        try:
            best_bet_suppressed = _json.loads(m.best_bet_suppressed)
        except Exception:
            pass
    blocking_reason = _stored_best_bet_blocking_reason(m, best_bet) if best_bet else None
    if blocking_reason:
        best_bet_suppressed = {'candidate': best_bet, 'blocking_reason_codes': [blocking_reason]}
        best_bet = None
    prediction_readiness = None
    try:
        latest_prediction = max(
            getattr(m, "predictions", []) or [],
            key=lambda p: p.created_at or datetime.min,
            default=None,
        )
        if latest_prediction and getattr(latest_prediction, "feature_snapshot", None):
            feature_snapshot = _json.loads(latest_prediction.feature_snapshot)
            prediction_readiness = feature_snapshot.get("prediction_readiness")
    except Exception:
        prediction_readiness = None
    return {
        "id": m.id,
        "home_team": m.home_team,
        "away_team": m.away_team,
        "home_team_sofascore_id": getattr(m, "home_team_sofascore_id", None),
        "away_team_sofascore_id": getattr(m, "away_team_sofascore_id", None),
        # Identitas kanonik — dipakai UI agar `GET /stats` bisa menyeleksi
        # berbasis identitas alih-alih menebak dari substring nama.
        "home_canonical_team_id": getattr(m, "home_canonical_team_id", None),
        "away_canonical_team_id": getattr(m, "away_canonical_team_id", None),
        "match_date": m.match_date.isoformat() if m.match_date else None,
        "league": m.league,
        "status": m.status,
        "home_score": m.home_score,
        "away_score": m.away_score,
        "best_bet": best_bet,
        "best_bet_suppressed": best_bet_suppressed,
        "prediction_readiness": prediction_readiness,
    }


def _prediction_to_dict(p: Prediction, best_bet: dict | None = None) -> dict:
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
        "is_value_bet": bool(p.is_value_bet) and matches_final_best_bet(
            p.prediction_type, p.prediction_value, best_bet),
        "value_bet_edge": p.value_bet_edge,
        "market_implied_prob": p.market_implied_prob,
        "execution_status": p.execution_status,
        "quote_source": p.quote_source,
        "entry_odds": p.entry_odds,
        "model_probability": p.model_probability,
        "probability_policy_version": p.probability_policy_version,
        "odds": p.entry_odds,
        "is_gated": bool(p.is_gated),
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
    season: str | None = None,
):
    """
    Fit GAP logistic regression coefficients dari historical match data.
    train_only=true: hanya pakai data sebelum 6 bulan lalu (train set).
    season: musim TeamStats untuk fitting (mis. "2025-2026"). None = musim berjalan.
    """
    def _fit():
        from backend.core.math.gap import fit_gap_model
        from backend.core.eval.split import get_cutoff_date
        cutoff = get_cutoff_date() if train_only else None
        result = fit_gap_model(db, cutoff_date=cutoff, season=season)
        logger.info(f"[GAP] Fit complete (train_only={train_only}, season={season}): {result}")
    background_tasks.add_task(_fit)
    return {"message": "GAP model fitting started in background", "train_only": train_only, "season": season}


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
    league_rows = db.query(TeamStats).filter(
        TeamStats.league == ts_league,
    ).all()
    for s in xg_list:
        tsdl_name = s["team_name"]
        existing = _team_stats_row_for_provider_name(league_rows, tsdl_name)
        mapped_name = existing.team_name if existing else tsdl_name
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
    season = canonical_season(league)

    # Guard xG-nol (2026-07-19): xG/xGA = 0.0 untuk tim yang SUDAH main bukan nilai
    # valid — itu sentinel "kolom sumber kosong" (TSDL Uruguayan Primera: nama+MP
    # ter-parse benar, semua xG 0.0 → 16 baris DB ke-nol-kan diam-diam sejak 07-13).
    # Nol ditolak (jangan timpa data lama); kolom non-xG (matches_played/ppda) bebas.
    _zero_teams: list[str] = []

    updated, not_found = 0, []
    league_rows = db.query(TeamStats).filter(
        TeamStats.league == league,
        TeamStats.season == season,
    ).all()
    for s in xg_list:
        provider_name = str(s.get("team_name") or "")
        existing = _team_stats_row_for_provider_name(league_rows, provider_name)
        if not existing:
            not_found.append(provider_name)
            continue
        _core = s.get("xg_per_match")
        if _core is not None and not _valid_xg_provider_value(_core):
            _zero_teams.append(provider_name)
        _apply_valid_xg_fields(
            existing, s, fields,
            fill_only_keys=(
                _VENUE_XG_COLUMNS
                if _venue_write_is_fill_only(league, source)
                else None
            ),
        )
        updated += 1

    db.commit()
    _dual_write_generic_xg_snapshots(
        db,
        xg_list,
        source=source,
        league=league,
        season=season,
    )
    if _zero_teams:
        logger.warning(
            "scrape/xg: %s (%s) — %d/%d tim ber-xG 0.0 → DITOLAK (sumber kosong, "
            "data lama dipertahankan). Cek URL/musim TSDL untuk liga ini.",
            league, source, len(_zero_teams), len(xg_list),
        )
    logger.info("scrape/xg: %s — %d updated, %d not found (%s)", league, updated, len(not_found), source)
    return {
        "league": league, "source": source, "updated": updated, "not_found": not_found,
        "zero_xg_rejected": len(_zero_teams),
        **({"warning": f"{len(_zero_teams)}/{len(xg_list)} tim ber-xG 0.0 — sumber kosong, tidak ditulis"}
           if _zero_teams else {}),
    }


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
    season: str | None = None,
):
    """
    Fit Dixon-Coles rho parameter dari historical match data via MLE.
    Hasil disimpan ke dc_rho.json dan langsung dipakai oleh ensemble model.
    train_only=true: hanya pakai data sebelum 6 bulan lalu (train set).
    season: musim TeamStats untuk lambda fitting. None = musim berjalan.
    """
    def _fit():
        from backend.core.math.dc_fit import fit_dc_rho
        from backend.core.eval.split import get_cutoff_date
        cutoff = get_cutoff_date() if train_only else None
        result = fit_dc_rho(db, cutoff_date=cutoff, season=season)
        logger.info(f"[DC fit] Complete (season={season}): {result}")
    background_tasks.add_task(_fit)
    return {"message": "DC rho fitting started in background", "train_only": train_only, "season": season}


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
    season: str | None = None,
):
    """
    Fit GAP BTTS logistic regression coefficients dari historical match data.
    train_only=true: hanya pakai data sebelum 6 bulan lalu (train set).
    season: musim TeamStats untuk fitting. None = musim berjalan.
    """
    def _fit():
        from backend.core.math.gap import fit_gap_btts_model
        from backend.core.eval.split import get_cutoff_date
        cutoff = get_cutoff_date() if train_only else None
        result = fit_gap_btts_model(db, cutoff_date=cutoff, season=season)
        logger.info(f"[GAP-BTTS] Fit complete (train_only={train_only}, season={season}): {result}")
    background_tasks.add_task(_fit)
    return {"message": "GAP BTTS model fitting started in background", "train_only": train_only, "season": season}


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
        # Tidak perlu reload cache: remap Platt final di market_service membaca
        # koefisien fresh dari disk tiap prediksi (load_platt_coeffs()).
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


@router.get("/eval/calibration-by-regime")
def get_calibration_by_regime(
    db: Session = Depends(get_db),
    lookback_days: int | None = None,
    train_only: bool = False,
):
    """Kalibrasi (log-loss + ignorance + Brier + reliability) di-SPLIT per rezim:
    guard_fired, totals_disagree, x_confed, neutral_venue — plus overall + per-market.
    #3 review eksternal: measure-before-mutate. train_only=True → pakai cutoff split
    (hindari kontaminasi test set saat menilai gate/haircut)."""
    from backend.core.eval.regime import calibration_by_regime
    cutoff = None
    if train_only:
        from backend.core.eval.split import get_cutoff_date
        cutoff = get_cutoff_date()
    return calibration_by_regime(db, cutoff_date=cutoff, lookback_days=lookback_days)


@router.get("/calibration/coefficients")
def get_platt_coefficients():
    """Lihat Platt scaling coefficients saat ini (dari platt_coefficients.json)."""
    from backend.core.eval.calibration import load_platt_coeffs
    coeffs = load_platt_coeffs()
    if not coeffs:
        return {"message": "Belum di-fit. Jalankan POST /api/calibration/fit terlebih dahulu."}
    return coeffs


@router.post("/eval/toggle")
def eval_toggle(
    ou_edge_floor: float | None = None,
    ou_market_anchor_lambda: float | None = None,
    ah_shallow_gate: int | None = None,
    ah_near_level_gate: int | None = None,
    dc_ratings_weight: float | None = None,
    dc_nt_weight: float | None = None,
    ou_league_block: str | None = None,
    ou_suppress_lines: str | None = None,
):
    """
    Update runtime toggle vars untuk backtest sweep.
    Changes take effect immediately — no server restart needed.

    ou_edge_floor : minimum edge (%) for O/U to compete as BB (default 1.5)
    ou_market_anchor_lambda: bobot probabilitas MODEL untuk O/U, sisanya ke implied
        pasar → p' = λ·p + (1−λ)·implied. 1.0 = mati (default). λ<1 menaikkan ambang
        floor efektif jadi floor/λ (λ=0.33 → 4.55%) dan menarik probabilitas yang
        dilaporkan ke pasar. env OU_MARKET_ANCHOR_LAMBDA.
    ah_shallow_gate: 1=on (block Away +0.50 / Away -0.25), 0=off
    ah_near_level_gate: 1=on (gate AH saat |line| < 0.50 — forward n=212 ROI −19.6%),
        0=off. env AH_NEAR_LEVEL_GATE. Gate ini men-set `gated`, jadi efeknya
        TERUKUR di tabel forward-eval (beda dari exclusion BB-only).
    dc_ratings_weight: bobot blend λ DC-ratings liga (0=off … 1=full DC), env DC_RATINGS_WEIGHT
    dc_nt_weight: bobot blend λ DC-ratings NT (0=off … 1=full), env DC_NT_WEIGHT (default 0.75)
    ou_league_block: daftar liga (dipisah koma) yang O/U-nya di-ABSTAIN dari best_bet
        (arm seleksi), env OU_LEAGUE_BLOCK. ou_suppress_lines: garis O/U yang di-ABSTAIN, env OU_SUPPRESS_LINES.
    """
    import backend.services.market_service as _ms
    from backend.core.math import dc_ratings as _dcr
    from backend.core.math import dc_ratings_nt as _dcnt
    changes = {}
    if ou_edge_floor is not None:
        _ms._OU_EDGE_FLOOR_CFG = ou_edge_floor
        changes["ou_edge_floor"] = ou_edge_floor
    if ou_market_anchor_lambda is not None:
        if not 0.0 < ou_market_anchor_lambda <= 1.0:
            raise HTTPException(
                status_code=400,
                detail="ou_market_anchor_lambda harus di (0,1]; 1.0 = anchor mati",
            )
        _ms._OU_MARKET_ANCHOR_LAMBDA_CFG = ou_market_anchor_lambda
        changes["ou_market_anchor_lambda"] = ou_market_anchor_lambda
    if ah_shallow_gate is not None:
        _ms._AH_SHALLOW_GATE_CFG = ah_shallow_gate
        changes["ah_shallow_gate"] = ah_shallow_gate
    if ah_near_level_gate is not None:
        _ms._AH_NEAR_LEVEL_GATE_CFG = ah_near_level_gate
        changes["ah_near_level_gate"] = ah_near_level_gate
    if dc_ratings_weight is not None:
        _dcr.DC_RATINGS_WEIGHT = dc_ratings_weight
        changes["dc_ratings_weight"] = dc_ratings_weight
    if dc_nt_weight is not None:
        _dcnt.DC_NT_WEIGHT = dc_nt_weight
        changes["dc_nt_weight"] = dc_nt_weight
    if ou_league_block is not None:
        _ms._OU_LEAGUE_BLOCK_CFG = {
            x.strip().lower() for x in ou_league_block.replace(";", ",").split(",") if x.strip()
        }
        changes["ou_league_block"] = sorted(_ms._OU_LEAGUE_BLOCK_CFG)
    if ou_suppress_lines is not None:
        _ms._OU_SUPPRESS_LINES_CFG = {
            float(x) for x in ou_suppress_lines.replace(";", ",").split(",") if x.strip()
        }
        changes["ou_suppress_lines"] = sorted(_ms._OU_SUPPRESS_LINES_CFG)
    current = {
        "ou_edge_floor":   _ms._OU_EDGE_FLOOR_CFG,
        "ou_market_anchor_lambda": _ms._OU_MARKET_ANCHOR_LAMBDA_CFG,
        "ah_shallow_gate": _ms._AH_SHALLOW_GATE_CFG,
        "ah_near_level_gate": _ms._AH_NEAR_LEVEL_GATE_CFG,
        "dc_ratings_weight": _dcr.DC_RATINGS_WEIGHT,
        "dc_nt_weight": _dcnt.DC_NT_WEIGHT,
        "ou_league_block": sorted(_ms._OU_LEAGUE_BLOCK_CFG),
        "ou_suppress_lines": sorted(_ms._OU_SUPPRESS_LINES_CFG),
    }
    return {"changed": changes, "current": current}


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


# ── WhoScored Forward Eval ────────────────────────────────────────────────────

@router.post("/eval/forward-eval/evaluate")
def fwd_eval_evaluate(
    lookback_days: int = 180,
    db: Session = Depends(get_db),
):
    """
    Fill log_loss / brier / hit_* on all un-evaluated ForwardEvalSnapshot rows
    whose match is finished. Call this after matches complete.

    Returns: {evaluated, skipped, errors}.
    """
    from backend.core.eval.forward_eval_metrics import evaluate_finished_snapshots
    return evaluate_finished_snapshots(db, lookback_days=lookback_days)


@router.get("/eval/forward-eval/summary")
def fwd_eval_summary(
    lookback_days: int = 90,
    min_samples: int = 5,
    validity: str = "FORWARD_VALID_WHOSCORED_CANDIDATE",
    db: Session = Depends(get_db),
):
    """
    Legacy-only comparison: production_current vs whoscored_candidate.

    Provider-neutral production shadow evaluation uses source-arbitration
    snapshots instead; use this endpoint only when the explicit legacy
    WhoScored diagnostic has been enabled.

    Includes:
      - Per-snapshot-type log loss, Brier score, hit rate
      - Paired delta (candidate − production per match)
      - Lambda delta, confidence delta
      - Outlier cases (|delta_log_loss| > 0.5)
      - Gate recommendation (HOLD / READY_TO_PROMOTE)

    Query params:
      lookback_days: window for snapshots (default 90)
      min_samples:   threshold for "enough data" recommendation (default 5)
      validity:      legacy candidate validity filter (default FORWARD_VALID_WHOSCORED_CANDIDATE)
    """
    from backend.core.eval.forward_eval_metrics import get_forward_eval_summary
    return get_forward_eval_summary(
        db,
        lookback_days=lookback_days,
        min_valid_samples=min_samples,
        validity_filter=validity,
    )


@router.get("/eval/forward-eval/snapshots")
def fwd_eval_snapshots(
    match_id: int | None = None,
    snapshot_type: str | None = None,
    validity: str | None = None,
    evaluated: bool | None = None,
    limit: int = 50,
    db: Session = Depends(get_db),
):
    """
    List ForwardEvalSnapshot rows with optional filters.

    Useful for inspecting individual match comparisons.
    """
    from backend.models.database import ForwardEvalSnapshot
    q = db.query(ForwardEvalSnapshot)
    if match_id is not None:
        q = q.filter(ForwardEvalSnapshot.match_id == match_id)
    if snapshot_type:
        q = q.filter(ForwardEvalSnapshot.snapshot_type == snapshot_type)
    if validity:
        q = q.filter(ForwardEvalSnapshot.validity_label == validity)
    if evaluated is True:
        q = q.filter(ForwardEvalSnapshot.evaluated_at.isnot(None))
    elif evaluated is False:
        q = q.filter(ForwardEvalSnapshot.evaluated_at.is_(None))
    rows = q.order_by(ForwardEvalSnapshot.computed_at.desc()).limit(limit).all()
    return [
        {
            "id":              r.id,
            "match_id":        r.match_id,
            "snapshot_type":   r.snapshot_type,
            "provider":        r.provider,
            "validity_label":  r.validity_label,
            "computed_at":     r.computed_at.isoformat() if r.computed_at else None,
            "kickoff_time":    r.kickoff_time.isoformat() if r.kickoff_time else None,
            "lambda_home":     r.lambda_home,
            "lambda_away":     r.lambda_away,
            "prob_home":       r.prob_home,
            "prob_draw":       r.prob_draw,
            "prob_away":       r.prob_away,
            "prob_over25":     r.prob_over25,
            "pick_1x2":        r.pick_1x2,
            "conf_1x2":        r.conf_1x2,
            "ws_shots_home":   r.ws_shots_home,
            "ws_shots_away":   r.ws_shots_away,
            "ws_dps_home":     r.ws_dps_home,
            "ws_dps_away":     r.ws_dps_away,
            "ws_blend_alpha":  r.ws_blend_alpha,
            "ws_league_avg_shots": r.ws_league_avg_shots,
            "outcome_result":  r.outcome_result,
            "log_loss_1x2":    r.log_loss_1x2,
            "brier_1x2":       r.brier_1x2,
            "hit_1x2":         r.hit_1x2,
            "log_loss_ou":     r.log_loss_ou,
            "brier_ou":        r.brier_ou,
            "evaluated_at":    r.evaluated_at.isoformat() if r.evaluated_at else None,
        }
        for r in rows
    ]


@router.get("/eval/forward-eval/config")
def fwd_eval_config():
    """Return current forward eval configuration flags."""
    from backend.core.shadow.provider_config import (
        WHOSCORED_PRODUCTION_WIRE_ENABLED,
        WHOSCORED_CANDIDATE_SHADOW_ENABLED,
        WS_BLEND_ALPHA,
        TEAM_STATS_PROVIDER,
    )
    return {
        "WHOSCORED_PRODUCTION_WIRE_ENABLED":  WHOSCORED_PRODUCTION_WIRE_ENABLED,
        "WHOSCORED_CANDIDATE_SHADOW_ENABLED": WHOSCORED_CANDIDATE_SHADOW_ENABLED,
        "WS_BLEND_ALPHA":                     WS_BLEND_ALPHA,
        "TEAM_STATS_PROVIDER":                TEAM_STATS_PROVIDER,
        "safety_note": (
            "WhoScored forward eval is legacy-only. Source-arbitration "
            "snapshots are the authoritative provider-neutral shadow record."
        ),
    }


class WhoScoredBacktestRequest(BaseModel):
    league:        str   = "Bundesliga"
    season:        str   = "2025-2026"
    provider:      str   = "whoscored"
    disable_llm:   bool  = True
    validity_label: str  = "BACKFILL_DIAGNOSTIC_ONLY"
    data_validity:  str  = "LEAKY_FULL_SEASON_STATS"
    ws_blend_alpha: float = 0.25


@router.post("/eval/whoscored-backtest")
def run_whoscored_backtest(
    req: WhoScoredBacktestRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Run WhoScored diagnostic backtest for a finished league season.

    WARNING — BACKFILL_DIAGNOSTIC_ONLY:
      Uses full-season WhoScored stats (look-ahead bias).
      Does NOT modify production data.
      Does NOT affect forward eval promotion gates.
      LLM is never called (disable_llm=true enforced).
      Output status is always DIAGNOSTIC_BACKTEST_COMPLETE.
    """
    from backend.core.eval.whoscored_backtest import (
        BacktestConfig, run_backtest, format_report, run_to_dict
    )

    if not req.disable_llm:
        return {"error": "disable_llm must be true for diagnostic backtest"}

    config = BacktestConfig(
        league=req.league,
        season=req.season,
        ws_blend_alpha=req.ws_blend_alpha,
        validity_label=req.validity_label,
        data_validity=req.data_validity,
    )

    run = run_backtest(config, db)
    result = run_to_dict(run)
    result["report"] = format_report(run)


# ─── WhoScored competition stats scrape ──────────────────────────────────────

_WC2026_STAGES = [
    (25505, "World Cup Grp. Stages", "completed"),
    (23753, "World Cup Grp. A",      "completed"),
    (23754, "World Cup Grp. B",      "completed"),
    (23755, "World Cup Grp. C",      "completed"),
    (23756, "World Cup Grp. D",      "completed"),
    (23757, "World Cup Grp. E",      "completed"),
    (23758, "World Cup Grp. F",      "completed"),
    (23759, "World Cup Grp. G",      "completed"),
    (23760, "World Cup Grp. H",      "completed"),
    (23761, "World Cup Grp. I",      "completed"),
    (23762, "World Cup Grp. J",      "completed"),
    (23763, "World Cup Grp. K",      "completed"),
    (23764, "World Cup Grp. L",      "completed"),
    (23752, "World Cup Final Stage", "active"),
]
_WC2026_SLUG = "international-fifa-world-cup-2026"


@router.post("/scrape/whoscored/wc2026")
def scrape_whoscored_wc2026(
    stage_id: int | None = None,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
):
    """
    Scrape WhoScored team statistics untuk FIFA World Cup 2026.

    - stage_id=None (default): scrape semua stage sekaligus (background task)
    - stage_id=25505: hanya Grp. Stages aggregate
    - stage_id lain: hanya stage tersebut

    Data disimpan ke whoscored_team_stats_canonical + whoscored_teams.
    Setelah selesai, backfill team_provider_ids otomatis dijalankan.
    """
    from backend.services.whoscored_mapping_service import collect_whoscored_mapping, WhoScoredCollectSpec
    from backend.scraper.whoscored_http import init_session
    from backend.tools.backfill_team_identity_from_whoscored import backfill as backfill_team_ids

    targets = (
        [(s, n, st) for s, n, st in _WC2026_STAGES if s == stage_id]
        if stage_id else _WC2026_STAGES
    )
    if not targets:
        raise HTTPException(400, detail=f"stage_id={stage_id} tidak ada di WC 2026 stage list")

    def _run():
        local_db = SessionLocal()
        try:
            init_session()
            results = []
            for sid, sname, status in targets:
                spec = WhoScoredCollectSpec(
                    league_key_internal="fifa.world_cup",
                    region_id=247,
                    tournament_id=36,
                    season_id=10498,
                    stage_id=sid,
                    stage_name=sname,
                    stage_slug=_WC2026_SLUG,
                    tournament_name="FIFA World Cup",
                    season_label="2026",
                    season_key_canonical="2026",
                    competition_type="world_cup",
                    is_national_team=True,
                    confederation=None,
                    stage_status=status,
                    stage_coverage_type="full" if status == "completed" else "partial",
                    stats_url=(
                        f"https://www.whoscored.com/regions/247/tournaments/36"
                        f"/seasons/10498/stages/{sid}/teamstatistics/{_WC2026_SLUG}"
                    ),
                    scopes=("Overall", "Home", "Away"),
                    include_detailed=(sid == 25505),  # only aggregate stage
                )
                try:
                    r = collect_whoscored_mapping(local_db, spec)
                    results.append({"stage_id": sid, "stage_name": sname, "ok": r.get("ok"), "teams": r.get("teams"), "canonical_rows": r.get("canonical_rows")})
                    logger.info(f"[WC2026] stage={sid} {sname}: teams={r.get('teams')} canonical={r.get('canonical_rows')}")
                except Exception as e:
                    logger.error(f"[WC2026] stage={sid} {sname} FAILED: {e}")
                    results.append({"stage_id": sid, "stage_name": sname, "ok": False, "error": str(e)})
                    # Kegagalan flush/commit (mis. IntegrityError) meracuni transaksi
                    # session — tanpa rollback, SEMUA query/upsert berikutnya (stage
                    # lain, backfill_team_ids) ikut mati dengan PendingRollbackError.
                    local_db.rollback()
            backfill_team_ids(national_teams_first=True, include_clubs=False, db=local_db)
            ok_count = sum(1 for r in results if r.get("ok"))
            logger.info(f"[WC2026] Done. {ok_count}/{len(results)} stages OK")
        except Exception as e:
            logger.exception(f"[WC2026] scrape failed: {e}")
        finally:
            local_db.close()

    background_tasks.add_task(_run)
    return {
        "message": f"WC 2026 WhoScored stats scraping dimulai ({len(targets)} stage{'s' if len(targets) > 1 else ''})",
        "stages": [{"stage_id": s, "stage_name": n} for s, n, _ in targets],
    }
    return result
