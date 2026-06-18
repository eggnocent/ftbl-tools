from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.routes import router
from backend.models.database import Base, Match, MatchOdds, ScrapeJob, get_db
from backend.services.team_identity_service import TeamIdentityService
from backend.services.whoscored_match_context_service import (
    upsert_match_previous_meetings,
    upsert_match_recent_form,
    upsert_match_venue_context,
)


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
    home = svc.upsert_canonical_team("England", country="England", is_national_team=True)
    away = svc.upsert_canonical_team("Croatia", country="Croatia", is_national_team=True)
    match = Match(id=10, home_team="England", away_team="Croatia", league="FIFA World Cup", home_canonical_team_id=home.id, away_canonical_team_id=away.id)
    db.add(match)
    db.commit()
    return match, home, away


def test_history_context_api_returns_not_scraped(client):
    api, db = client
    match, _, _ = _match(db)

    payload = api.get(f"/api/matches/{match.id}/history-context").json()

    assert payload["status"] == "NOT_SCRAPED"


def test_history_context_api_returns_available_and_summary(client):
    api, db = client
    match, home, _ = _match(db)
    upsert_match_recent_form(db, [{
        "match_id": str(match.id), "canonical_team_id": home.id, "context_side": "home",
        "form_order": 1, "opponent_name": "Serbia", "result": "W",
    }])
    upsert_match_previous_meetings(db, [{
        "match_id": str(match.id), "meeting_order": 1, "home_team_name": "England", "away_team_name": "Croatia",
    }])
    upsert_match_venue_context(db, {"match_id": str(match.id), "venue_name": "Wembley Stadium", "country": "England"})
    db.commit()

    payload = api.get(f"/api/matches/{match.id}/history-context").json()
    summary = api.get(f"/api/matches/{match.id}/data-summary").json()

    assert payload["status"] == "AVAILABLE"
    assert payload["recent_form"]["home"][0]["result"] == "W"
    assert summary["history_context"]["home_last5_count"] == 1
    assert summary["odds"]["status"] == "NOT_AVAILABLE"


def test_data_summary_includes_1xbet_odds(client):
    api, db = client
    match, _, _ = _match(db)
    db.add(MatchOdds(
        match_id=match.id,
        source="1xbet",
        bookmaker="1xBet",
        market="h2h",
        home_odds=2.10,
        draw_odds=3.40,
        away_odds=3.20,
    ))
    db.commit()

    summary = api.get(f"/api/matches/{match.id}/data-summary").json()

    assert summary["odds"]["status"] == "AVAILABLE"
    assert summary["odds"]["bookmaker"] == "1xBet"
    assert summary["odds"]["markets"]["1x2"]["home"] == 2.10


def test_history_context_dry_run_does_not_create_job(client):
    api, db = client
    match, _, _ = _match(db)

    payload = api.post(f"/api/scrape/match/{match.id}/history-context", json={"dry_run": True}).json()

    assert payload["status"] == "DRY_RUN"
    assert db.query(ScrapeJob).count() == 0
