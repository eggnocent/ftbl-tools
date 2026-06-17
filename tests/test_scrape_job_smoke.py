from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, ScrapeJob, WhoScoredStage
from backend.services.scrape_job_service import ScrapeJobService
from backend.tools.smoke_test_scrape_job_executor import run_smoke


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

    monkeypatch.setattr("backend.tools.smoke_test_scrape_job_executor.SessionLocal", lambda: NonClosingSession())
    monkeypatch.setattr("backend.tools.smoke_test_scrape_job_executor.init_db", lambda: None)
    try:
        yield db
    finally:
        db.close()


def _stage(db):
    db.add(WhoScoredStage(
        provider="whoscored",
        league_key_internal="uefa.wc_qualifiers",
        season_id="2026",
        stage_id="22001",
        stage_name="Qualifiers",
        region_id=252,
        tournament_id=1,
        competition_type="international",
        status="OK",
        scan_status="OK",
    ))
    db.commit()


def test_smoke_dry_run_does_not_create_job(session):
    _stage(session)

    result = run_smoke("competition", "22001", "missing_only", execute=False)

    assert result["dry_run_status"] == "DRY_RUN"
    assert result["created_job_id"] is None
    assert session.query(ScrapeJob).count() == 0
    assert result["result"] == "PASS"


def test_smoke_execute_creates_and_reports_job(monkeypatch, session):
    _stage(session)

    def fake_execute(job_id):
        svc = ScrapeJobService(session)
        svc.mark_scrape_job_running(job_id)
        svc.update_scrape_job_progress(job_id, processed_delta=1, success_delta=1, result={"items": []})
        svc.mark_scrape_job_success(job_id, result={"items": [{"status": "SUCCESS"}]})
        return {"status": "SUCCESS"}

    monkeypatch.setattr("backend.services.scrape_executor_service.execute_scrape_job", fake_execute)

    result = run_smoke("competition", "22001", "missing_only", execute=True)

    assert result["created_job_id"]
    assert result["job_status_before"] == "QUEUED"
    assert result["job_status_after"] == "SUCCESS"
    assert result["processed_items"] == 1
    assert result["success_count"] == 1
    assert result["duplicate_canonical_keys"] == 0
    assert result["duplicate_raw_native_keys"] == 0


def test_smoke_execute_via_worker(monkeypatch, session):
    _stage(session)

    def fake_run_job(job_id, worker_id=None):
        svc = ScrapeJobService(session)
        claimed = svc.claim_job(job_id, worker_id or "test-worker")
        assert claimed is not None
        svc.update_scrape_job_progress(job_id, processed_delta=1, skipped_delta=1, result={"items": []})
        svc.mark_scrape_job_success(job_id, result={"items": [{"status": "SKIPPED_CACHE_HIT"}]})
        return {"status": "SUCCESS"}

    monkeypatch.setattr("backend.tools.smoke_test_scrape_job_executor.run_job", fake_run_job)

    result = run_smoke(
        "competition",
        "22001",
        "missing_only",
        execute=True,
        execute_via_worker=True,
        limit_items=1,
    )

    assert result["worker_mode"] == "worker"
    assert result["job_status_before"] == "QUEUED"
    assert result["job_status_after"] == "SUCCESS"
    assert result["processed_items"] == 1
    assert result["skipped_count"] == 1


def test_smoke_warns_when_force_refresh_lacks_raw_proof(monkeypatch, session):
    _stage(session)

    def fake_run_job(job_id, worker_id=None):
        svc = ScrapeJobService(session)
        claimed = svc.claim_job(job_id, worker_id or "test-worker")
        assert claimed is not None
        summary = {
            "provider_fetch_attempted": True,
            "provider_fetch_success": True,
            "used_cache": False,
            "raw_rows_inserted": 0,
            "raw_rows_updated": 0,
            "canonical_rows_inserted": 0,
            "canonical_rows_updated": 1,
            "skipped_reasons": [],
            "warnings": ["RAW_WRITE_PROOF_MISSING"],
        }
        svc.update_scrape_job_progress(job_id, processed_delta=1, success_delta=1, result=summary)
        svc.mark_scrape_job_success(job_id, result=summary)
        return {"status": "SUCCESS"}

    monkeypatch.setattr("backend.tools.smoke_test_scrape_job_executor.run_job", fake_run_job)

    result = run_smoke(
        "competition",
        "22001",
        "force_refresh",
        execute=True,
        execute_via_worker=True,
        limit_items=1,
    )

    assert result["result"] == "WARN"
    assert result["reason"] == "canonical write proof exists but raw write proof missing"


def test_smoke_passes_when_force_refresh_has_raw_and_canonical_proof(monkeypatch, session):
    _stage(session)

    def fake_run_job(job_id, worker_id=None):
        svc = ScrapeJobService(session)
        claimed = svc.claim_job(job_id, worker_id or "test-worker")
        assert claimed is not None
        summary = {
            "provider_fetch_attempted": True,
            "provider_fetch_success": True,
            "used_cache": False,
            "raw_rows_inserted": 0,
            "raw_rows_updated": 10,
            "canonical_rows_inserted": 0,
            "canonical_rows_updated": 2,
            "skipped_reasons": [],
            "warnings": [],
        }
        svc.update_scrape_job_progress(job_id, processed_delta=1, success_delta=1, result=summary)
        svc.mark_scrape_job_success(job_id, result=summary)
        return {"status": "SUCCESS"}

    monkeypatch.setattr("backend.tools.smoke_test_scrape_job_executor.run_job", fake_run_job)

    result = run_smoke(
        "competition",
        "22001",
        "force_refresh",
        execute=True,
        execute_via_worker=True,
        limit_items=1,
    )

    assert result["result"] == "PASS"
    assert result["raw_rows_updated"] == 10
    assert result["canonical_rows_updated"] == 2
