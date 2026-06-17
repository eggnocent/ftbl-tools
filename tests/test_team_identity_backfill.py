from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, TeamProviderId, WhoScoredTeam
from backend.services.team_identity_service import TeamIdentityService
from backend.tools.backfill_team_identity_from_espn_matches import backfill as backfill_espn
from backend.tools.backfill_team_identity_from_whoscored import backfill as backfill_whoscored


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


def test_match_espn_backfill_updates_home_away_canonical_id(session):
    match = Match(
        sofascore_id="espn-event-1",
        home_team="United States",
        away_team="South Korea",
        home_team_espn_id="660",
        away_team_espn_id="451",
        league="FIFA Friendlies",
        league_id="fifa.friendlies",
        season="2025-2026",
    )
    session.add(match)
    session.commit()

    result = backfill_espn(db=session)
    session.refresh(match)

    assert result["matches_ready"] == 1
    assert match.home_canonical_team_id is not None
    assert match.away_canonical_team_id is not None
    assert match.mapping_status == "READY"


def test_missing_verified_provider_id_generates_team_mapping_required(session):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("United States", is_national_team=True)
    away = svc.upsert_canonical_team("South Korea", is_national_team=True)
    svc.upsert_provider_mapping(home.id, "espn", "660", "United States", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(away.id, "espn", "451", "South Korea", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(home.id, "fotmob", "6719", "USA", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(away.id, "fotmob", "9777", "South Korea", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(home.id, "whoscored", "100", "United States", status="CANDIDATE")
    svc.upsert_provider_mapping(away.id, "whoscored", "101", "South Korea", status="AUTO_VERIFIED")
    match = Match(
        home_team="United States",
        away_team="South Korea",
        league="FIFA Friendlies",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.commit()

    deps = svc.prepare_match_scrape_dependencies(match.id)

    assert deps["status"] == "TEAM_MAPPING_REQUIRED"
    assert "home.whoscored_team_id" in deps["missing"]


def test_whoscored_backfill_creates_auto_verified_national_mapping(session):
    session.add(WhoScoredTeam(
        provider="whoscored",
        whoscored_team_id=345,
        team_name="United States",
        country_name="United States",
        is_national_team=True,
        league_key_internal="fifa.friendlies",
        season_id="10965",
        stage_id="24980",
        aliases='["USA", "USMNT"]',
    ))
    session.commit()

    result = backfill_whoscored(national_teams_first=True, include_clubs=False, db=session)

    mapping = session.query(TeamProviderId).filter_by(provider="whoscored", provider_team_id="345").one()
    assert result["canonical_teams_touched"] == 1
    assert mapping.status == "AUTO_VERIFIED"

