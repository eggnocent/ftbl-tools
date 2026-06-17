from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services.match_identity_service import MatchIdentityService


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


def test_fotmob_match_provider_exact_mapping_resolves(session):
    session.add(Match(id=15711, home_team="A", away_team="B", league="World Cup"))
    svc = MatchIdentityService(session)
    svc.upsert_match_provider_id(
        match_id=15711,
        provider="fotmob",
        provider_match_id="4500001",
        status="MANUAL_APPROVED",
    )
    session.commit()

    assert svc.resolve_match_provider_id("15711", "fotmob") == "4500001"


def test_candidate_fotmob_match_mapping_rejected(session):
    session.add(Match(id=15711, home_team="A", away_team="B", league="World Cup"))
    svc = MatchIdentityService(session)
    svc.upsert_match_provider_id(
        match_id=15711,
        provider="fotmob",
        provider_match_id="4500001",
        status="CANDIDATE",
    )
    session.commit()

    assert svc.resolve_match_provider_id("15711", "fotmob") is None
    assert svc.resolve_match_provider_id("15711", "fotmob", production_only=False) == "4500001"


def test_manual_approved_fotmob_match_mapping_accepted(session):
    svc = MatchIdentityService(session)
    svc.upsert_match_provider_id(
        match_id=15711,
        provider="fotmob",
        provider_match_id="4500001",
        status="MANUAL_APPROVED",
    )
    session.commit()

    assert svc.resolve_match_provider_id(15711, "fotmob") == "4500001"


def test_auto_verified_fotmob_match_mapping_accepted(session):
    svc = MatchIdentityService(session)
    svc.upsert_match_provider_id(
        match_id=15711,
        provider="fotmob",
        provider_match_id="4500002",
        status="AUTO_VERIFIED",
    )
    session.commit()

    assert svc.resolve_match_provider_id(15711, "fotmob") == "4500002"


def test_deterministic_candidate_becomes_auto_verified(session):
    match = Match(
        id=1,
        home_team="Turkiye",
        away_team="Romania",
        league="UEFA WC Qualifiers",
        match_date=datetime(2026, 3, 27, 0, 0),
    )
    svc = MatchIdentityService(session)

    scored = svc.score_fotmob_match_candidate(
        match,
        {
            "provider_match_id": "5067289",
            "match_date": "2026-03-26T17:00:00Z",
            "league": "World Cup Qualification UEFA 2nd Round",
            "home_fotmob_team_id": "6595",
            "away_fotmob_team_id": "9730",
            "home_name": "Turkiye",
            "away_name": "Romania",
        },
        "6595",
        "9730",
    )

    assert scored["status"] == "AUTO_VERIFIED"
    assert scored["confidence"] >= 0.98


def test_ambiguous_candidate_remains_candidate(monkeypatch, session):
    match = Match(
        id=1,
        home_team="Argentina",
        away_team="Brazil",
        league="World Cup Qualification CONMEBOL",
        match_date=datetime(2025, 3, 26, 7, 0),
        home_canonical_team_id=1,
        away_canonical_team_id=2,
    )
    session.add(match)
    session.commit()
    svc = MatchIdentityService(session)
    monkeypatch.setattr(svc, "_team_provider_id", lambda cid, provider: "6706" if cid == 1 else "8256")
    monkeypatch.setattr(
        svc,
        "discover_fotmob_match_candidates",
        lambda *_args: [
            {
                "provider_match_id": "a",
                "match_date": "2025-03-26T00:00:00Z",
                "home_fotmob_team_id": "6706",
                "away_fotmob_team_id": "8256",
                "home_name": "Argentina",
                "away_name": "Brazil",
            },
            {
                "provider_match_id": "b",
                "match_date": "2025-03-26T00:00:00Z",
                "home_fotmob_team_id": "6706",
                "away_fotmob_team_id": "8256",
                "home_name": "Argentina",
                "away_name": "Brazil",
            },
        ],
    )

    best = svc.best_fotmob_match_candidate(1)

    assert best["status"] == "CANDIDATE"
    assert best["reason"] == "AMBIGUOUS_MULTIPLE_BEST_CANDIDATES"


def test_reversed_home_away_becomes_candidate(session):
    match = Match(
        id=1,
        home_team="Argentina",
        away_team="Brazil",
        league="World Cup Qualification CONMEBOL",
        match_date=datetime(2025, 3, 26, 7, 0),
    )
    svc = MatchIdentityService(session)

    scored = svc.score_fotmob_match_candidate(
        match,
        {
            "provider_match_id": "4196538",
            "match_date": "2025-03-26T00:00:00Z",
            "home_fotmob_team_id": "8256",
            "away_fotmob_team_id": "6706",
            "home_name": "Brazil",
            "away_name": "Argentina",
        },
        "6706",
        "8256",
    )

    assert scored["status"] == "CANDIDATE"
    assert scored["reason"] == "HOME_AWAY_REVERSED_NEEDS_REVIEW"
