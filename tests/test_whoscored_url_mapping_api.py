from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.routes import router
from backend.models.database import Base, Match, MatchProviderId, get_db
from backend.services.team_identity_service import TeamIdentityService
from tests.test_whoscored_match_context_persistence import raw_dom_result


URL = "https://www.whoscored.com/matches/1953900/show/international-fifa-world-cup-2026-england-croatia"


@pytest.fixture
def client(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    def override_db():
        yield db

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(
        "backend.services.whoscored_match_context_service.fetch_whoscored_match_context",
        lambda *a, **k: raw_dom_result(),
    )
    try:
        yield TestClient(app), db
    finally:
        db.close()


def create_match(db, *, home="England", away="Croatia"):
    svc = TeamIdentityService(db)
    home_team = svc.upsert_canonical_team(home, country=home, is_national_team=True)
    away_team = svc.upsert_canonical_team(away, country=away, is_national_team=True)
    match = Match(
        id=15787,
        home_team=home,
        away_team=away,
        match_date=datetime(2026, 6, 18, 3, 0, 0),
        league="FIFA World Cup",
        home_canonical_team_id=home_team.id,
        away_canonical_team_id=away_team.id,
    )
    db.add(match)
    db.commit()
    return match


def test_url_setter_validates_and_persists_provider_mapping(client):
    api, db = client
    match = create_match(db)

    payload = api.post(f"/api/scrape/whoscored/url/{match.id}", json={"url": URL, "validate": True}).json()
    db.refresh(match)
    mapping = db.query(MatchProviderId).filter_by(match_id=str(match.id), provider="whoscored").one()

    assert payload["status"] == "SAVED"
    assert payload["provider_match_id"] == "1953900"
    assert payload["validation"]["valid"] is True
    assert payload["validation"]["checks"]["kickoff_time"] == "MATCH_WITH_TIMEZONE_TOLERANCE"
    assert mapping.provider_match_id == "1953900"
    assert mapping.provider_match_url == URL
    assert mapping.status == "AUTO_VERIFIED"
    assert mapping.source == "validated_dom_scrape"
    assert match.whoscored_url == URL


def test_url_setter_rejects_mismatch_without_persisting(client):
    api, db = client
    match = create_match(db, home="France", away="Croatia")

    response = api.post(f"/api/scrape/whoscored/url/{match.id}", json={"url": URL, "validate": True})
    db.refresh(match)

    assert response.status_code == 400
    assert response.json()["detail"]["error_code"] == "MATCH_URL_MISMATCH"
    assert db.query(MatchProviderId).filter_by(match_id=str(match.id), provider="whoscored").count() == 0
    assert match.whoscored_url is None


def test_match_context_endpoint_missing_url_returns_mapping_required(client):
    api, db = client
    match = create_match(db)

    payload = api.post(f"/api/scrape/whoscored/match-context/{match.id}", json={"mode": "missing_only"}).json()

    assert payload["status"] == "MATCH_PROVIDER_MAPPING_REQUIRED"
    assert "whoscored_url" in payload["missing"]
