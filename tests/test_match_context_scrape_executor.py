from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core import config
from backend.api import routes
from backend.models.database import Base, FotMobMatchLineup, Match, TeamProviderId
from backend.services.match_identity_service import MatchIdentityService
from backend.services.scrape_executor_service import execute_scrape_job
from backend.services.scrape_job_service import ScrapeJobService
from backend.services.scrape_planner_service import ScrapePlannerService
from backend.services.team_identity_service import TeamIdentityService
from tests.test_whoscored_match_context_parser import sample_raw as history_raw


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


def mapped_match(session, *, fotmob_status="MANUAL_APPROVED", whoscored_status="MANUAL_APPROVED"):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("England", country="England", is_national_team=True)
    away = svc.upsert_canonical_team("Croatia", country="Croatia", is_national_team=True)
    for team, prefix in ((home, "h"), (away, "a")):
        svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        svc.upsert_provider_mapping(team.id, "fotmob", f"{prefix}f", team.canonical_name, status="MANUAL_APPROVED")
        svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    match = Match(id=10, home_team="England", away_team="Croatia", league="FIFA World Cup", home_canonical_team_id=home.id, away_canonical_team_id=away.id)
    session.add(match)
    session.flush()
    identity = MatchIdentityService(session)
    identity.upsert_match_provider_id(match_id=match.id, provider="fotmob", provider_match_id="4667825", status=fotmob_status)
    identity.upsert_match_provider_id(match_id=match.id, provider="whoscored", provider_match_id="1953900", provider_match_url="https://example.test/ws", status=whoscored_status)
    session.commit()
    return match


def lineup_raw():
    return {
        "lineups": {
            "home": {
                "formation": "4-2-3-1",
                "coach": {"id": "179347", "name": "Thomas Tuchel", "url": "/players/179347/thomas-tuchel"},
                "starting": [{"id": 1, "name": "Home Player"}],
            },
            "away": {
                "formation": "4-3-3",
                "coach": {"id": "123", "name": "Away Manager", "url": "/players/123/away-manager"},
                "starting": [{"id": 2, "name": "Away Player"}],
            },
        }
    }


def profile_raw(manager_id, name):
    return {"id": str(manager_id), "name": name, "stats": {"wins": 1, "draws": 0, "losses": 0}}


def test_match_history_context_executor_success(monkeypatch, session):
    match = mapped_match(session)
    monkeypatch.setattr("backend.services.whoscored_match_context_service.fetch_whoscored_match_context", lambda *a, **k: history_raw())
    plan = ScrapePlannerService(session).build_match_history_context_plan(match.id)
    job = ScrapeJobService(session).create_scrape_job("MATCH_HISTORY_CONTEXT", "match", match.id, "force_refresh", {"plan": plan}, total_items=1)

    execute_scrape_job(job.id)
    session.refresh(job)

    assert job.status == "SUCCESS"
    assert job.result_json["home_recent_form_count"] == 2
    assert job.result_json["previous_meetings_count"] == 2


def test_match_manager_context_runs_lineup_prerequisite(monkeypatch, session):
    match = mapped_match(session)
    monkeypatch.setattr("backend.services.fotmob_lineup_service.fetch_fotmob_match_lineup", lambda *a, **k: lineup_raw())
    monkeypatch.setattr("backend.services.fotmob_manager_profile_service.fetch_fotmob_manager_profile", lambda manager_id, *a, **k: profile_raw(manager_id, f"Manager {manager_id}"))
    plan = ScrapePlannerService(session).build_match_manager_context_plan(match.id)
    job = ScrapeJobService(session).create_scrape_job("MATCH_MANAGER_CONTEXT", "match", match.id, "force_refresh", {"plan": plan}, total_items=len(plan["steps"]))

    execute_scrape_job(job.id)
    session.refresh(job)

    assert plan["requires"] == ["MATCH_LINEUP"]
    assert job.status == "SUCCESS"
    assert job.result_json["manager_assignments_upserted"] == 2
    assert job.result_json["manager_profiles_inserted"] == 2


def test_candidate_fotmob_mapping_rejected_for_manager_context(session):
    match = mapped_match(session, fotmob_status="CANDIDATE")
    plan = ScrapePlannerService(session).build_match_manager_context_plan(match.id)

    assert plan["status"] == "MATCH_PROVIDER_MAPPING_REQUIRED"
    assert plan["missing"] == ["fotmob_match_id"]


def test_scrape_all_fotmob_team_autoresolve_ignores_non_verified_team_mapping(monkeypatch, session):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Home FC")
    away = svc.upsert_canonical_team("Away FC")
    svc.upsert_provider_mapping(
        home.id,
        "fotmob",
        "candidate-home",
        "Home FC",
        status="CANDIDATE",
        source="test_candidate",
    )
    svc.upsert_provider_mapping(
        away.id,
        "fotmob",
        "away-verified",
        "Away FC",
        status="AUTO_VERIFIED",
        source="test_verified",
    )
    match = Match(
        id=20,
        home_team="Home FC",
        away_team="Away FC",
        league="Demo League",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.commit()

    monkeypatch.setattr(
        "backend.scraper.fotmob_match.resolve_fotmob_team_ids_via_fixture",
        lambda *_args, **_kwargs: {
            "home_team_id": "home-verified",
            "away_team_id": "away-verified",
            "match_id": None,
            "league": "Demo League",
            "score": 1.0,
            "date_ok": False,
        },
    )

    changed = routes._autoresolve_fotmob_team_mapping(session, match.id)

    assert changed is True
    verified_home = session.query(TeamProviderId).filter(
        TeamProviderId.canonical_team_id == home.id,
        TeamProviderId.provider == "fotmob",
        TeamProviderId.provider_team_id == "home-verified",
        TeamProviderId.status == "AUTO_VERIFIED",
    ).one_or_none()
    assert verified_home is not None


def test_match_all_data_is_fotmob_only_for_match_detail(monkeypatch, session):
    match = mapped_match(session)
    session.add_all([
        FotMobMatchLineup(match_id=str(match.id), fotmob_match_id="4667825", canonical_team_id=match.home_canonical_team_id, fotmob_team_id="hf", team_name="England", side="home", manager_name="Thomas Tuchel", fotmob_manager_id="179347"),
        FotMobMatchLineup(match_id=str(match.id), fotmob_match_id="4667825", canonical_team_id=match.away_canonical_team_id, fotmob_team_id="af", team_name="Croatia", side="away", manager_name="Away Manager", fotmob_manager_id="123"),
    ])
    session.commit()
    monkeypatch.setattr("backend.services.whoscored_match_context_service.fetch_whoscored_match_context", lambda *a, **k: history_raw())
    monkeypatch.setattr("backend.services.fotmob_lineup_service.fetch_fotmob_match_lineup", lambda *a, **k: lineup_raw())
    monkeypatch.setattr("backend.services.fotmob_player_stats_service.fetch_fotmob_match_player_stats", lambda *a, **k: {"playerStats": {}})
    monkeypatch.setattr("backend.services.fotmob_manager_profile_service.fetch_fotmob_manager_profile", lambda manager_id, *a, **k: profile_raw(manager_id, f"Manager {manager_id}"))

    plan = ScrapePlannerService(session).build_match_all_data_plan(match.id)

    actions = [(step.get("provider"), step.get("action")) for step in plan["steps"]]
    assert ("whoscored", "scrape_match_context") not in actions
    assert all(step.get("provider") != "whoscored" for step in plan["steps"])
    assert ("fotmob", "scrape_manager_context") in actions
    assert all(step.get("execution_status") != "SKIPPED_NOT_IMPLEMENTED" for step in plan["steps"])
    assert config.PREDICTION_RECENT_FORM_PRIOR_ENABLED is False
    assert config.PREDICTION_H2H_PRIOR_ENABLED is False
    assert config.PREDICTION_MANAGER_PRIOR_ENABLED is False
    assert config.PREDICTION_VENUE_CONTEXT_PRIOR_ENABLED is False


def test_match_all_data_legacy_whoscored_context_step_is_skipped(monkeypatch, session):
    match = mapped_match(session)

    def fail_discover(*_args, **_kwargs):
        raise AssertionError("MATCH_ALL_DATA must not auto-discover WhoScored match URLs")

    monkeypatch.setattr(
        "backend.services.scrape_executor_service._execute_whoscored_match_context_auto_discover",
        fail_discover,
    )
    plan = {
        "status": "READY",
        "steps": [{
            "provider": "whoscored",
            "action": "scrape_match_context",
            "match_id": match.id,
            "execution_status": "SKIPPED_NOT_AVAILABLE",
            "missing": ["whoscored_match_id"],
        }],
    }
    job = ScrapeJobService(session).create_scrape_job(
        "MATCH_ALL_DATA",
        "match",
        match.id,
        "missing_only",
        {"plan": plan},
        total_items=1,
    )

    execute_scrape_job(job.id)
    session.refresh(job)

    item = job.result_json["items"][0]
    assert item["status"] == "SKIPPED_NOT_AVAILABLE"
    assert item["reason"] == "match_all_data_detail_is_fotmob_only"
