from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services.match_identity_service import MatchIdentityService
from backend.services.team_identity_service import TeamIdentityService
from backend.tools.backfill_fotmob_match_ids import backfill_fotmob_match_ids


@pytest.fixture
def session(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        import backend.tools.backfill_fotmob_match_ids as backfill_mod
        monkeypatch.setattr(backfill_mod, "SessionLocal", lambda: db)
        yield db
    finally:
        db.close()


def _mapped_match(session, match_id=1):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Turkiye", is_national_team=True)
    away = svc.upsert_canonical_team("Romania", is_national_team=True)
    svc.upsert_provider_mapping(home.id, "fotmob", "6595", "Turkiye", status="MANUAL_APPROVED")
    svc.upsert_provider_mapping(away.id, "fotmob", "9730", "Romania", status="MANUAL_APPROVED")
    match = Match(
        id=match_id,
        home_team="Turkiye",
        away_team="Romania",
        league="UEFA WC Qualifiers",
        match_date=datetime(2026, 3, 27, 0, 0),
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.commit()
    return match


def _mock_discovery(monkeypatch, candidates):
    monkeypatch.setattr(
        MatchIdentityService,
        "discover_fotmob_match_candidates",
        lambda self, match, home_id, away_id: candidates,
    )


def test_dry_run_backfill_does_not_write_db(monkeypatch, session):
    _mapped_match(session)
    _mock_discovery(monkeypatch, [{
        "provider_match_id": "5067289",
        "match_date": "2026-03-26T17:00:00Z",
        "league": "World Cup Qualification UEFA 2nd Round",
        "home_fotmob_team_id": "6595",
        "away_fotmob_team_id": "9730",
        "home_name": "Turkiye",
        "away_name": "Romania",
        "source": "fotmob_search",
    }])

    summary = backfill_fotmob_match_ids(db=session, international_only=True, limit=10, dry_run=True)

    assert summary["auto_verified_inserted_updated"] == 0
    assert MatchIdentityService(session).resolve_match_provider_id(1, "fotmob") is None


def test_missing_only_does_not_overwrite_existing_valid_mapping(monkeypatch, session):
    match = _mapped_match(session)
    svc = MatchIdentityService(session)
    svc.upsert_match_provider_id(
        match_id=match.id,
        provider="fotmob",
        provider_match_id="manual-id",
        status="MANUAL_APPROVED",
        confidence=1.0,
    )
    session.commit()
    _mock_discovery(monkeypatch, [{
        "provider_match_id": "5067289",
        "match_date": "2026-03-26T17:00:00Z",
        "home_fotmob_team_id": "6595",
        "away_fotmob_team_id": "9730",
        "home_name": "Turkiye",
        "away_name": "Romania",
        "source": "fotmob_search",
    }])

    summary = backfill_fotmob_match_ids(db=session, international_only=True, mode="missing_only", limit=10)

    assert summary["scanned_matches"] == 0
    assert svc.resolve_match_provider_id(match.id, "fotmob") == "manual-id"


def test_backfill_writes_auto_verified_mapping(monkeypatch, session):
    _mapped_match(session)
    _mock_discovery(monkeypatch, [{
        "provider_match_id": "5067289",
        "match_date": "2026-03-26T17:00:00Z",
        "league": "World Cup Qualification UEFA 2nd Round",
        "home_fotmob_team_id": "6595",
        "away_fotmob_team_id": "9730",
        "home_name": "Turkiye",
        "away_name": "Romania",
        "source": "fotmob_search",
    }])

    summary = backfill_fotmob_match_ids(db=session, international_only=True, limit=10)

    assert summary["auto_verified_inserted_updated"] == 1
    assert MatchIdentityService(session).resolve_match_provider_id(1, "fotmob") == "5067289"
