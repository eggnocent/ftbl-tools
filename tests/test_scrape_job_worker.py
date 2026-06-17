from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base
from backend.services.scrape_job_service import ScrapeJobService
from backend.tools.scrape_job_worker import run_once


@pytest.fixture
def session(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    class NonClosingSession:
        def __getattr__(self, name):
            return getattr(db, name)

        def close(self):
            pass

    monkeypatch.setattr("backend.tools.scrape_job_worker.SessionLocal", lambda: NonClosingSession())
    monkeypatch.setattr("backend.tools.scrape_job_worker.init_db", lambda: None)
    try:
        yield db
    finally:
        db.close()


def _job(session, job_type="TEAM_STATS_SCOPE"):
    return ScrapeJobService(session).create_scrape_job(
        job_type,
        "competition",
        "22001",
        "missing_only",
        {"plan": {"estimated_items": 1, "steps": [{"status": "SUCCESS"}]}},
        total_items=1,
    )


def test_worker_claims_queued_job(session):
    job = _job(session)

    claimed = ScrapeJobService(session).claim_job(job.id, "worker-a")

    assert claimed is not None
    assert claimed.status == "RUNNING"
    assert claimed.worker_id == "worker-a"
    assert claimed.heartbeat_at is not None


def test_worker_does_not_claim_cancelled_job(session):
    svc = ScrapeJobService(session)
    job = _job(session)
    svc.cancel_scrape_job(job.id)

    assert svc.claim_job(job.id, "worker-a") is None


def test_worker_does_not_claim_completed_job(session):
    svc = ScrapeJobService(session)
    job = _job(session)
    svc.mark_scrape_job_success(job.id, result={"items": []})

    assert svc.claim_job(job.id, "worker-a") is None


def test_worker_prevents_double_claim(session):
    svc = ScrapeJobService(session)
    job = _job(session)

    first = svc.claim_job(job.id, "worker-a")
    second = svc.claim_job(job.id, "worker-b")

    assert first is not None
    assert second is None


def test_worker_updates_queued_running_success(monkeypatch, session):
    def fake_execute(job_id):
        svc = ScrapeJobService(session)
        svc.update_scrape_job_progress(job_id, processed_delta=1, success_delta=1, result={"items": []})
        svc.mark_scrape_job_success(job_id, result={"items": [{"status": "SUCCESS"}]})
        return {"status": "SUCCESS"}

    monkeypatch.setattr("backend.tools.scrape_job_worker.execute_scrape_job", fake_execute)
    job = _job(session)

    result = run_once(max_jobs=1, worker_id="worker-a")[0]
    session.refresh(job)

    assert result["status"] == "SUCCESS"
    assert job.status == "SUCCESS"
    assert job.worker_id == "worker-a"
    assert job.processed_items == 1


def test_worker_handles_partial_success(monkeypatch, session):
    def fake_execute(job_id):
        svc = ScrapeJobService(session)
        svc.update_scrape_job_progress(job_id, processed_delta=1, skipped_delta=1, result={"items": []})
        svc.mark_scrape_job_partial(job_id, result={"items": [{"status": "SKIPPED_NOT_IMPLEMENTED"}]})
        return {"status": "PARTIAL_SUCCESS"}

    monkeypatch.setattr("backend.tools.scrape_job_worker.execute_scrape_job", fake_execute)
    job = _job(session)

    run_once(max_jobs=1, worker_id="worker-a")
    session.refresh(job)

    assert job.status == "PARTIAL_SUCCESS"
    assert job.skipped_count == 1


def test_worker_handles_failed(monkeypatch, session):
    def fake_execute(job_id):
        svc = ScrapeJobService(session)
        svc.update_scrape_job_progress(job_id, processed_delta=1, failed_delta=1, error_summary="boom")
        svc.mark_scrape_job_failed(job_id, error_summary="boom", result={"items": [{"status": "FAILED"}]})
        return {"status": "FAILED"}

    monkeypatch.setattr("backend.tools.scrape_job_worker.execute_scrape_job", fake_execute)
    job = _job(session)

    run_once(max_jobs=1, worker_id="worker-a")
    session.refresh(job)

    assert job.status == "FAILED"
    assert job.failed_count == 1
    assert job.error_summary == "boom"


def test_worker_updates_heartbeat(monkeypatch, session):
    monkeypatch.setattr("backend.tools.scrape_job_worker.execute_scrape_job", lambda job_id: {"status": "SUCCESS"})
    job = _job(session)

    ScrapeJobService(session).claim_job(job.id, "worker-a")
    before = job.heartbeat_at
    updated = ScrapeJobService(session).update_heartbeat(job.id, "worker-a")

    assert updated.heartbeat_at is not None
    assert updated.heartbeat_at >= before
