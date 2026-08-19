from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.routes import router
from backend.models.database import Base, Standing, get_db


def _client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    db = session()
    app = FastAPI()
    app.include_router(router, prefix="/api")

    def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    return TestClient(app), db


def test_standings_returns_only_current_canonical_season():
    client, db = _client()
    db.add_all([
        Standing(
            league="Premier League", season="2025-2026", team_name="Old Team",
            group_name="2025-26 English Premier League", position=1, points=99,
        ),
        Standing(
            league="Premier League", season="2026-2027", team_name="New Team",
            group_name="2026-27 English Premier League", position=1, points=3,
        ),
    ])
    db.commit()

    response = client.get("/api/standings", params={"league": "Premier League"})

    assert response.status_code == 200
    assert response.json() == [{
        "league": "Premier League",
        "season": "2026-2027",
        "group_name": "2026-27 English Premier League",
        "position": 1,
        "team_name": "New Team",
        "matches_played": 0,
        "wins": 0,
        "draws": 0,
        "losses": 0,
        "goals_for": 0,
        "goals_against": 0,
        "goal_difference": 0,
        "points": 3,
    }]


def test_standings_falls_back_to_newest_available_season():
    client, db = _client()
    db.add(Standing(
        league="Premier League", season="2025-2026", team_name="Historical",
        position=1, points=90,
    ))
    db.commit()

    response = client.get("/api/standings", params={"league": "Premier League"})

    assert response.status_code == 200
    assert response.json()[0]["season"] == "2025-2026"
