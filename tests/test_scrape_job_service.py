from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base
from backend.services.scrape_executor_service import execute_team_stats_scope_job
from backend.services.scrape_job_service import ScrapeJobService, scrape_job_to_dict


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        yield db
    finally:
        db.close()


def test_create_scrape_job_returns_queued(session):
    job = ScrapeJobService(session).create_scrape_job(
        "TEAM_STATS_SCOPE",
        "continent",
        "europe",
        "missing_only",
        {"estimated_items": 2, "steps": []},
    )

    assert job.status == "QUEUED"
    assert job.total_items == 2


def test_get_job_returns_progress(session):
    svc = ScrapeJobService(session)
    job = svc.create_scrape_job("TEAM_STATS_SCOPE", "continent", "europe", "missing_only", {}, total_items=4)
    svc.update_scrape_job_progress(job.id, processed_delta=1, success_delta=1)

    payload = scrape_job_to_dict(svc.get_scrape_job(job.id))

    assert payload["processed_items"] == 1
    assert payload["success_count"] == 1
    assert payload["progress_percent"] == 25.0


def test_progress_percent_zero_when_total_items_zero(session):
    job = ScrapeJobService(session).create_scrape_job(
        "TEAM_STATS_SCOPE",
        "competition",
        "stage-1",
        "missing_only",
        {},
        total_items=0,
    )

    payload = scrape_job_to_dict(job)

    assert payload["progress_percent"] == 0.0


def test_cancel_queued_job_works(session):
    svc = ScrapeJobService(session)
    job = svc.create_scrape_job("MATCH_LINEUP", "match", "10", "missing_only", {}, total_items=1)

    cancelled = svc.cancel_scrape_job(job.id)

    assert cancelled.status == "CANCELLED"
    assert cancelled.finished_at is not None


def test_cancelled_job_cannot_be_overwritten_by_stale_worker(session):
    Session = sessionmaker(bind=session.bind)
    worker_db = Session()
    cancel_db = Session()
    try:
        worker = ScrapeJobService(worker_db)
        job = worker.create_scrape_job(
            "TEAM_STATS",
            "all",
            "sofascore-tier-b",
            total_items=2,
            start_immediately=True,
        )
        worker.get_scrape_job(job.id)

        cancelled = ScrapeJobService(cancel_db).cancel_scrape_job(job.id)
        finished = worker.mark_scrape_job_success(job.id)

        assert cancelled.status == "CANCELLED"
        assert finished.status == "CANCELLED"
    finally:
        worker_db.close()
        cancel_db.close()


def test_active_sofascore_tier_job_is_unique_at_database_level(session):
    first = ScrapeJobService(session).create_scrape_job(
        "TEAM_STATS",
        "all",
        "sofascore-tier-b",
        total_items=2,
        start_immediately=True,
    )
    competing_db = sessionmaker(bind=session.bind)()
    try:
        with pytest.raises(IntegrityError):
            ScrapeJobService(competing_db).create_scrape_job(
                "TEAM_STATS",
                "all",
                "sofascore-tier-b",
                total_items=2,
                start_immediately=True,
            )
        competing_db.rollback()

        ScrapeJobService(session).mark_scrape_job_success(first.id)
        replacement = ScrapeJobService(competing_db).create_scrape_job(
            "TEAM_STATS",
            "all",
            "sofascore-tier-b",
            total_items=2,
            start_immediately=True,
        )
        assert replacement.id != first.id
    finally:
        competing_db.close()


def test_stale_sofascore_provider_lease_is_failed_before_replacement(session):
    service = ScrapeJobService(session)
    stale = service.create_scrape_job(
        "TEAM_STATS",
        "all",
        "sofascore-tier-b",
        total_items=2,
        start_immediately=True,
    )
    old = datetime.utcnow() - timedelta(hours=3)
    stale.heartbeat_at = old
    stale.started_at = old
    stale.created_at = old
    session.commit()

    recovered = service.fail_stale_scrape_jobs(
        job_type="TEAM_STATS",
        scope_type="all",
        scope_key_prefix="sofascore-tier-",
        stale_after_seconds=2 * 60 * 60,
    )
    replacement = service.create_scrape_job(
        "TEAM_STATS",
        "all",
        "sofascore-tier-c",
        total_items=2,
        start_immediately=True,
    )

    session.refresh(stale)
    assert recovered == 1
    assert stale.status == "FAILED"
    assert stale.finished_at is not None
    assert "stale job recovered" in stale.error_summary
    assert replacement.status == "RUNNING"


def test_fresh_sofascore_provider_lease_is_not_recovered(session):
    service = ScrapeJobService(session)
    active = service.create_scrape_job(
        "TEAM_STATS",
        "all",
        "sofascore-tier-b",
        total_items=2,
        start_immediately=True,
    )

    recovered = service.fail_stale_scrape_jobs(
        job_type="TEAM_STATS",
        scope_type="all",
        scope_key_prefix="sofascore-tier-",
        stale_after_seconds=2 * 60 * 60,
    )

    session.refresh(active)
    assert recovered == 0
    assert active.status == "RUNNING"


def test_known_not_available_team_stats_counted_as_skipped(monkeypatch, session):
    class NonClosingSession:
        def __getattr__(self, name):
            return getattr(session, name)

        def close(self):
            pass

    import backend.services.scrape_executor_service as executor_mod

    monkeypatch.setattr(executor_mod, "SessionLocal", lambda: NonClosingSession())
    svc = ScrapeJobService(session)
    job = svc.create_scrape_job(
        "TEAM_STATS_SCOPE",
        "competition",
        "123",
        "missing_only",
        {
            "plan": {
                "estimated_items": 1,
                "steps": [
                    {
                        "provider": "whoscored",
                        "action": "scrape_team_stats_stage",
                        "stage_id": "123",
                        "execution_status": "SKIPPED_NOT_AVAILABLE",
                    }
                ],
            }
        },
        total_items=1,
    )

    execute_team_stats_scope_job(job)
    session.refresh(job)

    assert job.status == "SUCCESS"
    assert job.skipped_count == 1
    assert job.failed_count == 0
