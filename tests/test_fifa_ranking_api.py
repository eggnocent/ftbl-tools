from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.routes import router
from backend.core import config
from backend.models.database import Base, Match, ScrapeJob, get_db
from backend.services.fifa_ranking_service import scrape_fifa_ranking_men
from backend.services.scrape_executor_service import execute_scrape_job
from backend.services.scrape_job_service import ScrapeJobService
from backend.services.team_identity_service import TeamIdentityService


@pytest.fixture
def client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    def override_db():
        try:
            yield db
        finally:
            pass

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    try:
        yield TestClient(app), db
    finally:
        db.close()


def _raw():
    return {
        "period": {"periodId": "20260611", "periodName": "11.06.2026"},
        "rankings": [
            {"name": "Argentina", "id": 6706, "rank": 1, "totalPoints": 1877},
            {"name": "Brazil", "id": 8256, "rank": 5, "totalPoints": 1776},
        ],
    }


def _seed_rankings(db):
    svc = TeamIdentityService(db)
    argentina = svc.upsert_canonical_team("Argentina", is_national_team=True)
    brazil = svc.upsert_canonical_team("Brazil", is_national_team=True)
    svc.upsert_provider_mapping(argentina.id, "fotmob", "6706", "Argentina", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(brazil.id, "fotmob", "8256", "Brazil", status="MANUAL_APPROVED")
    db.commit()
    scrape_fifa_ranking_men(db, raw=_raw())
    return argentina, brazil


def test_post_fifa_rankings_dry_run_does_not_create_job(monkeypatch, client):
    api, db = client
    monkeypatch.setattr(
        "backend.api.routes.scrape_fifa_ranking_men",
        lambda db, mode="missing_only", dry_run=False: {
            "status": "DRY_RUN",
            "total_rows": 211,
            "mapped_count": 180,
            "unmapped_count": 31,
            "candidate_count": 0,
            "ambiguous_count": 0,
        },
    )

    response = api.post("/api/scrape/fifa-rankings", json={"dry_run": True})

    assert response.status_code == 200
    assert response.json()["status"] == "DRY_RUN"
    assert response.json()["estimated_rows"] == 211
    assert db.query(ScrapeJob).count() == 0


def test_real_post_creates_fifa_ranking_job(client):
    api, db = client

    response = api.post("/api/scrape/fifa-rankings", json={
        "ranking_type": "men",
        "source": "fotmob",
        "mode": "missing_only",
        "dry_run": False,
    })

    payload = response.json()
    assert payload["status"] == "QUEUED"
    assert payload["job_type"] == "FIFA_RANKING"
    assert db.query(ScrapeJob).filter_by(job_type="FIFA_RANKING").count() == 1


def test_worker_executes_fifa_ranking_job(monkeypatch, client):
    _, db = client

    class NonClosingSession:
        def __getattr__(self, name):
            return getattr(db, name)

        def close(self):
            pass

    monkeypatch.setattr("backend.services.scrape_executor_service.SessionLocal", lambda: NonClosingSession())
    monkeypatch.setattr(
        "backend.services.scrape_executor_service.scrape_fifa_ranking_men",
        lambda db, mode="missing_only": {
            "status": "SUCCESS",
            "source": "fotmob",
            "ranking_type": "men",
            "provider_fetch_attempted": True,
            "provider_fetch_success": True,
            "used_cache": False,
            "snapshot_id": 1,
            "ranking_date": "2026-06-11",
            "rows_inserted": 2,
            "rows_updated": 0,
            "total_rows": 2,
            "mapped_count": 2,
            "unmapped_count": 0,
            "candidate_count": 0,
            "ambiguous_count": 0,
        },
    )
    job = ScrapeJobService(db).create_scrape_job("FIFA_RANKING", "all", "men", "force_refresh", {}, total_items=1)

    execute_scrape_job(job.id)
    db.refresh(job)

    assert job.status == "SUCCESS"
    assert job.result_json["mapped_count"] == 2


def test_latest_team_and_audit_endpoints_return_rankings(client):
    api, db = client
    argentina, _ = _seed_rankings(db)

    latest = api.get("/api/fifa-rankings/men/latest").json()
    team = api.get(f"/api/fifa-rankings/men/team/{argentina.id}").json()
    audit = api.get("/api/fifa-rankings/men/audit").json()

    assert latest["status"] == "AVAILABLE"
    assert latest["total_rows"] == 2
    assert latest["items"][0]["team_name"] == "Argentina"
    assert team["status"] == "AVAILABLE"
    assert team["ranking"]["rank"] == 1
    assert audit["mapped_count"] == 2


def test_match_data_summary_includes_fifa_ranking(client):
    api, db = client
    argentina, brazil = _seed_rankings(db)
    match = Match(
        home_team="Argentina",
        away_team="Brazil",
        league="FIFA Friendlies",
        home_canonical_team_id=argentina.id,
        away_canonical_team_id=brazil.id,
    )
    db.add(match)
    db.commit()

    payload = api.get(f"/api/matches/{match.id}/data-summary").json()

    assert payload["fifa_ranking"]["home"]["rank"] == 1
    assert payload["fifa_ranking"]["away"]["rank"] == 5
    assert payload["fifa_ranking"]["ranking_gap"] == -4


def test_prediction_production_flag_remains_disabled():
    assert config.FIFA_RANKING_PRIOR_ENABLED is False
