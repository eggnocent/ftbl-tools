from datetime import datetime
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.models.database import Base, Match, UefaPhasePolicyDecisionRow, UefaPhasePolicyResult
from backend.services.competition_state import capture_competition_observation
from backend.services.uefa_phase_policy_service import (
    persist_uefa_phase_decision,
    settle_uefa_phase_decisions,
)


def test_decision_is_idempotent_and_settlement_uses_forward_regulation_score():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    try:
        match = Match(
            id=100, home_team="A", away_team="B", league="Champions League",
            season="2026-2027", match_date=datetime(2026, 9, 1, 19, 0),
            status="scheduled",
        )
        db.add(match); db.commit()
        state = {
            "competition_code": "UCL", "season_key": "2026-2027",
            "stage_code": "LEAGUE_PHASE", "round_code": "LEAGUE_PHASE",
            "match_format": "LEAGUE_SINGLE_MATCH", "resolution_status": "READY",
            "evidence_mode": "FORWARD_PIT", "prediction_eligible": True,
        }
        policy = {
            "policy_version": "uefa_phase_policy_v1", "policy_checksum": "a" * 64,
            "artifact_version": "artifact", "artifact_checksum": "b" * 64,
            "status": "ACTIVE", "competition_code": "UCL", "season_key": "2026-2027",
            "phase_key": "LEAGUE_PHASE", "profile_key": "UCL:LEAGUE_PHASE",
            "evidence_mode": "FORWARD_PIT", "reason_codes": [],
            "production_effect": "PHASE_AND_MARKETS", "used_for_final_prediction": True,
            "pre_phase_lambda": {"home": 1.4, "away": 1.2},
        }
        poisson = {
            "lambda_home": 1.5, "lambda_away": 1.1,
            "p1x2": {"home": 48.0, "draw": 25.0, "away": 27.0},
            "p_btts_production": {"yes": 51.0, "no": 49.0},
            "ou_table": {"2.5": 52.0},
            "uefa_phase_market_effects": {"over_2_5_probability": 53.0},
        }
        first = persist_uefa_phase_decision(
            db, prediction_id="prediction-1", match=match, match_state=state,
            policy=policy, poisson_data=poisson, captured_at=datetime(2026, 9, 1, 10, 0),
        )
        second = persist_uefa_phase_decision(
            db, prediction_id="prediction-1", match=match, match_state=state,
            policy=policy, poisson_data=poisson, captured_at=datetime(2026, 9, 1, 10, 0),
        )
        assert first.id == second.id
        assert db.query(UefaPhasePolicyDecisionRow).count() == 1
        changed_poisson = {**poisson, "lambda_home": 1.6}
        with pytest.raises(ValueError, match="PREDICTION_POLICY_DRIFT"):
            persist_uefa_phase_decision(
                db, prediction_id="prediction-1", match=match, match_state=state,
                policy=policy, poisson_data=changed_poisson,
                captured_at=datetime(2026, 9, 1, 10, 0),
            )
        drifted_policy = {**policy, "policy_checksum": "c" * 64}
        with pytest.raises(ValueError, match="PREDICTION_POLICY_DRIFT"):
            persist_uefa_phase_decision(
                db, prediction_id="prediction-1", match=match, match_state=state,
                policy=drifted_policy, poisson_data=poisson,
                captured_at=datetime(2026, 9, 1, 10, 0),
            )
        match.status = "finished"; match.home_score = 2; match.away_score = 1; db.commit()
        capture_competition_observation(db, match, {
            "provider": "sofascore", "provider_match_id": "ss-100",
            "source": "test", "competition_code": "UCL", "season_key": "2026-2027",
            "stage_code": "LEAGUE_PHASE", "round_code": "LEAGUE_PHASE",
            "match_status": "finished", "home_score": 2, "away_score": 1,
            "regulation_home_score": 2, "regulation_away_score": 1,
            "result_period_status": "REGULATION_90",
            "observed_at": datetime(2026, 9, 1, 15, 0), "evidence_mode": "FORWARD_PIT",
        })
        db.commit()
        report = settle_uefa_phase_decisions(db, match_id=100)
        assert report == {"settled": 1, "skipped": 0}
        result = db.query(UefaPhasePolicyResult).one()
        assert result.result_1x2 == "HOME"
        assert set(result.metrics_json) >= {"poisson_nll", "brier_1x2", "brier_btts"}
    finally:
        db.close(); engine.dispose()


def test_phase5_paired_control_decision_settles_both_arms():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    try:
        match = Match(
            id=101, home_team="A", away_team="B", league="Europa League",
            season="2026-2027", match_date=datetime(2026, 9, 2, 19, 0),
            status="scheduled",
        )
        db.add(match); db.commit()
        state = {
            "competition_code": "UEL", "season_key": "2026-2027",
            "stage_code": "LEAGUE_PHASE", "round_code": "LEAGUE_PHASE",
            "match_format": "LEAGUE_SINGLE_MATCH", "resolution_status": "READY",
            "evidence_mode": "FORWARD_PIT", "prediction_eligible": True,
        }
        probabilities = {
            "control": {
                "p1x2": {"home": 0.45, "draw": 0.27, "away": 0.28},
                "btts_yes": 0.51, "over_2_5": 0.52,
            },
            "phase": {
                "p1x2": {"home": 0.47, "draw": 0.26, "away": 0.27},
                "btts_yes": 0.53, "over_2_5": 0.54,
            },
        }
        policy = {
            "policy_version": "uefa_phase_policy_v1", "policy_checksum": "d" * 64,
            "artifact_version": "artifact", "artifact_checksum": "e" * 64,
            "status": "ACTIVE", "rollout_status": "CONTROL_APPLIED",
            "effective_arm": "CONTROL", "competition_code": "UEL",
            "season_key": "2026-2027", "phase_key": "LEAGUE_PHASE",
            "profile_key": "UEL:LEAGUE_PHASE", "evidence_mode": "FORWARD_PIT",
            "reason_codes": [], "production_effect": "GENERIC_UEFA_ONLY",
            "used_for_final_prediction": False, "evidence_eligible": True,
            "control_lambda": {"home": 1.4, "away": 1.2},
            "candidate_lambda": {"home": 1.5, "away": 1.15},
            "control_probabilities": probabilities["control"],
            "candidate_probabilities": probabilities["phase"],
            "published_probabilities": probabilities["control"],
            "configured_authority": {"state": "CANARY", "canary_percent": 10},
            "assignment": {"assigned": False, "bucket_percent": 50.0},
        }
        poisson = {
            "lambda_home": 1.4, "lambda_away": 1.2,
            "p1x2": {"home": 45.0, "draw": 27.0, "away": 28.0},
            "p_btts_production": {"yes": 51.0, "no": 49.0},
            "ou_table": {"2.5": 52.0},
        }
        decision = persist_uefa_phase_decision(
            db, prediction_id="prediction-2", match=match, match_state=state,
            policy=policy, poisson_data=poisson,
            captured_at=datetime(2026, 9, 2, 10, 0),
        )
        assert decision.evidence_eligible is True
        assert decision.publication_integrity_status == "VALID"
        assert decision.effective_arm == "CONTROL"

        match.status = "finished"; db.commit()
        capture_competition_observation(db, match, {
            "provider": "sofascore", "provider_match_id": "ss-101",
            "source": "test", "competition_code": "UEL", "season_key": "2026-2027",
            "stage_code": "LEAGUE_PHASE", "round_code": "LEAGUE_PHASE",
            "match_status": "finished", "home_score": 1, "away_score": 1,
            "regulation_home_score": 1, "regulation_away_score": 1,
            "result_period_status": "REGULATION_90",
            "observed_at": datetime(2026, 9, 2, 15, 0), "evidence_mode": "FORWARD_PIT",
        })
        db.commit()
        assert settle_uefa_phase_decisions(db, match_id=101)["settled"] == 1
        metrics = db.query(UefaPhasePolicyResult).one().metrics_json
        assert set(metrics) == {"control", "phase", "published"}
        assert metrics["published"] == metrics["control"]
    finally:
        db.close(); engine.dispose()
