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
from backend.core.prediction.uefa_phase_policy import load_uefa_phase_artifact
from backend.models.database import Base, Match, get_db
from backend.services.uefa_phase_policy_service import persist_uefa_phase_decision


NOW = datetime(2026, 8, 26, 12, 0)


def _client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()

    def override_db():
        yield db

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    return TestClient(app), db, engine


def _seed_decision(db):
    artifact = load_uefa_phase_artifact()
    match = Match(
        id=70001,
        home_team="Alpha",
        away_team="Beta",
        league="Champions League",
        season="2026-2027",
        match_date=NOW + timedelta(days=1),
        status="scheduled",
    )
    db.add(match)
    db.commit()
    state = {
        "competition_code": "UCL",
        "season_key": "2026-2027",
        "stage_code": "LEAGUE_PHASE",
        "round_code": "LEAGUE_PHASE",
        "match_format": "LEAGUE_SINGLE_MATCH",
        "resolution_status": "READY",
        "evidence_mode": "FORWARD_PIT",
        "prediction_eligible": True,
    }
    policy = {
        "policy_version": "uefa_phase_policy_v1",
        "policy_checksum": "a" * 64,
        "artifact_version": artifact["artifact_version"],
        "artifact_checksum": artifact["computed_checksum"],
        "status": "ACTIVE",
        "competition_code": "UCL",
        "season_key": "2026-2027",
        "phase_key": "LEAGUE_PHASE",
        "profile_key": "UCL:LEAGUE_PHASE",
        "evidence_mode": "FORWARD_PIT",
        "reason_codes": [],
        "production_effect": "PHASE_AND_MARKETS",
        "used_for_final_prediction": True,
        "pre_phase_lambda": {"home": 1.4, "away": 1.2},
    }
    poisson = {
        "lambda_home": 1.5,
        "lambda_away": 1.1,
        "p1x2": {"home": 48.0, "draw": 25.0, "away": 27.0},
        "p_btts_production": {"yes": 51.0, "no": 49.0},
        "ou_table": {"2.5": 52.0},
        "uefa_phase_market_effects": {"over_2_5_probability": 53.0},
    }
    return persist_uefa_phase_decision(
        db,
        prediction_id="prediction-api-1",
        match=match,
        match_state=state,
        policy=policy,
        poisson_data=poisson,
        captured_at=NOW,
    )


def test_match_endpoint_and_detail_expose_the_same_frozen_decision():
    api, db, engine = _client()
    try:
        decision = _seed_decision(db)

        policy_response = api.get("/api/matches/70001/uefa-phase-policy")
        detail_response = api.get("/api/matches/70001")

        assert policy_response.status_code == 200
        payload = policy_response.json()
        assert payload["decision_id"] == decision.decision_id
        assert payload["status"] == "ACTIVE"
        assert payload["phase_key"] == "LEAGUE_PHASE"
        assert payload["published_probabilities"]["over_2_5"] == 0.53
        assert detail_response.json()["uefa_phase_policy"] == payload
    finally:
        db.close()
        engine.dispose()


def test_health_reports_artifact_and_ledger_counts(ready_uefa_artifact, monkeypatch):
    monkeypatch.delenv("UEFA_PHASE_POLICY_KILL_SWITCH", raising=False)
    api, db, engine = _client()
    try:
        _seed_decision(db)

        response = api.get("/api/uefa/phase-policy/health")

        assert response.status_code == 200
        payload = response.json()
        assert payload["artifact"]["status"] == "READY"
        assert payload["artifact"]["production_allowed"] is True
        assert payload["decisions"] == 1
        assert payload["active_decisions"] == 1
        assert payload["generic_fallback_decisions"] == 0
        assert payload["settlement_backlog"] == 0
        assert payload["kill_switch_active"] is False
    finally:
        db.close()
        engine.dispose()
