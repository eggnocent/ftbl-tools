from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.routes import router
from backend.models.database import Base, Match, get_db


def client_and_db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app), db


def add_match(db, match_id: int, *, season: str, when: datetime, status: str = "finished", league_id: str | None = "eng.1"):
    db.add(Match(
        id=match_id, sofascore_id=f"espn-{match_id}", home_team=f"Home {match_id}",
        away_team=f"Away {match_id}", league="Premier League", league_id=league_id,
        season=season, status=status, match_date=when,
        home_score=2 if status == "finished" else None,
        away_score=1 if status == "finished" else None,
    ))


def test_league_matches_defaults_to_current_season_and_includes_legacy_rows():
    api, db = client_and_db()
    now = datetime(2026, 9, 1)
    add_match(db, 1, season="2025-2026", when=now - timedelta(days=365))
    add_match(db, 2, season="2026-2027", when=now - timedelta(days=1), league_id=None)
    add_match(db, 3, season="2026-2027", when=now)
    db.commit()

    response = api.get("/api/leagues/eng.1/matches")

    assert response.status_code == 200
    payload = response.json()
    assert payload["league"] == {"id": "eng.1", "name": "Premier League"}
    assert payload["season"] == "2026-2027"
    assert payload["available_seasons"] == ["2026-2027", "2025-2026"]
    assert [match["id"] for match in payload["matches"]] == [3, 2]


def test_league_matches_supports_history_filter_and_pagination():
    api, db = client_and_db()
    now = datetime(2025, 6, 1)
    for match_id in range(1, 4):
        add_match(db, match_id, season="2025-2026", when=now + timedelta(days=match_id))
    add_match(db, 4, season="2025-2026", when=now + timedelta(days=4), status="scheduled")
    db.commit()

    response = api.get("/api/leagues/eng.1/matches", params={
        "season": "2025-2026", "status": "finished", "page": 2, "page_size": 2,
    })

    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 3
    assert [match["id"] for match in payload["matches"]] == [1]


def test_league_matches_rejects_unknown_league_and_unknown_season():
    api, db = client_and_db()
    add_match(db, 1, season="2026-2027", when=datetime(2026, 9, 1))
    db.commit()

    assert api.get("/api/leagues/not-a-league/matches").status_code == 404
    assert api.get("/api/leagues/eng.1/matches", params={"season": "1999-2000"}).status_code == 404
