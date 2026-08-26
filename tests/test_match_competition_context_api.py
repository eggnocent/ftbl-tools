from __future__ import annotations

from datetime import datetime, timedelta
import os
import sys

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.api.routes import router
from backend.models.database import Base, Match, TeamCanonical, TeamStats, get_db


def _client():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()

    def override_db():
        yield db

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    return TestClient(app), db


def _seed(db):
    db.add_all([
        TeamCanonical(id=444, canonical_name="Blackpool", country="England"),
        TeamCanonical(id=917, canonical_name="Lincoln City", country="England"),
        Match(
            id=49185, home_team="Blackpool", away_team="Lincoln City",
            home_canonical_team_id=444, away_canonical_team_id=917,
            league="Carabao Cup", season="2026-2027",
            match_date=datetime.utcnow() + timedelta(days=1), status="scheduled",
        ),
        TeamStats(
            id=1, team_name="Blackpool", canonical_team_id=444,
            league="League One", season="2026-2027", matches_played=1,
        ),
        TeamStats(
            id=2, team_name="Lincoln City", canonical_team_id=917,
            league="Championship", season="2026-2027", matches_played=1,
        ),
    ])
    db.commit()


def test_match_detail_exposes_additive_competition_context():
    api, db = _client()
    try:
        _seed(db)

        response = api.get("/api/matches/49185")

        assert response.status_code == 200
        context = response.json()["competition_context"]
        assert context["home_parent_competition_key"] == "League One"
        assert context["away_parent_competition_key"] == "Championship"
        assert context["division_gap"] == 1
        assert response.json()["domestic_cup_match_state"]["tie_state"] == "UNKNOWN"
        deep_state = response.json()["domestic_cup_state"]
        assert deep_state["applicable"] is True
        assert deep_state["competition_context"]["format_rule_version"] == (
            "domestic_cup_formats_v1"
        )
        assert deep_state["format_resolution_status"] == "UNRESOLVED"
        assert response.json()["domestic_cup_match_state_shadow"] is None
    finally:
        db.close()


def test_readiness_endpoint_exposes_context_without_blocking_on_warnings():
    api, db = _client()
    try:
        _seed(db)

        response = api.get("/api/matches/49185/prediction-readiness")

        assert response.status_code == 200
        payload = response.json()
        assert payload["competition_context"]["higher_division_side"] == "AWAY"
        readiness = payload["prediction_readiness"]
        assert "CUP_TIE_FORMAT_UNKNOWN" in readiness["advisory_reason_codes"]
        assert "CUP_TIE_FORMAT_UNKNOWN" not in readiness["blocking_reason_codes"]
    finally:
        db.close()


def test_regular_league_detail_keeps_context_null():
    api, db = _client()
    try:
        db.add(Match(
            id=60000, home_team="Arsenal", away_team="Chelsea",
            league="Premier League", status="scheduled",
        ))
        db.commit()

        response = api.get("/api/matches/60000")

        assert response.status_code == 200
        assert response.json()["competition_context"] is None
        assert response.json()["domestic_cup_match_state"] is None
        assert response.json()["domestic_cup_state"] is None
    finally:
        db.close()


def test_dedicated_match_state_endpoint_is_additive_and_advisory():
    api, db = _client()
    try:
        _seed(db)

        response = api.get("/api/matches/49185/domestic-cup-state")

        assert response.status_code == 200
        payload = response.json()
        assert payload["match_id"] == 49185
        assert payload["domestic_cup_state"]["applicable"] is True
        assert payload["domestic_cup_state"]["interface_version"] == (
            "domestic_cup_state_v1"
        )
        assert payload["domestic_cup_match_state"]["resolution_status"] in {
            "PARTIAL", "UNKNOWN",
        }
        assert payload["production_effect"] == "NONE"
    finally:
        db.close()
