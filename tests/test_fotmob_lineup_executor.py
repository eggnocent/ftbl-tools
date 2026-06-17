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


def sample_raw():
    return {
        "lineups": {
            "home": {"formation": "4-3-3", "starting": [{"id": 101, "name": "Home One"}], "bench": []},
            "away": {"formation": "4-4-2", "starting": [{"id": 201, "name": "Away One"}], "bench": []},
        }
    }


def sample_player_stats_raw():
    return {
        "lineup": {
            "homeTeam": {"starters": [{"id": 101, "name": "Home One"}], "subs": []},
            "awayTeam": {"starters": [{"id": 201, "name": "Away One"}], "subs": []},
        },
        "playerStats": {
            "101": {
                "id": 101,
                "name": "Home One",
                "teamId": "hf",
                "stats": [{"stats": {
                    "FotMob rating": {"stat": {"value": 7.0}},
                    "Minutes played": {"stat": {"value": 90}},
                }}],
            },
            "201": {
                "id": 201,
                "name": "Away One",
                "teamId": "af",
                "stats": [{"stats": {
                    "FotMob rating": {"stat": {"value": 6.8}},
                    "Minutes played": {"stat": {"value": 90}},
                }}],
            },
        },
    }


def mapped_match(session, *, with_match_provider=True, match_provider_status="MANUAL_APPROVED", match_id=15711):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Argentina", is_national_team=True)
    away = svc.upsert_canonical_team("Brazil", is_national_team=True)
    for team, prefix in ((home, "h"), (away, "a")):
        svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        svc.upsert_provider_mapping(team.id, "fotmob", f"{prefix}f", team.canonical_name, status="MANUAL_APPROVED")
        svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    match = Match(
        id=match_id,
        home_team="Argentina",
        away_team="Brazil",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.flush()
    if with_match_provider:
        MatchIdentityService(session).upsert_match_provider_id(
            match_id=match.id,
            provider="fotmob",
            provider_match_id="4500001",
            provider_match_name="Argentina vs Brazil",
            status=match_provider_status,
        )
    session.commit()
    return match


def test_match_lineup_executor_success(monkeypatch, session):
    match = mapped_match(session)
    monkeypatch.setattr(
        "backend.services.fotmob_lineup_service.fetch_fotmob_match_lineup",
        lambda *args, **kwargs: sample_raw(),
    )
    plan = ScrapePlannerService(session).build_match_lineup_plan(match.id)
    job = ScrapeJobService(session).create_scrape_job(
        "MATCH_LINEUP", "match", match.id, "force_refresh", {"plan": plan}, total_items=1
    )

    result = execute_scrape_job(job.id)
    session.refresh(job)

    assert result["status"] == "SUCCESS"
    assert job.status == "SUCCESS"
    assert job.result_json["provider_fetch_success"] is True
    assert job.result_json["lineup_player_rows_inserted"] == 2
    assert session.query(FotMobMatchLineupPlayer).count() == 2


def test_match_lineup_executor_failed_on_missing_provider_mapping(session):
    match = mapped_match(session, with_match_provider=False)
    job = ScrapeJobService(session).create_scrape_job(
        "MATCH_LINEUP",
        "match",
        match.id,
        "force_refresh",
        {"plan": {"steps": [{"provider": "fotmob", "action": "scrape_lineup", "match_id": match.id}]}},
        total_items=1,
    )

    execute_scrape_job(job.id)
    session.refresh(job)

    assert job.status == "FAILED"
    assert job.failed_count == 1
    assert job.result_json["items"][0]["status"] == "MATCH_PROVIDER_MAPPING_REQUIRED"
    assert job.result_json["items"][0]["missing"] == ["fotmob_match_id"]


def test_match_all_data_runs_lineup_and_player_stats(monkeypatch, session):
    match = mapped_match(session)
    monkeypatch.setattr(
        "backend.services.fotmob_lineup_service.fetch_fotmob_match_lineup",
        lambda *args, **kwargs: sample_raw(),
    )
    monkeypatch.setattr(
        "backend.services.fotmob_player_stats_service.fetch_fotmob_match_player_stats",
        lambda *args, **kwargs: sample_player_stats_raw(),
    )
    plan = ScrapePlannerService(session).build_match_all_data_plan(match.id)
    job = ScrapeJobService(session).create_scrape_job(
        "MATCH_ALL_DATA", "match", match.id, "force_refresh", {"plan": plan}, total_items=len(plan["steps"])
    )

    execute_scrape_job(job.id)
    session.refresh(job)

    assert job.status == "PARTIAL_SUCCESS"
    player_stats_items = [
        item for item in job.result_json["items"]
        if item.get("provider") == "fotmob" and item.get("action") == "scrape_player_stats"
    ]
    assert player_stats_items[0]["status"] == "SUCCESS"
    assert job.result_json["lineup_player_rows_inserted"] == 2
    assert job.result_json["player_stats_rows_inserted"] == 2


def test_auto_verified_backfilled_match_can_create_lineup_job(session):
    match = mapped_match(session, match_provider_status="AUTO_VERIFIED", match_id=15712)

    plan = ScrapePlannerService(session).build_match_lineup_plan(match.id)
    job = ScrapeJobService(session).create_scrape_job(
        "MATCH_LINEUP", "match", match.id, "missing_only", {"plan": plan}, total_items=1
    )

    assert plan["status"] == "READY"
    assert plan["fotmob_match_id"] == "4500001"
    assert job.job_type == "MATCH_LINEUP"
    assert job.status == "QUEUED"
