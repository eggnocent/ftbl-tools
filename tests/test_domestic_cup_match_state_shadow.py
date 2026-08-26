from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.prediction.domestic_cup_match_state_shadow import (
    build_match_state_shadow,
)
from backend.models.database import (
    Base,
    DomesticCupMatchStateObservation,
    DomesticCupMatchStateShadowResult,
    DomesticCupMatchStateShadowSnapshot,
    Match,
)
from backend.services.domestic_cup_match_state_shadow_service import (
    persist_match_state_shadow,
    settle_match_state_shadow_snapshots,
)
from backend.tools.evaluate_domestic_cup_match_state_shadow import evaluate_forward


NOW = datetime(2026, 8, 26, 12, 0)
ARTIFACT = {
    "coefficient_version": "test-state-v1",
    "status": "RESEARCH_ONLY",
    "production_allowed": False,
    "state_log_effects": {
        "SINGLE_LEG": {"home": 0.0, "away": 0.0},
        "TWO_LEG_SECOND_AWAY_LEADS": {"home": 0.05, "away": -0.05},
    },
    "neutral_log_effects": {
        "HOME": {"home": 0.0, "away": 0.0},
        "NEUTRAL": {"home": -0.08, "away": 0.04},
    },
}


def _state(tie_state="TWO_LEG_SECOND_AWAY_LEADS", venue="HOME"):
    return {
        "match_id": 200,
        "competition_key": "Copa do Brasil",
        "season_key": "2026",
        "tie_state": tie_state,
        "tie_format": "TWO_LEG",
        "leg_number": 2,
        "venue_mode": venue,
        "resolution_status": "READY",
    }


def _poisson():
    return {
        "lambda_home": 1.2,
        "lambda_away": 0.8,
        "pre_match_state_lambda": {"home": 1.5, "away": 1.0},
        "p1x2": {"home": 44.0, "draw": 31.0, "away": 25.0},
        "p_btts": {"yes": 40.0, "no": 60.0},
        "ou_table": {"2.5": 42.0},
    }


def test_candidate_replaces_legacy_stage_from_pre_state_lambda():
    production = _poisson()
    before = deepcopy(production)

    shadow = build_match_state_shadow(
        match_state=_state(),
        production_poisson=production,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        artifact=ARTIFACT,
        capture_mode="capture",
    )

    assert production == before
    assert shadow["eligible"] is True
    assert shadow["production_effect"] == "NONE"
    assert shadow["control_lambda"] == {"home": 1.5, "away": 1.0}
    assert shadow["published_production_lambda"] == {"home": 1.2, "away": 0.8}
    assert shadow["candidate_lambda"] == {"home": 1.577, "away": 0.951}


def test_unknown_state_and_disabled_mode_fail_closed():
    shadow = build_match_state_shadow(
        match_state=_state(tie_state="UNKNOWN", venue="UNKNOWN"),
        production_poisson=_poisson(),
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        artifact=ARTIFACT,
        capture_mode="off",
    )

    assert shadow["eligible"] is False
    assert shadow["status"] == "DISABLED"
    assert shadow["candidate_lambda"] is None
    assert "MATCH_STATE_TIE_STATE_INELIGIBLE" in shadow["reason_codes"]


def test_default_insufficient_artifact_never_creates_candidate():
    shadow = build_match_state_shadow(
        match_state=_state(),
        production_poisson=_poisson(),
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        artifact={
            "status": "INSUFFICIENT_EVIDENCE",
            "reason_codes": ["MATCH_STATE_HISTORICAL_SAMPLE_GATE_FAILED"],
        },
        capture_mode="capture",
    )

    assert shadow["status"] == "INSUFFICIENT_EVIDENCE"
    assert shadow["eligible"] is False
    assert shadow["candidate_lambda"] is None


def test_snapshot_and_regulation_only_settlement_are_append_only_inputs():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    match = Match(
        id=200,
        home_team="Home FC",
        away_team="Away FC",
        league="Copa do Brasil",
        season="2026",
        match_date=NOW + timedelta(days=1),
        status="scheduled",
    )
    db.add(match)
    db.commit()
    shadow = build_match_state_shadow(
        match_state=_state(), production_poisson=_poisson(),
        kickoff_at=match.match_date, captured_at=NOW,
        artifact=ARTIFACT, capture_mode="capture",
    )

    first = persist_match_state_shadow(
        db, prediction_id="prediction-state-1", match=match, shadow=shadow,
    )
    second = persist_match_state_shadow(
        db, prediction_id="prediction-state-1", match=match, shadow=shadow,
    )
    assert first.id == second.id
    assert db.query(DomesticCupMatchStateShadowSnapshot).count() == 1

    match.status = "finished"
    match.home_score = 4
    match.away_score = 3
    db.add(DomesticCupMatchStateObservation(
        observation_id="regulation-result-200",
        match_id=match.id,
        provider="espn",
        source="espn_summary",
        evidence_mode="FORWARD_PIT",
        competition_key=match.league,
        season_key=match.season,
        observed_at=NOW + timedelta(days=1, hours=2),
        tie_format="TWO_LEG",
        leg_number=2,
        venue_mode="HOME",
        regulation_home_score=1,
        regulation_away_score=1,
        result_period_status="REGULATION_90",
        raw_payload_hash="hash",
        reason_codes_json=[],
        provenance_json={},
    ))
    db.commit()

    assert settle_match_state_shadow_snapshots(db, match_id=match.id) == {
        "settled": 1, "skipped": 0,
    }
    result = db.query(DomesticCupMatchStateShadowResult).one()
    assert (result.regulation_home_score, result.regulation_away_score) == (1, 1)
    assert result.result_1x2 == "DRAW"
    report = evaluate_forward(db)
    assert report["status"] == "FORWARD_EVIDENCE"
    assert report["settled_snapshots"] == 1
    assert set(report["delta"]) == {
        "poisson_nll", "goal_mae", "brier_1x2", "brier_btts",
        "brier_over25", "log_loss_1x2",
    }
    assert settle_match_state_shadow_snapshots(db, match_id=match.id) == {
        "settled": 0, "skipped": 0,
    }
    db.close()
