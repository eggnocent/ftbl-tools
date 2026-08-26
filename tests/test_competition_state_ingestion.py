from __future__ import annotations

from datetime import datetime
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.models.database import (
    Base,
    Match,
    MatchCompetitionObservation,
    MatchProviderId,
    WhoScoredMatch,
)
from backend.services.competition_state_ingestion import (
    capture_mapped_whoscored_match,
    persist_fixture_competition_evidence,
)


NOW = datetime(2026, 8, 26, 12, 0)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(bind=engine)()


def _match(match_id=1):
    return Match(
        id=match_id,
        home_team="Alpha",
        away_team="Beta",
        league="Champions League",
        league_id="uefa.champions",
        season="2026-2027",
        match_date=datetime(2026, 9, 10, 19, 0),
        status="scheduled",
    )


def test_espn_fixture_captures_verified_identity_and_normalized_state():
    engine, db = _session()
    try:
        match = _match()
        db.add(match)
        db.commit()
        fixture = {
            "provider": "espn",
            "espn_id": "401234",
            "league": "Champions League",
            "league_id": "uefa.champions",
            "season": "2026-2027",
            "status": "scheduled",
            "home_score": None,
            "away_score": None,
            "competition_context": {
                "source": "espn_scoreboard",
                "provider_match_id": "401234",
                "round_name": "League Phase",
                "round_number": 1,
                "neutral_site": False,
            },
        }

        result = persist_fixture_competition_evidence(
            db, match, fixture, observed_at=NOW,
        )
        db.commit()

        assert result["captured"] is True
        mapping = db.query(MatchProviderId).one()
        assert (mapping.provider, mapping.provider_match_id, mapping.status) == (
            "espn", "401234", "AUTO_VERIFIED",
        )
        row = db.query(MatchCompetitionObservation).one()
        assert row.stage_code == "LEAGUE_PHASE"
        assert row.round_code == "LEAGUE_PHASE"
        assert row.evidence_mode == "FORWARD_PIT"
    finally:
        db.close()
        engine.dispose()

def test_missing_additive_schema_does_not_erase_fixture_or_identity():
    engine, db = _session()
    try:
        match = _match(2)
        db.add(match)
        db.commit()
        MatchCompetitionObservation.__table__.drop(bind=engine)

        result = persist_fixture_competition_evidence(db, match, {
            "provider": "sofascore",
            "espn_id": "9988",
            "league": "Champions League",
            "season": "2026-2027",
            "status": "scheduled",
            "competition_context": {
                "source": "sofascore_fixture",
                "provider_match_id": "9988",
                "round_name": "League Phase",
            },
        }, observed_at=NOW)
        db.commit()

        assert db.get(Match, 2) is not None
        assert db.query(MatchProviderId).count() == 1
        assert result["captured"] is False
        assert result["reason_codes"] == ["COMP_STATE_SCHEMA_UNAVAILABLE"]
    finally:
        db.close()
        engine.dispose()


def test_whoscored_capture_requires_verified_match_provider_identity():
    engine, db = _session()
    try:
        match = _match(3)
        row = WhoScoredMatch(
            provider="whoscored",
            whoscored_match_id=777,
            league_key_internal="Champions League",
            season_id="2026",
            stage_id="88",
            match_phase="Knockout Phase",
            match_round="Round of 16 - 1st Leg",
            status="scheduled",
        )
        db.add_all([match, row])
        db.commit()

        missing = capture_mapped_whoscored_match(db, row, observed_at=NOW)
        assert missing["captured"] is False
        assert db.query(MatchCompetitionObservation).count() == 0

        db.add(MatchProviderId(
            match_id="3",
            provider="whoscored",
            provider_match_id="777",
            status="AUTO_VERIFIED",
            source="test",
        ))
        db.commit()
        captured = capture_mapped_whoscored_match(db, row, observed_at=NOW)
        db.commit()

        assert captured["captured"] is True
        observation = db.query(MatchCompetitionObservation).one()
        assert observation.stage_code == "KNOCKOUT_PHASE"
        assert observation.round_code == "ROUND_OF_16"
        assert observation.leg_number == 1
    finally:
        db.close()
        engine.dispose()
