from __future__ import annotations

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api import routes
from backend.main import app
from backend import main
from backend.models.database import Base, ScrapeJob, get_db


def _client(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    enqueued: list[int] = []

    def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(
        routes,
        "enqueue_tier_a_team_stats_job",
        lambda job_id: enqueued.append(job_id),
        raising=False,
    )
    return TestClient(app), db, engine, enqueued


def test_queue_all_tier_a_leagues_returns_persistent_job(monkeypatch) -> None:
    client, db, engine, enqueued = _client(monkeypatch)
    try:
        response = client.post("/api/scrape/whoscored/team-stats/jobs", json={})

        assert response.status_code == 202
        payload = response.json()
        assert payload["job_type"] == "TIER_A_TEAM_STATS"
        assert payload["scope_type"] == "all"
        assert payload["scope_key"] == "whoscored-tier-a"
        assert payload["status"] == "QUEUED"
        assert payload["total_items"] == 17
        assert payload["deduplicated"] is False
        assert enqueued == [payload["id"]]

        job = db.query(ScrapeJob).one()
        assert len(job.payload_json["league_keys"]) == 17
        assert job.payload_json["league_keys"][0] == "eng.1"
    finally:
        app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def test_queue_rejects_empty_and_unknown_league_selections(monkeypatch) -> None:
    client, db, engine, _ = _client(monkeypatch)
    try:
        empty = client.post(
            "/api/scrape/whoscored/team-stats/jobs",
            json={"league_keys": []},
        )
        unknown = client.post(
            "/api/scrape/whoscored/team-stats/jobs",
            json={"league_keys": ["eng.1", "not-a-league"]},
        )

        assert empty.status_code == 400
        assert empty.json()["detail"]["code"] == "EMPTY_TIER_A_LEAGUE_SELECTION"
        assert unknown.status_code == 400
        assert unknown.json()["detail"] == {
            "code": "UNKNOWN_TIER_A_LEAGUE",
            "message": "Ada league key yang tidak terdaftar di katalog Tier A",
            "league_keys": ["not-a-league"],
        }
        assert db.query(ScrapeJob).count() == 0
    finally:
        app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def test_queue_deduplicates_against_any_active_tier_a_job(monkeypatch) -> None:
    client, db, engine, enqueued = _client(monkeypatch)
    try:
        first = client.post(
            "/api/scrape/whoscored/team-stats/jobs",
            json={"league_keys": ["eng.1"]},
        )
        second = client.post(
            "/api/scrape/whoscored/team-stats/jobs",
            json={"league_keys": ["esp.1"]},
        )

        assert first.status_code == 202
        assert second.status_code == 202
        assert second.json()["id"] == first.json()["id"]
        assert second.json()["deduplicated"] is True
        assert db.query(ScrapeJob).count() == 1
        assert enqueued == [first.json()["id"]]
    finally:
        app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def test_database_allows_only_one_active_tier_a_job() -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        db.add(
            ScrapeJob(
                job_type="TIER_A_TEAM_STATS",
                scope_type="competition",
                scope_key="eng.1",
                mode="force_refresh",
                status="QUEUED",
            )
        )
        db.commit()
        db.add(
            ScrapeJob(
                job_type="TIER_A_TEAM_STATS",
                scope_type="competition",
                scope_key="esp.1",
                mode="force_refresh",
                status="RUNNING",
            )
        )

        with pytest.raises(IntegrityError):
            db.commit()
    finally:
        db.rollback()
        db.close()
        engine.dispose()


def test_startup_marks_queued_tier_a_job_failed_but_keeps_other_queued_jobs(
    monkeypatch,
) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    tier_a = ScrapeJob(
        job_type="TIER_A_TEAM_STATS",
        scope_type="competition",
        scope_key="eng.1",
        mode="force_refresh",
        status="QUEUED",
    )
    generic = ScrapeJob(
        job_type="MATCH_LINEUP",
        scope_type="match",
        scope_key="123",
        mode="missing_only",
        status="QUEUED",
    )
    db.add_all([tier_a, generic])
    db.commit()
    tier_a_id, generic_id = tier_a.id, generic.id
    db.close()
    monkeypatch.setattr(main, "SessionLocal", Session)
    try:
        main._cleanup_orphaned_jobs()
        check = Session()
        assert check.get(ScrapeJob, tier_a_id).status == "FAILED"
        assert "retry" in check.get(ScrapeJob, tier_a_id).error_summary.lower()
        assert check.get(ScrapeJob, generic_id).status == "QUEUED"
        check.close()
    finally:
        engine.dispose()
