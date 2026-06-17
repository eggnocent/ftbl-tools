from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services.scrape_executor_service import execute_scrape_job
from backend.services.scrape_job_service import ScrapeJobService
from backend.services.scrape_planner_service import ScrapePlannerService
from backend.services.team_identity_service import TeamIdentityService
from tests.test_whoscored_match_context_persistence import raw_dom_result


@pytest.fixture
def session(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    class NonClosingSession:
        def __getattr__(self, name):
            return getattr(db, name)

        def close(self):
            pass

    monkeypatch.setattr("backend.services.scrape_executor_service.SessionLocal", lambda: NonClosingSession())
    try:
        yield db
    finally:
        db.close()


def match_without_provider_mapping(session):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("England", country="England", is_national_team=True)
    away = svc.upsert_canonical_team("Croatia", country="Croatia", is_national_team=True)
    for team, provider_id in ((home, "1"), (away, "2")):
        svc.upsert_provider_mapping(team.id, "whoscored", provider_id, team.canonical_name, status="AUTO_VERIFIED")
    match = Match(
        id=20,
        home_team="England",
        away_team="Croatia",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.commit()
    return match


def test_history_context_executor_accepts_explicit_url_override(monkeypatch, session):
    match = match_without_provider_mapping(session)
    url = "https://www.whoscored.com/matches/1953900/show/international-fifa-world-cup-2026-england-croatia"
    monkeypatch.setattr(
        "backend.services.whoscored_match_context_service.fetch_whoscored_match_context",
        lambda *a, **k: raw_dom_result(),
    )

    plan = ScrapePlannerService(session).build_match_history_context_plan(match.id, url_override=url)
    job = ScrapeJobService(session).create_scrape_job(
        "MATCH_HISTORY_CONTEXT",
        "match",
        match.id,
        "force_refresh",
        {"plan": plan},
        total_items=len(plan["steps"]),
    )

    execute_scrape_job(job.id)
    session.refresh(job)

    assert plan["status"] == "READY"
    assert plan["whoscored_match_id"] == "1953900"
    assert job.status == "SUCCESS"
    assert job.result_json["source"] == "whoscored_dom"
    assert job.result_json["previous_meetings_count"] == 6
    assert job.result_json["home_recent_form_count"] == 5
    assert job.result_json["away_recent_form_count"] == 5
