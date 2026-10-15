from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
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
from backend.models.database import (
    Base,
    DomesticCupEvidenceRun,
    Match,
    TeamCanonical,
    TeamStats,
    get_db,
)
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
        # `input_scope` melaporkan scope yang BENAR-BENAR dipakai. Parent league hanya
        # ter-resolve bila ada bukti pyramid/TeamCompetitionContext; fixture ini hanya
        # menyemai TeamStats → resolusi parent gagal dan scope fail-closed ke kompetisi
        # cup, dengan reason code yang menjelaskan sebabnya (bukan diam-diam mengklaim
        # "League One" dari league TeamStats yang tak pernah dipakai sebagai parent).
        assert payload["input_scope"]["home"]["competition_key"] == "Carabao Cup"
        assert payload["input_scope"]["home"]["scope_source"] == "CUP_FALLBACK"
        assert payload["input_scope"]["home"]["parent_eligible"] is False
        assert (
            "CUP_HOME_INPUT_SCOPE_PARENT_UNRESOLVED"
            in payload["input_scope"]["home"]["reason_codes"]
        )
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


def test_finished_match_without_frozen_decision_is_reconstructed_not_forward():
    api, db = _client()
    try:
        match = _seed_cross_division_match(db)
        match.status = "finished"
        match.match_date = NOW - timedelta(days=1)
        db.commit()

        payload = api.get("/api/matches/49185/domestic-cup-policy").json()

        assert payload["status"] == "SHADOW_BLOCKED"
        assert payload["input_scope"]["evidence_mode"] == "RECONSTRUCTED"
        assert payload["match_state"]["evidence_mode"] == "RECONSTRUCTED"
        assert "DOMESTIC_CUP_POLICY_RECONSTRUCTED_DIAGNOSTIC" in payload["reason_codes"]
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
            match_state={
                "format_resolution_status": "READY",
                "parent_resolution_status": "READY",
                "format_evidence_mode": "FORWARD_PIT",
            },
            pre_match_state_lambda={"home": 1.1, "away": 1.0},
            legacy_published_lambda={"home": 1.1, "away": 1.0},
            strength_artifact={
                "status": "RESEARCH_ONLY",
                "coefficient_version": "strength-test-v1",
                "beta_per_level": 0.2,
            },
            match_state_artifact={},
            rollout_authority={},
            market_model_context={
                "var_home": None,
                "var_away": None,
                "n_matches": 2,
                "is_cup": True,
                "is_nt": False,
                "match_league": match.league,
            },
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
        assert payload["format_registry"]["active_local_data_count"] == 15
        assert payload["format_registry"]["no_local_data_count"] == 26
        assert payload["model_profiles"]["production_allowed"] is False
        assert payload["model_profiles"]["fallback_order"] == [
            "COMPETITION", "FORMAT_FAMILY", "GLOBAL", "CONTROL",
        ]
    finally:
        db.close()


def test_domestic_cup_health_ignores_newer_legacy_evidence_run():
    api, db = _client()
    try:
        match = _seed_cross_division_match(db)
        legacy_decision = evaluate_domestic_cup_policy(
            match_id=match.id,
            kickoff_at=match.match_date,
            captured_at=NOW,
            input_scope={
                "domestic_cup": True,
                "mode": "active",
                "evidence_mode": "FORWARD_PIT",
                "match_competition": match.league,
                "season_key": match.season,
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
            market_model_context={
                "var_home": None,
                "var_away": None,
                "n_matches": 2,
                "is_cup": True,
                "is_nt": False,
                "match_league": match.league,
            },
        ).to_dict()
        legacy_decision["policy_version"] = "domestic_cup_policy_v1"
        legacy_decision["policy_checksum"] = "0" * 64
        persist_policy_decision(
            db,
            prediction_id="legacy-health-decision",
            match=match,
            decision=legacy_decision,
        )
        current_report = {"components": {}, "source": "current-v2"}
        legacy_report = {"components": {}, "source": "legacy-v1"}
        db.add_all([
            DomesticCupEvidenceRun(
                run_id="current-v2-run",
                cycle_key="current-v2-cycle",
                policy_version=DOMESTIC_CUP_POLICY_VERSION,
                policy_checksum=DOMESTIC_CUP_POLICY_CHECKSUM,
                status="CANARY_READY",
                report_json=current_report,
                report_checksum=hashlib.sha256(json.dumps(
                    current_report, sort_keys=True, separators=(",", ":"),
                ).encode()).hexdigest(),
                gate_json={},
                reason_codes_json=[],
                started_at=NOW,
                finished_at=NOW,
            ),
            DomesticCupEvidenceRun(
                run_id="newer-legacy-v1-run",
                cycle_key="newer-legacy-v1-cycle",
                policy_version="domestic_cup_policy_v1",
                policy_checksum="0" * 64,
                status="SHADOW_BLOCKED",
                report_json=legacy_report,
                report_checksum=hashlib.sha256(json.dumps(
                    legacy_report, sort_keys=True, separators=(",", ":"),
                ).encode()).hexdigest(),
                gate_json={},
                reason_codes_json=["LEGACY_ONLY"],
                started_at=NOW + timedelta(minutes=1),
                finished_at=NOW + timedelta(minutes=1),
            ),
        ])
        db.commit()

        payload = api.get("/api/domestic-cup/health").json()

        assert payload["status"] == "SHADOW_READY"
        assert payload["latest_evidence"]["run_id"] == "current-v2-run"
        assert payload["latest_evidence"]["policy_version"] == (
            DOMESTIC_CUP_POLICY_VERSION
        )
        assert payload["ledger"]["decisions"] == 0
        assert payload["excluded_legacy_evidence"]["decisions"] == 1
        assert payload["excluded_legacy_evidence"]["evidence_runs"] == 1

        match_payload = api.get(
            "/api/matches/49185/domestic-cup-policy"
        ).json()
        assert match_payload["decision_id"] is None
        assert match_payload["policy_version"] == DOMESTIC_CUP_POLICY_VERSION
    finally:
        db.close()
