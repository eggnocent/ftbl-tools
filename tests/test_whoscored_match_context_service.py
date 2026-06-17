from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, MatchPreviousMeeting, MatchRecentForm, MatchVenueContext
from backend.services.match_identity_service import MatchIdentityService
from backend.services.scrape_planner_service import ScrapePlannerService
from backend.services.team_identity_service import TeamIdentityService
from backend.services.whoscored_match_context_service import (
    scrape_whoscored_match_context_for_match,
    upsert_match_previous_meetings,
    upsert_match_recent_form,
    upsert_match_venue_context,
)
from tests.test_whoscored_match_context_parser import sample_raw


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        yield db
    finally:
        db.close()


def mapped_match(session, status="MANUAL_APPROVED"):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("England", country="England", is_national_team=True)
    away = svc.upsert_canonical_team("Croatia", country="Croatia", is_national_team=True)
    svc.upsert_provider_mapping(home.id, "whoscored", "1", "England", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(away.id, "whoscored", "2", "Croatia", status="AUTO_VERIFIED")
    match = Match(id=10, home_team="England", away_team="Croatia", league="FIFA World Cup", home_canonical_team_id=home.id, away_canonical_team_id=away.id)
    session.add(match)
    session.flush()
    MatchIdentityService(session).upsert_match_provider_id(
        match_id=match.id,
        provider="whoscored",
        provider_match_id="1953900",
        provider_match_url="https://www.whoscored.com/matches/1953900/show/x",
        status=status,
    )
    session.commit()
    return match


def test_exact_whoscored_match_mapping_accepted(session):
    match = mapped_match(session)
    plan = ScrapePlannerService(session).build_match_history_context_plan(match.id)

    assert plan["status"] == "READY"
    assert plan["whoscored_match_id"] == "1953900"


def test_candidate_whoscored_match_mapping_rejected(session):
    match = mapped_match(session, status="CANDIDATE")
    plan = ScrapePlannerService(session).build_match_history_context_plan(match.id)

    assert plan["status"] == "MATCH_PROVIDER_MAPPING_REQUIRED"
    assert plan["missing"] == ["whoscored_match_id"]


def test_upserts_are_idempotent(session):
    rows = [{
        "match_id": "10", "canonical_team_id": 1, "provider_team_id": "1", "source": "whoscored",
        "context_side": "home", "form_order": 1, "opponent_name": "Serbia", "result": "W",
    }]
    meetings = [{
        "match_id": "10", "source": "whoscored", "meeting_order": 1,
        "home_team_name": "England", "away_team_name": "Croatia",
    }]
    venue = {"match_id": "10", "source": "whoscored", "venue_name": "Wembley Stadium"}

    assert upsert_match_recent_form(session, rows) == (1, 0)
    assert upsert_match_recent_form(session, rows) == (0, 1)
    assert upsert_match_previous_meetings(session, meetings) == (1, 0)
    assert upsert_match_previous_meetings(session, meetings) == (0, 1)
    assert upsert_match_venue_context(session, venue) is True
    assert upsert_match_venue_context(session, venue) is True
    session.commit()

    assert session.query(MatchRecentForm).count() == 1
    assert session.query(MatchPreviousMeeting).count() == 1
    assert session.query(MatchVenueContext).count() == 1


def test_missing_h2h_returns_partial_not_fail(monkeypatch, session):
    match = mapped_match(session)
    raw = {**sample_raw(), "previous_meetings": []}
    monkeypatch.setattr("backend.services.whoscored_match_context_service.fetch_whoscored_match_context", lambda *a, **k: raw)

    result = scrape_whoscored_match_context_for_match(session, match.id, "force_refresh")

    assert result["status"] == "PARTIAL_SUCCESS"
    assert result["home_recent_form_count"] == 2
    assert result["previous_meetings_count"] == 0
