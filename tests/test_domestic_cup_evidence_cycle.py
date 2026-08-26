from datetime import datetime, timedelta
import json
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.prediction.domestic_cup_policy import (
    DOMESTIC_CUP_POLICY_CHECKSUM,
    DOMESTIC_CUP_POLICY_VERSION,
    evaluate_domestic_cup_policy,
)
from backend.models.database import Base, DomesticCupEvidenceRun, Match
from backend.services.domestic_cup_evidence_service import run_evidence_cycle
from backend.services.domestic_cup_policy_service import persist_policy_decision
from backend.tools.run_domestic_cup_evidence_cycle import (
    EvidenceCycleLocked,
    evidence_cycle_lock,
)
import pytest


NOW = datetime(2026, 8, 26, 12, 0)


def _format_ready_state():
    return {
        "format_resolution_status": "READY",
        "parent_resolution_status": "READY",
        "format_evidence_mode": "FORWARD_PIT",
    }


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)()


def test_evidence_cycle_dry_run_is_read_only_and_apply_is_idempotent():
    db = _db()

    dry_run = run_evidence_cycle(db, apply=False, now=NOW, bootstrap_samples=100)
    assert dry_run["status"] == "SHADOW_BLOCKED"
    assert dry_run["reason_codes"] == ["INSUFFICIENT_FORWARD_EVIDENCE"]
    assert dry_run["persisted"] is False
    json.dumps(dry_run, allow_nan=False)
    assert db.query(DomesticCupEvidenceRun).count() == 0

    first = run_evidence_cycle(db, apply=True, now=NOW, bootstrap_samples=100)
    second = run_evidence_cycle(db, apply=True, now=NOW, bootstrap_samples=100)

    assert first["run_id"] == second["run_id"]
    assert first["persisted"] is True
    assert second["already_current"] is True
    assert db.query(DomesticCupEvidenceRun).count() == 1


def test_evidence_cycle_lock_rejects_concurrent_runner(tmp_path):
    lock_file = tmp_path / "domestic-cup.lock"

    with evidence_cycle_lock(lock_file):
        with pytest.raises(EvidenceCycleLocked, match="already running"):
            with evidence_cycle_lock(lock_file):
                pass


def test_unsettled_publication_violation_invalidates_the_current_cycle():
    db = _db()
    first = run_evidence_cycle(db, apply=True, now=NOW, bootstrap_samples=100)
    match = Match(
        id=49185,
        home_team="Blackpool",
        away_team="Lincoln City",
        league="Carabao Cup",
        season="2026-2027",
        match_date=NOW + timedelta(days=1),
        status="scheduled",
    )
    db.add(match)
    db.commit()
    decision = evaluate_domestic_cup_policy(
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
        match_state=_format_ready_state(),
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
    decision["published_lambda"] = {"home": 4.0, "away": 4.0}
    persist_policy_decision(
        db,
        prediction_id="publication-violation",
        match=match,
        decision=decision,
    )

    second = run_evidence_cycle(db, apply=True, now=NOW, bootstrap_samples=100)

    assert second["run_id"] != first["run_id"]
    assert second["already_current"] is False
    assert second["production_boundary_violations"][0]["match_id"] == match.id
    assert "PUBLISHED_ARM_MISMATCH" in (
        second["production_boundary_violations"][0]["reason_codes"]
    )
    assert db.query(DomesticCupEvidenceRun).count() == 2


def test_unsettled_probability_mismatch_invalidates_the_current_cycle():
    db = _db()
    match = Match(
        id=49186,
        home_team="Wigan",
        away_team="Salford City",
        league="Carabao Cup",
        season="2026-2027",
        match_date=NOW + timedelta(days=1),
        status="scheduled",
    )
    db.add(match)
    db.commit()
    decision = evaluate_domestic_cup_policy(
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
            "away": {"scope_source": "PARENT_LEAGUE", "pyramid_level": 4},
        },
        match_state=_format_ready_state(),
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
        prediction_id="probability-publication-violation",
        match=match,
        decision=decision,
        published_probabilities={
            "p1x2": {"home": 99.0, "draw": 0.5, "away": 0.5},
            "btts": {"yes": 99.0, "no": 1.0},
            "over_2_5": 99.0,
        },
    )

    report = run_evidence_cycle(db, apply=False, now=NOW, bootstrap_samples=100)

    violation = report["production_boundary_violations"][0]
    assert violation["match_id"] == match.id
    assert "PUBLISHED_PROBABILITY_MISMATCH" in violation["reason_codes"]
    assert report["eligible_components"] == []


def test_evidence_cycle_quarantines_legacy_policy_rows_from_current_gates():
    db = _db()
    matches = [
        Match(
            id=49187 + index,
            home_team=f"Home {index}",
            away_team=f"Away {index}",
            league="Carabao Cup",
            season="2026-2027",
            match_date=NOW + timedelta(days=1),
            status="scheduled",
        )
        for index in range(2)
    ]
    db.add_all(matches)
    db.commit()

    def decision_for(match):
        return evaluate_domestic_cup_policy(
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
                "away": {"scope_source": "PARENT_LEAGUE", "pyramid_level": 4},
            },
            match_state=_format_ready_state(),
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

    legacy = decision_for(matches[0])
    legacy["policy_version"] = "domestic_cup_policy_legacy"
    legacy["policy_checksum"] = "0" * 64
    legacy["published_lambda"] = {"home": 4.0, "away": 4.0}
    persist_policy_decision(
        db,
        prediction_id="legacy-policy-row",
        match=matches[0],
        decision=legacy,
    )
    current = decision_for(matches[1])
    persist_policy_decision(
        db,
        prediction_id="current-policy-row",
        match=matches[1],
        decision=current,
    )

    report = run_evidence_cycle(db, apply=False, now=NOW, bootstrap_samples=100)

    assert report["policy_version"] == DOMESTIC_CUP_POLICY_VERSION
    assert report["policy_checksum"] == DOMESTIC_CUP_POLICY_CHECKSUM
    assert report["policy_decisions"] == 1
    assert report["excluded_legacy_evidence"] == {
        "decisions": 1,
        "settled_results": 0,
        "policy_versions": ["domestic_cup_policy_legacy"],
    }
    assert report["version_gate"]["policy_versions"] == [
        DOMESTIC_CUP_POLICY_VERSION
    ]
    assert report["production_boundary_violations"] == []
