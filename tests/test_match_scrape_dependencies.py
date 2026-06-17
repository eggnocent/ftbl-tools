from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services.team_identity_service import TeamIdentityService
from backend.tools.audit_match_scrape_dependencies import build_audit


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

