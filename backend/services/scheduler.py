import logging
from datetime import datetime
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from backend.models.database import SessionLocal, Match, TeamStats, Standing
from backend.scraper.espn import (
    scrape_fixtures as espn_fixtures,
    scrape_past_results as espn_past,
    scrape_standings as espn_standings,
    LEAGUES as ESPN_LEAGUES,
)
from backend.scraper.fbref import (
    scrape_fixtures as fbref_fixtures,
    scrape_team_stats as fbref_stats,
    LEAGUES as FBREF_LEAGUES,
)
from backend.scraper.understat import (
    scrape_team_stats as understat_stats,
    LEAGUES as UNDERSTAT_LEAGUES,
)
from backend.services.prediction_service import PredictionService

logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(timezone="UTC")

# Track last run times per job
_last_runs: dict[str, datetime | None] = {
    "scrape_fixtures": None,
    "scrape_standings": None,
    "scrape_fbref_stats": None,
    "auto_predict": None,
    "check_accuracy": None,
}


# ─── Job Definitions ──────────────────────────────────────────────────────────

def job_scrape_fixtures():
    """Scrape upcoming fixtures + past results dari ESPN untuk semua liga."""
    logger.info("[Scheduler] Running: scrape_fixtures")
    db = SessionLocal()
    try:
        for league_name in ESPN_LEAGUES:
            upcoming = espn_fixtures(league_name, days_ahead=14)
            past = espn_past(league_name, days_back=30)
            _upsert_fixtures(upcoming + past, db)
        _last_runs["scrape_fixtures"] = datetime.utcnow()
        logger.info("[Scheduler] scrape_fixtures done")
    except Exception as e:
        logger.error(f"[Scheduler] scrape_fixtures failed: {e}")
    finally:
        db.close()

    # Otomatis evaluasi akurasi setelah fixtures diupdate (skor bisa baru masuk)
    job_check_accuracy()


def job_scrape_standings():
    """Scrape klasemen dari ESPN untuk semua liga."""
    logger.info("[Scheduler] Running: scrape_standings")
    db = SessionLocal()
    try:
        for league_name in ESPN_LEAGUES:
            standings = espn_standings(league_name)
            _upsert_standings(standings, db)
        _last_runs["scrape_standings"] = datetime.utcnow()
        logger.info("[Scheduler] scrape_standings done")
    except Exception as e:
        logger.error(f"[Scheduler] scrape_standings failed: {e}")
    finally:
        db.close()


def job_scrape_fbref_stats():
    """Scrape statistik tim dari Understat (xG, xGA, form, dll) semua liga."""
    logger.info("[Scheduler] Running: scrape_fbref_stats (via Understat)")
    db = SessionLocal()
    try:
        for league_name in UNDERSTAT_LEAGUES:
            stats_list = understat_stats(league_name)
            # Buang key internal (_ppda, _wins, dll)
            clean_list = [{k: v for k, v in s.items() if not k.startswith("_")} for s in stats_list]
            _upsert_team_stats(clean_list, db)
            import time as _t; _t.sleep(3)  # jeda antar liga
        _last_runs["scrape_fbref_stats"] = datetime.utcnow()
        logger.info("[Scheduler] scrape_fbref_stats (Understat) done")
    except Exception as e:
        logger.error(f"[Scheduler] scrape_fbref_stats failed: {e}")
    finally:
        db.close()


def job_auto_predict(days_ahead: int = 2, model: str = "mistral"):
    """Generate prediksi otomatis untuk match dalam X hari ke depan."""
    logger.info(f"[Scheduler] Running: auto_predict (next {days_ahead} days)")
    db = SessionLocal()
    try:
        svc = PredictionService(db=db, model=model)
        result = svc.predict_batch(days_ahead=days_ahead)
        _last_runs["auto_predict"] = datetime.utcnow()
        logger.info(
            f"[Scheduler] auto_predict done — "
            f"{result.get('processed', 0)} processed, "
            f"{result.get('errors', 0)} errors"
        )
    except Exception as e:
        logger.error(f"[Scheduler] auto_predict failed: {e}")
    finally:
        db.close()


def job_check_accuracy():
    """Evaluasi akurasi prediksi vs hasil aktual."""
    logger.info("[Scheduler] Running: check_accuracy")
    db = SessionLocal()
    try:
        svc = PredictionService(db=db)
        result = svc.check_accuracy()
        _last_runs["check_accuracy"] = datetime.utcnow()
        logger.info(
            f"[Scheduler] check_accuracy done — "
            f"checked: {result.get('checked', 0)}, "
            f"accuracy: {result.get('accuracy_pct', 'N/A')}"
        )
    except Exception as e:
        logger.error(f"[Scheduler] check_accuracy failed: {e}")
    finally:
        db.close()


# ─── Scheduler Setup ──────────────────────────────────────────────────────────

def setup_scheduler():
    """Register semua jobs ke scheduler."""

    # Scrape fixtures setiap hari jam 06:00 UTC
    scheduler.add_job(
        job_scrape_fixtures,
        trigger=CronTrigger(hour=6, minute=0),
        id="scrape_fixtures",
        name="Scrape upcoming fixtures (ESPN)",
        replace_existing=True,
        misfire_grace_time=300,
    )

    # Scrape standings setiap hari jam 06:10 UTC
    scheduler.add_job(
        job_scrape_standings,
        trigger=CronTrigger(hour=6, minute=10),
        id="scrape_standings",
        name="Scrape standings (ESPN)",
        replace_existing=True,
        misfire_grace_time=300,
    )

    # Scrape FBref stats setiap Senin jam 07:00 UTC
    scheduler.add_job(
        job_scrape_fbref_stats,
        trigger=CronTrigger(day_of_week="mon", hour=7, minute=0),
        id="scrape_fbref_stats",
        name="Scrape team stats (FBref)",
        replace_existing=True,
        misfire_grace_time=600,
    )

    # Auto predict setiap hari jam 08:00 UTC (setelah scrape selesai)
    scheduler.add_job(
        job_auto_predict,
        trigger=CronTrigger(hour=8, minute=0),
        id="auto_predict",
        name="Auto predict upcoming matches",
        replace_existing=True,
        misfire_grace_time=600,
    )

    # Check accuracy setiap 3 jam
    scheduler.add_job(
        job_check_accuracy,
        trigger=IntervalTrigger(hours=3),
        id="check_accuracy",
        name="Check prediction accuracy",
        replace_existing=True,
        misfire_grace_time=300,
    )

    logger.info(f"[Scheduler] {len(scheduler.get_jobs())} jobs registered")


def get_scheduler_status() -> dict:
    """Return status semua jobs termasuk next run time."""
    jobs = []
    for job in scheduler.get_jobs():
        jobs.append({
            "id": job.id,
            "name": job.name,
            "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
            "last_run": _last_runs.get(job.id).isoformat() if _last_runs.get(job.id) else None,
        })
    return {
        "running": scheduler.running,
        "jobs": jobs,
    }


# ─── DB helpers (sync, dipakai dalam job) ─────────────────────────────────────

def _upsert_fixtures(fixtures: list[dict], db):
    for f in fixtures:
        espn_id = f.get("espn_id")
        if espn_id:
            existing = db.query(Match).filter(Match.sofascore_id == espn_id).first()
        else:
            existing = db.query(Match).filter(
                Match.home_team == f["home_team"],
                Match.away_team == f["away_team"],
                Match.league == f["league"],
                Match.match_date == f.get("match_date"),
            ).first()

        if existing:
            existing.status = f.get("status", existing.status)
            existing.home_score = f.get("home_score")
            existing.away_score = f.get("away_score")
            if espn_id and not existing.sofascore_id:
                existing.sofascore_id = espn_id
        else:
            db.add(Match(
                sofascore_id=espn_id,
                home_team=f["home_team"],
                away_team=f["away_team"],
                match_date=f.get("match_date"),
                league=f["league"],
                league_id=f.get("league_id"),
                season=f.get("season"),
                status=f.get("status", "scheduled"),
                home_score=f.get("home_score"),
                away_score=f.get("away_score"),
            ))
    db.commit()


def _upsert_standings(standings: list[dict], db):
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


def _upsert_team_stats(stats_list: list[dict], db):
    from backend.models.database import TeamStats
    for s in stats_list:
        existing = db.query(TeamStats).filter(
            TeamStats.team_name == s["team_name"],
            TeamStats.league == s["league"],
            TeamStats.season == s.get("season"),
        ).first()
        if existing:
            for k, v in s.items():
                setattr(existing, k, v)
        else:
            db.add(TeamStats(**s))
    db.commit()
