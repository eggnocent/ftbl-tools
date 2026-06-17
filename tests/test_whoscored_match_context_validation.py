from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services.team_identity_service import TeamIdentityService
from backend.services.whoscored_match_context_service import (
    validate_whoscored_match_context_against_local_match,
)


URL = "https://www.whoscored.com/matches/1953900/show/international-fifa-world-cup-2026-england-croatia"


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


def mapped_match(session):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("England", country="England", is_national_team=True)
    away = svc.upsert_canonical_team("Croatia", country="Croatia", is_national_team=True)
    usa = svc.upsert_canonical_team("United States", country="United States", is_national_team=True)
    korea = svc.upsert_canonical_team("Korea Republic", country="South Korea", is_national_team=True)
    svc.upsert_alias(usa.id, "USA", provider="whoscored")
    svc.upsert_alias(korea.id, "South Korea", provider="whoscored")
    match = Match(
        id=10,
        home_team="England",
        away_team="Croatia",
        match_date=datetime(2026, 6, 18, 3, 0, 0),
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.commit()
    return match


def header(**overrides):
    value = {
        "whoscored_match_id": "1953900",
        "home_team_name": "England",
        "away_team_name": "Croatia",
        "match_date_text": "Wed, 17-Jun-26",
        "kickoff_time": "21:00",
    }
    value.update(overrides)
    return value


def test_valid_england_croatia_passes_with_timezone_tolerance(session):
    match = mapped_match(session)

    result = validate_whoscored_match_context_against_local_match(str(match.id), header(), URL, db=session)

    assert result["valid"] is True
    assert result["status"] == "MATCHED"
    assert result["checks"]["home_team"] == "MATCH"
    assert result["checks"]["away_team"] == "MATCH"
    assert result["checks"]["kickoff_time"] == "MATCH_WITH_TIMEZONE_TOLERANCE"
    assert result["checks"]["diff_hours"] == 6


def test_home_team_mismatch_fails(session):
    match = mapped_match(session)

    result = validate_whoscored_match_context_against_local_match(
        str(match.id),
        header(home_team_name="France"),
        URL,
        db=session,
    )

    assert result["valid"] is False
    assert result["status"] == "MATCH_URL_MISMATCH"
    assert result["reason"] == "HOME_AWAY_TEAM_MISMATCH"


def test_away_team_mismatch_fails(session):
    match = mapped_match(session)

    result = validate_whoscored_match_context_against_local_match(
        str(match.id),
        header(away_team_name="France"),
        URL,
        db=session,
    )

    assert result["valid"] is False
    assert result["reason"] == "HOME_AWAY_TEAM_MISMATCH"


def test_reversed_home_away_fails(session):
    match = mapped_match(session)

    result = validate_whoscored_match_context_against_local_match(
        str(match.id),
        header(home_team_name="Croatia", away_team_name="England"),
        URL,
        db=session,
    )

    assert result["valid"] is False
    assert result["reason"] == "HOME_AWAY_REVERSED"


def test_date_difference_over_24h_fails(session):
    match = mapped_match(session)

    result = validate_whoscored_match_context_against_local_match(
        str(match.id),
        header(match_date_text="Mon, 15-Jun-26", kickoff_time="21:00"),
        URL,
        db=session,
    )

    assert result["valid"] is False
    assert result["reason"] == "KICKOFF_TIME_MISMATCH"


def test_missing_scraped_date_warns_but_does_not_fail_if_teams_match(session):
    match = mapped_match(session)

    result = validate_whoscored_match_context_against_local_match(
        str(match.id),
        header(match_date_text=None, kickoff_time=None),
        URL,
        db=session,
    )

    assert result["valid"] is True
    assert "SCRAPED_KICKOFF_NOT_PARSED" in result["warnings"]
