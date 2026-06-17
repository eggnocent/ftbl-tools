from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, FotMobMatchLineupPlayer, Match
from backend.services.match_identity_service import MatchIdentityService
from backend.services.scrape_executor_service import execute_scrape_job
from backend.services.scrape_job_service import ScrapeJobService
from backend.services.scrape_planner_service import ScrapePlannerService
from backend.services.team_identity_service import TeamIdentityService
from tests.test_fotmob_player_stats_service import raw_payload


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


def mapped_match(session, *, match_provider_status="AUTO_VERIFIED", with_match_provider=True):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Home", is_national_team=True)
    away = svc.upsert_canonical_team("Away", is_national_team=True)
    for team, prefix, fm in ((home, "h", "home-fm"), (away, "a", "away-fm")):
        svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        svc.upsert_provider_mapping(team.id, "fotmob", fm, team.canonical_name, status="MANUAL_APPROVED")
        svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    match = Match(
        id=1,
        home_team="Home",
        away_team="Away",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.flush()
    if with_match_provider:
        MatchIdentityService(session).upsert_match_provider_id(
            match_id=1,
            provider="fotmob",
            provider_match_id="fm-1",
            status=match_provider_status,
        )
    session.add_all([
        FotMobMatchLineupPlayer(
            match_id="1",
            fotmob_match_id="fm-1",
            canonical_team_id=home.id,
            fotmob_team_id="home-fm",
            fotmob_player_id="101",
            player_name="Home One",
            side="home",
            lineup_role="starter",
        ),
        FotMobMatchLineupPlayer(
            match_id="1",
            fotmob_match_id="fm-1",
            canonical_team_id=away.id,
            fotmob_team_id="away-fm",
            fotmob_player_id="201",
            player_name="Away Sub",
            side="away",
            lineup_role="substitute",
        ),
    ])
    session.commit()
    return match


def test_missing_fotmob_match_id_returns_mapping_required(session):
    match = mapped_match(session, with_match_provider=False)

    plan = ScrapePlannerService(session).build_match_player_stats_plan(match.id)

    assert plan["status"] == "MATCH_PROVIDER_MAPPING_REQUIRED"
    assert plan["missing"] == ["fotmob_match_id"]


def test_candidate_match_mapping_rejected(session):
    match = mapped_match(session, match_provider_status="CANDIDATE")

    plan = ScrapePlannerService(session).build_match_player_stats_plan(match.id)

    assert plan["status"] == "MATCH_PROVIDER_MAPPING_REQUIRED"


def test_manual_and_auto_verified_match_mapping_accepted(session):
    match = mapped_match(session, match_provider_status="AUTO_VERIFIED")
    planner = ScrapePlannerService(session)
    assert planner.build_match_player_stats_plan(match.id)["status"] == "READY"

    row = MatchIdentityService(session).get_match_provider_mapping(match.id, "fotmob", production_only=False)
    row.status = "MANUAL_APPROVED"
    session.commit()

    assert planner.build_match_player_stats_plan(match.id)["status"] == "READY"


def test_match_player_stats_executor_success(monkeypatch, session):
    match = mapped_match(session)
    monkeypatch.setattr(
        "backend.services.fotmob_player_stats_service.fetch_fotmob_match_player_stats",
        lambda *args, **kwargs: raw_payload(),
    )
    plan = ScrapePlannerService(session).build_match_player_stats_plan(match.id)
    job = ScrapeJobService(session).create_scrape_job(
        "MATCH_PLAYER_STATS", "match", match.id, "force_refresh", {"plan": plan}, total_items=len(plan["steps"])
    )

    execute_scrape_job(job.id)
    session.refresh(job)

    assert job.status == "SUCCESS"
    assert job.result_json["player_stats_rows_inserted"] == 2
    assert job.result_json["players_found"] == 2
    assert job.result_json["players_with_rating"] == 1


def test_match_all_data_includes_real_player_stats_step(monkeypatch, session):
    match = mapped_match(session)
    monkeypatch.setattr(
        "backend.services.scrape_executor_service.scrape_lineup_for_match",
        lambda *args, **kwargs: {
            "status": "SKIPPED_CACHE_HIT",
            "provider": "fotmob",
            "action": "scrape_lineup",
            "used_cache": True,
            "provider_fetch_attempted": False,
            "provider_fetch_success": False,
        },
    )
    monkeypatch.setattr(
        "backend.services.fotmob_player_stats_service.fetch_fotmob_match_player_stats",
        lambda *args, **kwargs: raw_payload(),
    )
    plan = ScrapePlannerService(session).build_match_all_data_plan(match.id)
    job = ScrapeJobService(session).create_scrape_job(
        "MATCH_ALL_DATA", "match", match.id, "force_refresh", {"plan": plan}, total_items=len(plan["steps"])
    )

    execute_scrape_job(job.id)
    session.refresh(job)

    player_items = [
        item for item in job.result_json["items"]
        if item.get("provider") == "fotmob" and item.get("action") == "scrape_player_stats"
    ]
    assert player_items
    assert player_items[0]["status"] == "SUCCESS"
    assert player_items[0]["status"] != "SKIPPED_NOT_IMPLEMENTED"
