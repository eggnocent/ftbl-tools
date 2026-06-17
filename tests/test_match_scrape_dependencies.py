from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services.match_identity_service import MatchIdentityService
from backend.services.team_identity_service import TeamIdentityService
from backend.tools.audit_match_scrape_dependencies import (
    build_audit,
    build_missing_impact_report,
    build_missing_provider_impact,
    build_match_provider_audit,
)


@pytest.fixture
def session(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        import backend.tools.audit_match_scrape_dependencies as audit_mod
        monkeypatch.setattr(audit_mod, "SessionLocal", lambda: db)
        yield db
    finally:
        db.close()


def _team(svc, name, prefix, fotmob_status="MANUAL_APPROVED"):
    team = svc.upsert_canonical_team(name, is_national_team=True)
    svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", name, status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(team.id, "fotmob", f"{prefix}f", name, status=fotmob_status)
    svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", name, status="AUTO_VERIFIED")
    return team


def test_international_match_ready_when_all_verified(session):
    svc = TeamIdentityService(session)
    home = _team(svc, "Argentina", "h")
    away = _team(svc, "Brazil", "a")
    session.add(Match(
        home_team="Argentina",
        away_team="Brazil",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    ))
    session.commit()

    out = build_audit(international_only=True)

    assert "international matches total: 1" in out
    assert "READY: 1" in out
    assert "TEAM_MAPPING_REQUIRED: 0" in out


def test_match_without_fotmob_id_requires_mapping(session):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Argentina", is_national_team=True)
    away = _team(svc, "Brazil", "a")
    svc.upsert_provider_mapping(home.id, "espn", "he", "Argentina", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(home.id, "whoscored", "hw", "Argentina", status="AUTO_VERIFIED")
    session.add(Match(
        home_team="Argentina",
        away_team="Brazil",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    ))
    session.commit()

    out = build_audit(international_only=True)

    assert "READY: 0" in out
    assert "TEAM_MAPPING_REQUIRED: 1" in out
    assert "missing FotMob provider: 1" in out


def test_match_without_whoscored_id_requires_mapping(session):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Argentina", is_national_team=True)
    away = _team(svc, "Brazil", "a")
    svc.upsert_provider_mapping(home.id, "espn", "he", "Argentina", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(home.id, "fotmob", "hf", "Argentina", status="MANUAL_APPROVED")
    session.add(Match(
        home_team="Argentina",
        away_team="Brazil",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    ))
    session.commit()

    out = build_audit(international_only=True)

    assert "READY: 0" in out
    assert "TEAM_MAPPING_REQUIRED: 1" in out
    assert "missing WhoScored provider: 1" in out


def test_candidate_fotmob_mapping_is_rejected(session):
    svc = TeamIdentityService(session)
    home = _team(svc, "Argentina", "h", fotmob_status="CANDIDATE")
    away = _team(svc, "Brazil", "a")
    session.add(Match(
        home_team="Argentina",
        away_team="Brazil",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    ))
    session.commit()

    out = build_audit(international_only=True)

    assert "READY: 0" in out
    assert "candidate-only rejected: 1" in out


def test_rank_by_impact_returns_highest_missing_team_first(session):
    svc = TeamIdentityService(session)
    albania = svc.upsert_canonical_team("Albania", is_national_team=True)
    bolivia = svc.upsert_canonical_team("Bolivia", is_national_team=True)
    for team, prefix in ((albania, "al"), (bolivia, "bo")):
        svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    session.add_all([
        Match(home_team="Albania", away_team="X", league="FIFA Friendlies", home_canonical_team_id=albania.id),
        Match(home_team="Albania", away_team="Y", league="FIFA Friendlies", home_canonical_team_id=albania.id),
        Match(home_team="Bolivia", away_team="Z", league="FIFA Friendlies", home_canonical_team_id=bolivia.id),
    ])
    session.commit()

    out = build_missing_provider_impact(provider="fotmob", international_only=True, top=2)
    rows = out.splitlines()

    assert rows[1].startswith(f"{albania.id} | Albania | 2")
    assert rows[2].startswith(f"{bolivia.id} | Bolivia | 1")


def test_combined_missing_report_ranks_by_impact(session):
    svc = TeamIdentityService(session)
    albania = svc.upsert_canonical_team("Albania", is_national_team=True)
    bolivia = svc.upsert_canonical_team("Bolivia", is_national_team=True)
    for team, prefix in ((albania, "al"), (bolivia, "bo")):
        svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    session.add_all([
        Match(home_team="Albania", away_team="X", league="FIFA Friendlies", home_canonical_team_id=albania.id),
        Match(home_team="Albania", away_team="Y", league="FIFA Friendlies", home_canonical_team_id=albania.id),
        Match(home_team="Bolivia", away_team="Z", league="FIFA Friendlies", home_canonical_team_id=bolivia.id),
    ])
    session.commit()

    out = build_missing_impact_report(international_only=True, top=2)
    rows = out.splitlines()

    assert rows[0] == (
        "team | missing_match_count | missing_provider | has_espn | "
        "has_fotmob | has_whoscored | sample_matches"
    )
    assert rows[1].startswith("Albania | 2 | fotmob | True | False | True")


def test_match_provider_audit_distinguishes_team_and_match_mapping(session):
    svc = TeamIdentityService(session)
    home = _team(svc, "Argentina", "h")
    away = _team(svc, "Brazil", "a")
    session.add_all([
        Match(
            id=1,
            home_team="Argentina",
            away_team="Brazil",
            league="FIFA World Cup",
            home_canonical_team_id=home.id,
            away_canonical_team_id=away.id,
        ),
        Match(
            id=2,
            home_team="Argentina",
            away_team="No Mapping",
            league="FIFA World Cup",
            home_canonical_team_id=home.id,
        ),
    ])
    session.commit()
    MatchIdentityService(session).upsert_match_provider_id(
        match_id=1,
        provider="fotmob",
        provider_match_id="fm-1",
        status="AUTO_VERIFIED",
    )
    session.commit()

    out = build_match_provider_audit(international_only=True, top=10, discover_candidates=False)

    assert "team-mapping READY: 1" in out
    assert "fotmob_match_id mapped: 1" in out
    assert "MATCH_LINEUP READY: 1" in out
    assert "TEAM_MAPPING_REQUIRED: 1" in out
