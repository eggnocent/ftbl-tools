from __future__ import annotations

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.routes import router
from backend.models.database import (
    Base,
    Match,
    TeamStats,
    TeamProviderId,
    WhoScoredTeamStatsCanonical,
    get_db,
)
from backend.services.team_identity_service import TeamIdentityService


def _client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    def override_db():
        yield db

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    return TestClient(app), db


def _seed_match(db):
    identity = TeamIdentityService(db)
    home = identity.upsert_canonical_team("Uzbekistan", country="Uzbekistan", is_national_team=True)
    away = identity.upsert_canonical_team("Colombia", country="Colombia", is_national_team=True)
    db.add_all([
        TeamProviderId(
            canonical_team_id=home.id,
            provider="whoscored",
            provider_team_id="1563",
            provider_team_name="Uzbekistan",
            status="AUTO_VERIFIED",
            source="test",
        ),
        TeamProviderId(
            canonical_team_id=away.id,
            provider="whoscored",
            provider_team_id="408",
            provider_team_name="Colombia",
            status="AUTO_VERIFIED",
            source="test",
        ),
    ])
    match = Match(
        id=15789,
        home_team="Uzbekistan",
        away_team="Colombia",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    db.add(match)
    db.commit()
    return match


def _seed_stats(db):
    common = {
        "provider": "whoscored",
        "cache_key": "wc-2026-1-overall",
        "league_key_internal": "international.fifa_world_cup",
        "competition_key_internal": "fifa_world_cup",
        "competition_type": "international",
        "season_id": "2026",
        "stage_id": "195",
        "stage_name": "FIFA World Cup 2026",
        "scope": "overall",
        "field_completeness": 0.82,
    }
    db.add_all([
        WhoScoredTeamStatsCanonical(
            **common,
            team_id=1563,
            team_name="Uzbekistan",
            apps=5,
            xg_for_pm=1.4,
            xga_pm=0.6,
            goals_total=7,
            shots_for_pm=13.6,
            shots_on_target_for_pm=3.8,
            stats_json=json.dumps({"goals_against_pm": 0.8, "possession": 49.6, "pass_accuracy": 78.2}),
        ),
        WhoScoredTeamStatsCanonical(
            **common,
            team_id=408,
            team_name="Colombia",
            apps=5,
            xg_for_pm=1.8,
            xga_pm=0.9,
            goals_total=9,
            shots_for_pm=14.2,
            shots_on_target_for_pm=4.6,
            stats_json=json.dumps({"goals_against_pm": 1.0, "possession": 55.1, "pass_accuracy": 82.4}),
        ),
    ])
    db.commit()


def test_match_team_statistics_endpoint_available():
    api, db = _client()
    try:
        _seed_match(db)
        _seed_stats(db)

        payload = api.get("/api/matches/15789/team-statistics").json()

        assert payload["status"] == "AVAILABLE"
        assert payload["source"] == "whoscored_team_stats_canonical"
        assert payload["home"]["whoscored_team_id"] == "1563"
        assert payload["away"]["whoscored_team_id"] == "408"
        assert payload["home"]["stats"]["xg_for"] == 1.4
        assert payload["home"]["stats"]["goals_for"] == 1.4
        assert payload["home"]["stats"]["goals_against"] == 0.8
        assert payload["home"]["stats"]["possession"] == 49.6
        assert payload["metadata"]["stage_id"] == "195"
    finally:
        db.close()


def test_match_team_statistics_endpoint_not_available_for_stage():
    api, db = _client()
    try:
        _seed_match(db)

        payload = api.get("/api/matches/15789/team-statistics").json()

        assert payload["status"] == "NOT_AVAILABLE"
        assert payload["reason"] == "WHOSCORED_TEAM_STATISTICS_NOT_AVAILABLE_FOR_STAGE"
        assert payload["home"]["stats"] == {}
        assert payload["away"]["stats"] == {}
    finally:
        db.close()


def test_tier_b_team_statistics_exposes_sofascore_xg_fields():
    api, db = _client()
    try:
        db.add(
            Match(
                id=23005,
                home_team="RB Salzburg",
                away_team="TSV Hartberg",
                league="Austrian Bundesliga",
                season="2026-2027",
            )
        )
        db.add_all(
            [
                TeamStats(
                    team_name="RB Salzburg",
                    league="Austrian Bundesliga",
                    season="2026-2027",
                    matches_played=1,
                    sc_xg_per_match=4.23,
                    sc_xga_per_match=0.70,
                ),
                TeamStats(
                    team_name="TSV Hartberg",
                    league="Austrian Bundesliga",
                    season="2026-2027",
                    matches_played=1,
                    sc_xg_per_match=0.70,
                    sc_xga_per_match=4.23,
                ),
            ]
        )
        db.commit()

        payload = api.get("/api/matches/23005/team-statistics").json()

        assert payload["status"] == "AVAILABLE"
        assert payload["source"] == "sofascore_team_stats"
        assert payload["home"]["stats"]["xg_for"] == 4.23
        assert payload["home"]["stats"]["xg_against"] == 0.70
        assert payload["away"]["stats"]["xg_for"] == 0.70
        assert payload["away"]["stats"]["xg_against"] == 4.23
    finally:
        db.close()


def test_domestic_team_stats_fallback_for_cup_without_whoscored_stage():
    api, db = _client()
    try:
        db.add(
            Match(
                id=48740,
                home_team="Al-Faisaly",
                away_team="Neom SC",
                league="King's Cup",
                season="2026-2027",
                home_canonical_team_id=2523,
                away_canonical_team_id=1019,
            )
        )
        db.add_all([
            TeamStats(
                team_name="Al-Faisaly", canonical_team_id=2523,
                league="Saudi Pro League", season="2026-2027",
                matches_played=1, avg_goals_for=2.0,
            ),
            TeamStats(
                team_name="Neom SC", canonical_team_id=1019,
                league="Saudi Pro League", season="2025-2026",
                matches_played=34, sc_xg_per_match=1.35, sc_xga_per_match=1.27,
            ),
        ])
        db.commit()

        payload = api.get("/api/matches/48740/team-statistics").json()

        assert payload["status"] == "AVAILABLE"
        assert payload["source"] == "sofascore_team_stats"
        assert payload["home"]["stats"]["goals_for"] == 2.0
        assert payload["away"]["stats"]["xg_for"] == 1.35
    finally:
        db.close()
