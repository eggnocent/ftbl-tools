from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services.team_identity_service import TeamIdentityService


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


def _mapped_team(svc, name, prefix, *, fotmob_status="MANUAL_APPROVED", whoscored=True):
    team = svc.upsert_canonical_team(name, is_national_team=True)
    svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", name, status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(team.id, "fotmob", f"{prefix}f", name, status=fotmob_status)
    if whoscored:
        svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", name, status="AUTO_VERIFIED")
    return team


def _match(session, home, away):
    row = Match(
        home_team=home.canonical_name,
        away_team=away.canonical_name,
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(row)
    session.commit()
    return row


def test_one_click_plan_ready_contains_expected_steps(session):
    svc = TeamIdentityService(session)
    home = _mapped_team(svc, "Argentina", "h")
    away = _mapped_team(svc, "Brazil", "a")
    match = _match(session, home, away)

    plan = svc.build_one_click_scrape_plan(match.id)

    assert plan["status"] == "READY"
    assert plan["steps"] == [
        {
            "provider": "whoscored",
            "action": "scrape_team_stats",
            "team_ids": ["hw", "aw"],
        },
        {
            "provider": "fotmob",
            "action": "scrape_lineup_players",
            "team_ids": ["hf", "af"],
        },
    ]


def test_one_click_plan_requires_mapping_when_fotmob_missing(session):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Argentina", is_national_team=True)
    svc.upsert_provider_mapping(home.id, "espn", "he", "Argentina", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(home.id, "whoscored", "hw", "Argentina", status="AUTO_VERIFIED")
    away = _mapped_team(svc, "Brazil", "a")
    match = _match(session, home, away)

    plan = svc.build_one_click_scrape_plan(match.id)

    assert plan["status"] == "TEAM_MAPPING_REQUIRED"
    assert "home.fotmob_team_id" in plan["missing"]


def test_one_click_plan_requires_mapping_when_whoscored_missing(session):
    svc = TeamIdentityService(session)
    home = _mapped_team(svc, "Argentina", "h", whoscored=False)
    away = _mapped_team(svc, "Brazil", "a")
    match = _match(session, home, away)

    plan = svc.build_one_click_scrape_plan(match.id)

    assert plan["status"] == "TEAM_MAPPING_REQUIRED"
    assert "home.whoscored_team_id" in plan["missing"]


def test_one_click_plan_rejects_candidate_mapping(session):
    svc = TeamIdentityService(session)
    home = _mapped_team(svc, "Argentina", "h", fotmob_status="CANDIDATE")
    away = _mapped_team(svc, "Brazil", "a")
    match = _match(session, home, away)

    plan = svc.build_one_click_scrape_plan(match.id)

    assert plan["status"] == "TEAM_MAPPING_REQUIRED"
    assert "home.fotmob_team_id" in plan["missing"]


def test_one_click_plan_accepts_manual_approved_mapping(session):
    svc = TeamIdentityService(session)
    home = _mapped_team(svc, "Argentina", "h", fotmob_status="MANUAL_APPROVED")
    away = _mapped_team(svc, "Brazil", "a", fotmob_status="MANUAL_APPROVED")
    match = _match(session, home, away)

    plan = svc.build_one_click_scrape_plan(match.id)

    assert plan["status"] == "READY"
    assert plan["dependencies"]["home"]["fotmob_team_id"] == "hf"
