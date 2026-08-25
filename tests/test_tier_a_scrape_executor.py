from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, ScrapeJob
from backend.services import scrape_executor_service as executor
from backend.services.scrape_job_service import ScrapeJobService
from backend.services.tier_a_whoscored_service import TierAWhoScoredError


def _job_database(tmp_path, monkeypatch, league_keys: list[str]):
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    job = ScrapeJobService(db).create_scrape_job(
        "TIER_A_TEAM_STATS",
        "all",
        "whoscored-tier-a",
        "force_refresh",
        {"provider": "whoscored", "league_keys": league_keys},
        total_items=len(league_keys),
    )
    job_id = job.id
    db.close()
    monkeypatch.setattr(executor, "SessionLocal", Session)
    return engine, Session, job_id


def test_executor_runs_leagues_sequentially_and_persists_compact_progress(
    tmp_path, monkeypatch
) -> None:
    engine, Session, job_id = _job_database(
        tmp_path,
        monkeypatch,
        ["eng.1", "esp.1", "ger.1"],
    )
    calls: list[str] = []

    observed_job_ids: list[int] = []

    def run(_db, league_key: str, *, scrape_job_id: int | None = None):
        calls.append(league_key)
        observed_job_ids.append(scrape_job_id)
        if league_key == "esp.1":
            raise TierAWhoScoredError(
                "PROVIDER_STATS_INCOMPLETE",
                "incomplete",
                status_code=502,
                context={"n_teams": 19, "expected_teams": 20},
            )
        return {
            "league_key": league_key,
            "competition": league_key,
            "target_season": "2026/2027",
            "provider_season": "2026/2027",
            "n_teams": 20,
            "saved_teams": 20,
            "snapshot_count": 60,
            "records": [{"large": "provider payload must not enter job result"}],
        }

    monkeypatch.setattr(executor, "run_tier_a_team_stats", run, raising=False)
    try:
        outcome = executor.execute_scrape_job(job_id)
        db = Session()
        job = db.get(ScrapeJob, job_id)

        assert outcome["status"] == "PARTIAL_SUCCESS"
        assert calls == ["eng.1", "esp.1", "ger.1"]
        assert observed_job_ids == [job_id, job_id, job_id]
        assert job.status == "PARTIAL_SUCCESS"
        assert (job.processed_items, job.success_count, job.failed_count, job.skipped_count) == (3, 2, 1, 0)
        assert [item["status"] for item in job.result_json["items"]] == [
            "SUCCESS",
            "FAILED",
            "SUCCESS",
        ]
        assert job.result_json["items"][1]["code"] == "PROVIDER_STATS_INCOMPLETE"
        assert all("records" not in item for item in job.result_json["items"])
        db.close()
    finally:
        engine.dispose()


def test_executor_circuit_breaks_provider_outage_and_skips_remaining_leagues(
    tmp_path, monkeypatch
) -> None:
    engine, Session, job_id = _job_database(
        tmp_path,
        monkeypatch,
        ["eng.1", "esp.1", "ger.1"],
    )
    calls: list[str] = []

    def run(_db, league_key: str, *, scrape_job_id: int | None = None):
        calls.append(league_key)
        assert scrape_job_id == job_id
        raise TierAWhoScoredError(
            "PROVIDER_TRANSPORT_UNAVAILABLE",
            "WhoScored unavailable",
            status_code=503,
            context={"league_key": league_key},
        )

    monkeypatch.setattr(executor, "run_tier_a_team_stats", run, raising=False)
    try:
        outcome = executor.execute_scrape_job(job_id)
        db = Session()
        job = db.get(ScrapeJob, job_id)

        assert outcome["status"] == "FAILED"
        assert calls == ["eng.1"]
        assert job.status == "FAILED"
        assert (job.processed_items, job.success_count, job.failed_count, job.skipped_count) == (3, 0, 1, 2)
        assert [item["status"] for item in job.result_json["items"]] == [
            "FAILED",
            "SKIPPED_PROVIDER_ABORT",
            "SKIPPED_PROVIDER_ABORT",
        ]
        db.close()
    finally:
        engine.dispose()


def test_executor_observes_cancellation_before_starting_the_next_league(
    tmp_path, monkeypatch
) -> None:
    engine, Session, job_id = _job_database(
        tmp_path,
        monkeypatch,
        ["eng.1", "esp.1"],
    )
    calls: list[str] = []

    def run(db, league_key: str, *, scrape_job_id: int | None = None):
        calls.append(league_key)
        assert scrape_job_id == job_id
        ScrapeJobService(db).cancel_scrape_job(job_id)
        return {"league_key": league_key, "saved_teams": 20, "n_teams": 20}

    monkeypatch.setattr(executor, "run_tier_a_team_stats", run, raising=False)
    try:
        outcome = executor.execute_scrape_job(job_id)
        db = Session()
        job = db.get(ScrapeJob, job_id)

        assert outcome["status"] == "CANCELLED"
        assert calls == ["eng.1"]
        assert job.status == "CANCELLED"
        db.close()
    finally:
        engine.dispose()
