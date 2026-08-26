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
from backend.core.prediction.domestic_cup_policy import (
    DOMESTIC_CUP_POLICY_CHECKSUM,
    DOMESTIC_CUP_POLICY_VERSION,
    evaluate_domestic_cup_policy,
)
from backend.models.database import Base, Match, TeamCanonical, TeamStats, get_db
from backend.services.domestic_cup_policy_service import persist_policy_decision


NOW = datetime(2026, 8, 26, 12, 0)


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


def _seed_cross_division_match(db):
    match = Match(
        id=49185,
        home_team="Blackpool",
        away_team="Lincoln City",
        home_canonical_team_id=444,
        away_canonical_team_id=917,
        league="Carabao Cup",
        season="2026-2027",
        match_date=NOW + timedelta(days=1),
        status="scheduled",
    )
    db.add_all([
        TeamCanonical(id=444, canonical_name="Blackpool", country="England"),
        TeamCanonical(id=917, canonical_name="Lincoln City", country="England"),
        match,
        TeamStats(
            id=1,
            team_name="Blackpool",
            canonical_team_id=444,
            league="League One",
            season="2026-2027",
            matches_played=4,
        ),
        TeamStats(
            id=2,
            team_name="Lincoln City",
            canonical_team_id=917,
            league="Championship",
            season="2026-2027",
            matches_played=4,
        ),
    ])
    db.commit()
    return match


def test_match_policy_endpoint_fails_closed_without_forward_evidence():
    api, db = _client()
    try:
        _seed_cross_division_match(db)

        response = api.get("/api/matches/49185/domestic-cup-policy")

        assert response.status_code == 200
        payload = response.json()
        assert payload["applicable"] is True
        assert payload["status"] == "SHADOW_BLOCKED"
        assert payload["effective_arm"] == "CONTROL"
        assert payload["production_effect"] == "NONE"
        assert payload["policy_version"] == DOMESTIC_CUP_POLICY_VERSION
        assert payload["policy_checksum"] == DOMESTIC_CUP_POLICY_CHECKSUM
        assert payload["input_scope"]["home"]["competition_key"] == "League One"
        assert set(payload["components"]) == {"strength", "match_state", "joint"}
        assert "NO_POLICY_DECISION_CAPTURED" in payload["reason_codes"]
    finally:
        db.close()


def test_match_detail_and_readiness_expose_same_policy_status():
    api, db = _client()
    try:
        _seed_cross_division_match(db)

        detail = api.get("/api/matches/49185").json()
        readiness = api.get("/api/matches/49185/prediction-readiness").json()

        assert detail["domestic_cup_policy"]["applicable"] is True
        assert readiness["domestic_cup_policy"]["policy_checksum"] == (
            detail["domestic_cup_policy"]["policy_checksum"]
        )
    finally:
        db.close()


def test_persisted_policy_decision_is_the_match_authority_view():
    api, db = _client()
    try:
        match = _seed_cross_division_match(db)
        decision = evaluate_domestic_cup_policy(
            match_id=match.id,
            kickoff_at=match.match_date,
            captured_at=NOW,
            input_scope={
                "domestic_cup": True,
                "mode": "active",
                "match_competition": match.league,
                "season_key": match.season,
                "evidence_mode": "FORWARD_PIT",
                "home": {"scope_source": "PARENT_LEAGUE", "pyramid_level": 3},
                "away": {"scope_source": "PARENT_LEAGUE", "pyramid_level": 2},
            },
            match_state={},
            pre_match_state_lambda={"home": 1.1, "away": 1.0},
            legacy_published_lambda={"home": 1.1, "away": 1.0},
            strength_artifact={
                "status": "RESEARCH_ONLY",
                "coefficient_version": "strength-test-v1",
                "beta_per_level": 0.2,
            },
            match_state_artifact={},
            rollout_authority={},
        )
        persist_policy_decision(
            db,
            prediction_id="phase4-api-test",
            match=match,
            decision=decision,
        )

        payload = api.get("/api/matches/49185/domestic-cup-policy").json()

        assert payload["decision_id"]
        assert payload["status"] == "SHADOW_CAPTURED"
        assert payload["effective_arm"] == "CONTROL"
        assert payload["candidate_lambdas"]["strength"] is not None
        assert payload["used_for_final_prediction"] is False
    finally:
        db.close()


def test_domestic_cup_health_is_read_only_and_reports_ledger_counts():
    api, db = _client()
    try:
        _seed_cross_division_match(db)

        response = api.get("/api/domestic-cup/health")

        assert response.status_code == 200
        payload = response.json()
        assert payload["policy_version"] == DOMESTIC_CUP_POLICY_VERSION
        assert payload["status"] == "SHADOW_BLOCKED"
        assert payload["ledger"]["decisions"] == 0
        assert payload["ledger"]["settled_results"] == 0
        assert set(payload["rollout_authority"]) == {
            "strength", "match_state", "joint",
        }
    finally:
        db.close()
