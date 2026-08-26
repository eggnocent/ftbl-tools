from datetime import datetime, timedelta
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.models.database import Base, Match, TeamCanonical
from backend.scraper.espn import _event_competition_observation
from backend.scraper.sofascore import _parse_event_fixture
from backend.scraper.sofascore_fixtures import _parse_event
from backend.services.competition_state import capture_competition_observation, resolve_competition_match_state


def test_espn_leg_object_and_knockout_round_playoffs_are_normalized():
    observation = _event_competition_observation({
        "id": "401", "season": {"slug": "knockout-round-playoffs"},
        "competitions": [{"leg": {"value": 2, "displayValue": "2nd Leg"}}],
    })
    assert observation["leg_number"] == 2
    assert observation["round_name"] == "Knockout Round Playoffs"


def test_sofa_previous_leg_id_is_retained_as_structured_second_leg_evidence():
    event = {
        "id": 9002,
        "startTimestamp": 1788206400,
        "status": {"type": "notstarted"},
        "homeTeam": {"name": "Alpha"},
        "awayTeam": {"name": "Beta"},
        "season": {"name": "2026/27"},
        "tournament": {"uniqueTournament": {"id": 7}},
        "roundInfo": {"name": "Round of 16", "round": 5},
        "previousLegEventId": 9001,
    }

    primary = _parse_event_fixture(event, "Champions League")
    batch = _parse_event(event, "Champions League", "7")

    assert primary["competition_context"]["leg_number"] == 2
    assert primary["competition_context"]["previous_leg_event_id"] == 9001
    assert batch["competition_context"]["leg_number"] == 2
    assert batch["competition_context"]["previous_leg_event_id"] == 9001


def test_sofa_qualification_round_number_is_provider_text_not_calendar_guess():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    now = datetime(2026, 8, 1, 12, 0)
    try:
        db.add_all([
            TeamCanonical(id=1, canonical_name="A"), TeamCanonical(id=2, canonical_name="B"),
        ])
        match = Match(
            id=1, home_team="A", away_team="B", home_canonical_team_id=1,
            away_canonical_team_id=2, league="Champions League", season="2026-2027",
            match_date=now + timedelta(days=3), status="scheduled",
        )
        db.add(match); db.commit()
        capture_competition_observation(db, match, {
            "provider": "sofascore", "provider_match_id": "1", "source": "test",
            "competition_code": "UCL", "season_key": "2026-2027",
            "round_name": "Qualification Round 1", "leg_number": 1,
            "observed_at": now, "evidence_mode": "FORWARD_PIT",
        })
        state = resolve_competition_match_state(db, match, as_of_utc=now)
        assert state.stage_code == "QUALIFYING"
        assert state.round_code == "FIRST_QUALIFYING_ROUND"
        assert state.evidence_mode == "FORWARD_PIT"
    finally:
        db.close(); engine.dispose()
