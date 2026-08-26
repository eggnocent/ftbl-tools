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
from backend.models.database import Base, Match, get_db
from backend.services.competition_state import capture_competition_observation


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
    return TestClient(app), db, engine


def test_match_detail_exposes_additive_uefa_state_only():
    api, db, engine = _client()
    try:
        now = datetime.utcnow()
        match = Match(
            id=70001,
            home_team="Alpha",
            away_team="Beta",
            league="Europa League",
            season="2026-2027",
            match_date=now + timedelta(days=1),
            status="scheduled",
        )
        db.add(match)
        db.commit()
        capture_competition_observation(db, match, {
            "provider": "espn",
            "provider_match_id": "70001",
            "competition_code": "UEL",
            "season_key": "2026-2027",
            "stage_code": "LEAGUE_PHASE",
            "round_code": "LEAGUE_PHASE",
            "matchday_number": 2,
            "observed_at": now - timedelta(minutes=1),
            "evidence_mode": "FORWARD_PIT",
        })
        db.commit()

        response = api.get("/api/matches/70001")

        assert response.status_code == 200
        state = response.json()["competition_match_state"]
        assert state["competition_code"] == "UEL"
        assert state["stage_code"] == "LEAGUE_PHASE"
        assert state["match_format"] == "LEAGUE_SINGLE_MATCH"
        assert state["tie_id"] is None
        assert state["production_effect"] == "NONE"
        assert state["used_for_final_prediction"] is False
        assert response.json()["competition_context"] is None
        assert response.json()["domestic_cup_match_state"] is None
    finally:
        db.close()
        engine.dispose()


def test_non_uefa_match_keeps_competition_state_null():
    api, db, engine = _client()
    try:
        db.add(Match(
            id=70002,
            home_team="Alpha",
            away_team="Beta",
            league="Premier League",
            status="scheduled",
        ))
        db.commit()

        response = api.get("/api/matches/70002")

        assert response.status_code == 200
        assert response.json()["competition_match_state"] is None
    finally:
        db.close()
        engine.dispose()
