from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, TeamProviderId, WhoScoredStage, WhoScoredTeamStatsCanonical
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


def _stage(session, key="uefa.wc_qualifiers", stage_id="22001"):
    row = WhoScoredStage(
        provider="whoscored",
        league_key_internal=key,
        season_id="2026",
        stage_id=stage_id,
        stage_name="Qualifiers",
        region_id=252,
        tournament_id=1,
        competition_type="international",
        status="OK",
        scan_status="OK",
    )
    session.add(row)
    session.commit()
    return row


def _mapped_match(
    session,
    *,
    fotmob_status="MANUAL_APPROVED",
    include_fotmob=True,
    include_whoscored=True,
    include_match_provider=True,
):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Argentina", is_national_team=True)
    away = svc.upsert_canonical_team("Brazil", is_national_team=True)
    for team, prefix in ((home, "h"), (away, "a")):
        svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        if include_fotmob:
            svc.upsert_provider_mapping(team.id, "fotmob", f"{prefix}f", team.canonical_name, status=fotmob_status)
        if include_whoscored:
            svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    match = Match(
        home_team="Argentina",
        away_team="Brazil",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.commit()
    if include_match_provider:
        MatchIdentityService(session).upsert_match_provider_id(
            match_id=match.id,
            provider="fotmob",
            provider_match_id=f"fm-{match.id}",
            provider_match_name="Argentina vs Brazil",
            status="MANUAL_APPROVED",
        )
    session.commit()
    return match


def test_team_stats_scope_plan_for_continent(session):
    _stage(session)

    plan = ScrapePlannerService(session).build_team_stats_scope_plan("continent", "europe", "missing_only")

    assert plan["status"] == "READY"
    assert plan["estimated_items"] == 1
    assert plan["steps"][0]["provider"] == "whoscored"
    assert plan["steps"][0]["stage_id"] == "22001"


def test_missing_only_cached_stage_is_planned_as_cache_hit(session):
    _stage(session)
    session.add(WhoScoredTeamStatsCanonical(
        provider="whoscored",
        cache_key="stage:22001:team:333:Overall",
        league_key_internal="uefa.wc_qualifiers",
        season_id="2026",
        stage_id="22001",
        scope="Overall",
        team_id=333,
        team_name="Turkey",
    ))
    session.commit()

    plan = ScrapePlannerService(session).build_team_stats_scope_plan("competition", "22001", "missing_only")

    assert plan["estimated_items"] == 1
    assert plan["steps"][0]["execution_status"] == "SKIPPED_CACHE_HIT"


def test_match_lineup_returns_mapping_required_when_missing(session):
    match = _mapped_match(session, include_fotmob=False, include_match_provider=False)

    plan = ScrapePlannerService(session).build_match_lineup_plan(match.id)

    assert plan["status"] == "TEAM_MAPPING_REQUIRED"
    assert "home.fotmob_team_id" in plan["missing"]


def test_match_lineup_creates_ready_plan_when_mapping_ready(session):
    match = _mapped_match(session)

    plan = ScrapePlannerService(session).build_match_lineup_plan(match.id)

    assert plan["status"] == "READY"
    assert plan["steps"][0]["provider"] == "fotmob"
    assert plan["steps"][0]["action"] == "scrape_lineup"
    assert plan["fotmob_match_id"] == f"fm-{match.id}"


def test_match_lineup_requires_fotmob_match_id(monkeypatch, session):
    match = _mapped_match(session, include_match_provider=False)
    monkeypatch.setattr(MatchIdentityService, "discover_fotmob_match_candidates", lambda *args: [])

    plan = ScrapePlannerService(session).build_match_lineup_plan(match.id)

    assert plan["status"] == "MATCH_PROVIDER_MAPPING_REQUIRED"
    assert plan["missing"] == ["fotmob_match_id"]


def test_match_lineup_rejects_candidate_fotmob_match_id(monkeypatch, session):
    match = _mapped_match(session, include_match_provider=False)
    MatchIdentityService(session).upsert_match_provider_id(
        match_id=match.id,
        provider="fotmob",
        provider_match_id="candidate-match",
        provider_match_name="Argentina vs Brazil",
        status="CANDIDATE",
    )
    session.commit()
    monkeypatch.setattr(MatchIdentityService, "discover_fotmob_match_candidates", lambda *args: [])

    plan = ScrapePlannerService(session).build_match_lineup_plan(match.id)

    assert plan["status"] == "MATCH_PROVIDER_MAPPING_REQUIRED"
    assert plan["missing"] == ["fotmob_match_id"]


def test_candidate_mapping_rejected_by_match_planner(session):
    match = _mapped_match(session, fotmob_status="CANDIDATE", include_match_provider=False)

    plan = ScrapePlannerService(session).build_match_lineup_plan(match.id)

    assert plan["status"] == "TEAM_MAPPING_REQUIRED"
    assert "home.fotmob_team_id" in plan["missing"]


def test_team_scope_requires_verified_whoscored_mapping(session):
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("Argentina", is_national_team=True)
    svc.upsert_provider_mapping(team.id, "whoscored", "333", "Argentina", status="CANDIDATE")
    session.commit()

    plan = ScrapePlannerService(session).build_team_stats_scope_plan("team", str(team.id), "missing_only")

    assert plan["status"] == "TEAM_MAPPING_REQUIRED"
    assert plan["missing"] == ["team.whoscored_team_id"]
