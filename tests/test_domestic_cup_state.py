from dataclasses import replace
from datetime import datetime, timedelta
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, TeamStats
from backend.services.domestic_cup_ingestion_service import (
    persist_fixture_domestic_cup_evidence,
)
from backend.services.domestic_cup_state import resolve_domestic_cup_state
from backend.services.match_competition_context import (
    persist_match_competition_context,
    resolve_match_competition_context,
)


NOW = datetime(2026, 8, 27, 12, 0)


def test_deep_resolver_returns_one_coherent_read_only_snapshot():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    match = Match(
        id=81001,
        home_team="Higher FC",
        away_team="Lower FC",
        home_canonical_team_id=101,
        away_canonical_team_id=202,
        league="Carabao Cup",
        season="2026-2027",
        match_date=NOW + timedelta(days=1),
        status="scheduled",
    )
    db.add_all([
        match,
        TeamStats(
            id=81011, team_name="Higher FC", canonical_team_id=101,
            league="Premier League", season="2026-2027", matches_played=2,
            updated_at=NOW - timedelta(hours=1),
        ),
        TeamStats(
            id=81012, team_name="Lower FC", canonical_team_id=202,
            league="Championship", season="2026-2027", matches_played=2,
            updated_at=NOW - timedelta(hours=1),
        ),
    ])
    db.commit()
    try:
        state = resolve_domestic_cup_state(
            db,
            match,
            as_of=NOW,
            event_as_of=NOW,
            provider_observation={
                "source": "espn_scoreboard",
                "round_name": "Second Round",
                "neutral_site": False,
            },
        )

        assert state is not None
        assert state.resolution_status == "READY"
        assert state.prediction_eligible is True
        assert state.context.round_code == "ROUND_2"
        assert state.context.tie_id == state.match_state.tie_id
        assert state.context.division_gap == 1
        assert state.to_dict()["competition_context"]["format_rule_version"] == "domestic_cup_formats_v1"
        assert not db.new and not db.dirty and not db.deleted

        reconstructed_format = resolve_domestic_cup_state(
            db,
            match,
            as_of=NOW,
            event_as_of=NOW,
            provider_observation={
                "source": "context_backfill",
                "round_name": "Second Round",
                "neutral_site": False,
                "format_rule_evidence_mode": "RECONSTRUCTED",
            },
        )

        assert reconstructed_format is not None
        assert reconstructed_format.context.format_evidence_mode == "RECONSTRUCTED"
        assert reconstructed_format.prediction_eligible is False
        assert not db.new and not db.dirty and not db.deleted
    finally:
        db.close()


def test_forward_capture_supersedes_reconstructed_backfill_without_rewriting_history():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    backfilled_at = NOW - timedelta(hours=2)
    captured_at = NOW
    match = Match(
        id=81002,
        home_team="Higher FC",
        away_team="Lower FC",
        home_canonical_team_id=101,
        away_canonical_team_id=202,
        league="Carabao Cup",
        season="2026-2027",
        match_date=NOW + timedelta(days=1),
        status="scheduled",
    )
    db.add_all([
        match,
        TeamStats(
            id=81021, team_name="Higher FC", canonical_team_id=101,
            league="Premier League", season="2026-2027", matches_played=2,
            updated_at=NOW - timedelta(hours=3),
        ),
        TeamStats(
            id=81022, team_name="Lower FC", canonical_team_id=202,
            league="Championship", season="2026-2027", matches_played=2,
            updated_at=NOW - timedelta(hours=3),
        ),
    ])
    db.commit()
    try:
        backfilled = resolve_match_competition_context(
            db,
            match,
            as_of=backfilled_at,
            provider_observation={
                "source": "context_backfill",
                "round_name": "Second Round",
                "neutral_site": False,
            },
        )
        assert backfilled is not None
        backfilled = replace(
            backfilled,
            format_evidence_mode="RECONSTRUCTED",
            provenance={
                **dict(backfilled.provenance),
                "format_rule_evidence_mode": "RECONSTRUCTED",
                "format_rule_backfill_source": "domestic_cup_format_registry_backfill",
            },
        )
        persist_match_competition_context(db, match, context=backfilled)
        db.commit()

        capture = persist_fixture_domestic_cup_evidence(
            db,
            match,
            {
                "provider": "espn",
                "espn_id": "401908123",
                "competition_context": {
                    "source": "espn_scoreboard",
                    "provider_match_id": "401908123",
                    "round_name": "Second Round",
                    "neutral_site": False,
                },
            },
            observed_at=captured_at,
        )
        db.commit()
        assert capture["captured"] is True

        before_capture = resolve_domestic_cup_state(
            db,
            match,
            as_of=captured_at - timedelta(minutes=1),
            event_as_of=captured_at - timedelta(minutes=1),
        )
        assert before_capture is not None
        assert before_capture.context.format_evidence_mode == "RECONSTRUCTED"
        assert before_capture.prediction_eligible is False

        after_capture = resolve_domestic_cup_state(
            db,
            match,
            as_of=captured_at,
            event_as_of=captured_at,
        )

        assert after_capture is not None
        assert after_capture.context.format_evidence_mode == "FORWARD_PIT"
        assert after_capture.match_state.evidence_mode == "FORWARD_PIT"
        assert after_capture.prediction_eligible is True
    finally:
        db.close()
