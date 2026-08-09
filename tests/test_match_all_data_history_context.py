from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services.match_identity_service import MatchIdentityService
from backend.services.scrape_planner_service import ScrapePlannerService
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


def mapped_match(session):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("England", country="England", is_national_team=True)
    away = svc.upsert_canonical_team("Croatia", country="Croatia", is_national_team=True)
    for team, prefix in ((home, "h"), (away, "a")):
        svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        svc.upsert_provider_mapping(team.id, "fotmob", f"{prefix}f", team.canonical_name, status="MANUAL_APPROVED")
        svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    match = Match(
        id=30,
        home_team="England",
        away_team="Croatia",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.flush()
    identity = MatchIdentityService(session)
    identity.upsert_match_provider_id(match_id=match.id, provider="fotmob", provider_match_id="4667825", status="MANUAL_APPROVED")
    identity.upsert_match_provider_id(
        match_id=match.id,
        provider="whoscored",
        provider_match_id="1953900",
        provider_match_url="https://www.whoscored.com/matches/1953900/show/international-fifa-world-cup-2026-england-croatia",
        status="MANUAL_APPROVED",
    )
    session.commit()
    return match


def test_match_all_data_excludes_whoscored_match_context(session):
    match = mapped_match(session)
    plan = ScrapePlannerService(session).build_match_all_data_plan(match.id)

    history_steps = [
        step for step in plan["steps"]
        if step.get("provider") == "whoscored" and step.get("action") == "scrape_match_context"
    ]

    assert history_steps == []
    assert all(step.get("provider") != "whoscored" for step in plan["steps"])


def test_dedicated_history_context_plan_can_still_use_whoscored(session):
    match = mapped_match(session)
    plan = ScrapePlannerService(session).build_match_history_context_plan(match.id)

    history_steps = [
        step for step in plan["steps"]
        if step.get("provider") == "whoscored" and step.get("action") == "scrape_match_context"
    ]

    assert history_steps
    assert history_steps[0].get("whoscored_match_id") == "1953900"
    assert history_steps[0].get("execution_status") != "SKIPPED_NOT_IMPLEMENTED"
