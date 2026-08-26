from datetime import datetime, timedelta
import os
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.prediction.domestic_cup_policy import evaluate_domestic_cup_policy
from backend.models.database import (
    Base,
    DomesticCupMatchStateObservation,
    DomesticCupPolicyResult,
    Match,
)
from backend.services.domestic_cup_policy_service import (
    persist_policy_decision,
    settle_policy_decisions,
)


NOW = datetime(2026, 8, 26, 12, 0)


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)()


def _decision():
    return evaluate_domestic_cup_policy(
        match_id=49185,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        input_scope={
            "domestic_cup": True,
            "mode": "active",
            "evidence_mode": "FORWARD_PIT",
            "match_competition": "Copa do Brasil",
            "season_key": "2026",
            "home": {"scope_source": "PARENT_LEAGUE", "pyramid_level": 1},
            "away": {"scope_source": "PARENT_LEAGUE", "pyramid_level": 2},
        },
        match_state={
            "tie_state": "SINGLE_LEG",
            "venue_mode": "HOME",
            "resolution_status": "READY",
            "evidence_mode": "FORWARD_PIT",
        },
        pre_match_state_lambda={"home": 1.2, "away": 0.8},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact={
            "status": "RESEARCH_ONLY",
            "coefficient_version": "strength-test-v1",
            "beta_per_level": 0.2,
        },
        match_state_artifact={
            "status": "RESEARCH_ONLY",
            "coefficient_version": "state-test-v1",
            "state_log_effects": {"SINGLE_LEG": {"home": 0.0, "away": 0.0}},
            "neutral_log_effects": {"HOME": {"home": 0.0, "away": 0.0}},
        },
        rollout_authority={},
        market_model_context={
            "var_home": None,
            "var_away": None,
            "n_matches": 2,
            "is_cup": True,
            "is_nt": False,
            "match_league": "Copa do Brasil",
        },
    )


def test_policy_decision_persistence_is_idempotent_and_append_only():
    db = _db()
    match = Match(
        id=49185,
        home_team="Athletico",
        away_team="Ferroviaria",
        league="Copa do Brasil",
        season="2026",
        match_date=NOW + timedelta(days=1),
        status="scheduled",
    )
    db.add(match)
    db.commit()

    first = persist_policy_decision(
        db,
        prediction_id="prediction-phase4-1",
        match=match,
        decision=_decision(),
        published_probabilities={"p1x2": {"home": 44.0, "draw": 31.0, "away": 25.0}},
    )
    second = persist_policy_decision(
        db,
        prediction_id="prediction-phase4-1",
        match=match,
        decision=_decision(),
        published_probabilities={"p1x2": {"home": 44.0, "draw": 31.0, "away": 25.0}},
    )

    assert first.id == second.id
    assert first.decision_id == second.decision_id
    assert first.effective_arm == "CONTROL"
    assert first.used_for_final_prediction is False

    first.status = "TAMPERED"
    with pytest.raises(ValueError, match="append-only"):
        db.commit()


def test_settlement_requires_explicit_regulation_score_evidence():
    db = _db()
    match = Match(
        id=49185,
        home_team="Athletico",
        away_team="Ferroviaria",
        league="Copa do Brasil",
        season="2026",
        match_date=NOW - timedelta(days=1),
        status="finished",
        home_score=3,
        away_score=2,
    )
    db.add(match)
    db.commit()
    persist_policy_decision(
        db,
        prediction_id="prediction-phase4-settlement",
        match=match,
        decision=_decision(),
    )

    assert settle_policy_decisions(db, match_id=match.id) == {
        "settled": 0,
        "skipped": 1,
    }

    db.add(DomesticCupMatchStateObservation(
        observation_id="phase4-regulation-score",
        match_id=match.id,
        provider="sofascore",
        source="sofascore_fixture",
        evidence_mode="FORWARD_PIT",
        competition_key=match.league,
        season_key=match.season,
        observed_at=NOW,
        round_name="Round of 16",
        round_number=16,
        tie_format="SINGLE_LEG",
        leg_number=None,
        venue_mode="HOME",
        neutral_site=False,
        regulation_home_score=1,
        regulation_away_score=1,
        result_period_status="EXTRA_TIME",
        raw_payload_hash="score-hash",
        reason_codes_json=[],
        provenance_json={},
    ))
    db.commit()

    assert settle_policy_decisions(db, match_id=match.id) == {
        "settled": 1,
        "skipped": 0,
    }
    assert settle_policy_decisions(db, match_id=match.id) == {
        "settled": 0,
        "skipped": 0,
    }


def test_settlement_ignores_reconstructed_scores_and_rejects_provider_conflict():
    db = _db()
    trusted = Match(
        id=49186,
        home_team="Blackpool",
        away_team="Lincoln City",
        league="Carabao Cup",
        season="2026-2027",
        match_date=NOW - timedelta(days=1),
        status="finished",
    )
    conflicted = Match(
        id=49187,
        home_team="Wigan",
        away_team="Salford",
        league="Carabao Cup",
        season="2026-2027",
        match_date=NOW - timedelta(days=1),
        status="finished",
    )
    db.add_all([trusted, conflicted])
    db.commit()
    persist_policy_decision(
        db, prediction_id="trusted-score", match=trusted, decision=_decision(),
    )
    persist_policy_decision(
        db, prediction_id="conflicted-score", match=conflicted, decision=_decision(),
    )

    def observation(match_id, provider, mode, home, away, suffix):
        return DomesticCupMatchStateObservation(
            observation_id=f"score-{match_id}-{suffix}",
            match_id=match_id,
            provider=provider,
            source=f"{provider}_fixture",
            evidence_mode=mode,
            competition_key="Carabao Cup",
            season_key="2026-2027",
            observed_at=NOW,
            round_name="Second Round",
            round_number=2,
            tie_format="SINGLE_LEG",
            leg_number=None,
            venue_mode="HOME",
            neutral_site=False,
            regulation_home_score=home,
            regulation_away_score=away,
            result_period_status="REGULATION_90",
            raw_payload_hash=f"hash-{match_id}-{suffix}",
            reason_codes_json=[],
            provenance_json={},
        )

    db.add_all([
        observation(trusted.id, "sofascore", "FORWARD_PIT", 1, 0, "forward"),
        observation(trusted.id, "backfill", "RECONSTRUCTED", 4, 3, "reconstructed"),
        observation(conflicted.id, "sofascore", "FORWARD_PIT", 1, 0, "sofascore"),
        observation(conflicted.id, "espn", "FORWARD_PIT", 2, 0, "espn"),
    ])
    db.commit()

    assert settle_policy_decisions(db, match_id=trusted.id) == {
        "settled": 1,
        "skipped": 0,
    }
    trusted_result = db.query(DomesticCupPolicyResult).filter_by(
        match_id=trusted.id,
    ).one()
    assert (trusted_result.regulation_home_score, trusted_result.regulation_away_score) == (1, 0)
    assert settle_policy_decisions(db, match_id=conflicted.id) == {
        "settled": 0,
        "skipped": 1,
    }
