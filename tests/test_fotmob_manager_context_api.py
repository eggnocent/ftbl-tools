from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.routes import router
from backend.models.database import Base, Match, ScrapeJob, get_db
from backend.services.fotmob_manager_profile_service import (
    parse_fotmob_manager_profile,
    upsert_fotmob_manager_profile,
    upsert_match_manager_assignment,
)
from backend.services.team_identity_service import TeamIdentityService


@pytest.fixture
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    def override_db():
        yield db

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    try:
        yield TestClient(app), db
    finally:
        db.close()


def _match(db):
    svc = TeamIdentityService(db)
    home = svc.upsert_canonical_team("England", is_national_team=True)
    away = svc.upsert_canonical_team("Croatia", is_national_team=True)
    match = Match(id=10, home_team="England", away_team="Croatia", league="FIFA World Cup", home_canonical_team_id=home.id, away_canonical_team_id=away.id)
    db.add(match)
    db.commit()
    return match, home, away


def test_manager_context_api_partial_when_profile_missing(client):
    api, db = client
    match, home, _ = _match(db)
    upsert_match_manager_assignment(db, [{
        "match_id": str(match.id), "canonical_team_id": home.id, "side": "home",
        "manager_name": "Thomas Tuchel", "fotmob_manager_id": "179347",
    }])
    db.commit()

    payload = api.get(f"/api/matches/{match.id}/manager-context").json()

    assert payload["status"] == "PARTIAL"
    assert payload["home"]["profile"] == {}


def test_manager_context_api_available_and_summary(client):
    api, db = client
    match, home, _ = _match(db)
    upsert_match_manager_assignment(db, [{
        "match_id": str(match.id), "canonical_team_id": home.id, "side": "home",
        "manager_name": "Thomas Tuchel", "fotmob_manager_id": "179347",
    }])
    upsert_fotmob_manager_profile(db, parse_fotmob_manager_profile({
        "id": "179347", "name": "Thomas Tuchel", "stats": {"wins": 12, "draws": 4, "losses": 4}
    }))
    db.commit()

    payload = api.get(f"/api/matches/{match.id}/manager-context").json()
    summary = api.get(f"/api/matches/{match.id}/data-summary").json()

    assert payload["status"] == "AVAILABLE"
    assert payload["home"]["profile"]["wins"] == 12
    assert summary["manager_context"]["home"]["profile_available"] is True


def test_manager_context_dry_run_does_not_create_job(client):
    api, db = client
    match, _, _ = _match(db)

    payload = api.post(f"/api/scrape/match/{match.id}/manager-context", json={"dry_run": True}).json()

    assert payload["status"] == "DRY_RUN"
    assert db.query(ScrapeJob).count() == 0
