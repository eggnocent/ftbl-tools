from __future__ import annotations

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
