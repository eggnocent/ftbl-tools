from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base
from backend.services.fifa_ranking_service import resolve_fifa_ranking_team_to_canonical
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


def test_exact_fotmob_provider_id_maps_to_canonical(session):
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("Argentina", is_national_team=True)
    svc.upsert_provider_mapping(team.id, "fotmob", "6706", "Argentina", status="AUTO_VERIFIED")
    session.commit()

    result = resolve_fifa_ranking_team_to_canonical({"team_name": "Argentina", "fotmob_team_id": "6706"}, session)

    assert result["canonical_team_id"] == team.id
    assert result["mapping_status"] == "MAPPED"
    assert result["mapping_reason"] == "fotmob_provider_id_verified"


def test_alias_exact_maps_to_canonical(session):
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("Czechia", is_national_team=True)
    svc.upsert_alias(team.id, "Czech Republic")
    session.commit()

    result = resolve_fifa_ranking_team_to_canonical({"team_name": "Czech Republic"}, session)

    assert result["canonical_team_id"] == team.id
    assert result["mapping_status"] == "MAPPED"


def test_usa_maps_to_united_states(session):
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("United States", is_national_team=True)
    session.commit()

    result = resolve_fifa_ranking_team_to_canonical({"team_name": "USA"}, session)

    assert result["canonical_team_id"] == team.id
    assert result["mapping_status"] == "MAPPED"


def test_south_korea_maps_to_korea_republic(session):
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("Korea Republic", is_national_team=True)
    session.commit()

    result = resolve_fifa_ranking_team_to_canonical({"team_name": "South Korea"}, session)

    assert result["canonical_team_id"] == team.id
    assert result["mapping_status"] == "MAPPED"


def test_fuzzy_only_becomes_candidate(session):
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("England", is_national_team=True)
    session.commit()

    result = resolve_fifa_ranking_team_to_canonical({"team_name": "Englend"}, session)

    assert result["canonical_team_id"] == team.id
    assert result["mapping_status"] == "CANDIDATE"
    assert result["mapping_reason"] == "fuzzy_name_candidate"


def test_ambiguous_alias_becomes_ambiguous(session):
    svc = TeamIdentityService(session)
    first = svc.upsert_canonical_team("Example A", country="A", is_national_team=True)
    second = svc.upsert_canonical_team("Example B", country="B", is_national_team=True)
    svc.upsert_alias(first.id, "Example")
    svc.upsert_alias(second.id, "Example")
    session.commit()

    result = resolve_fifa_ranking_team_to_canonical({"team_name": "Example"}, session)

    assert result["canonical_team_id"] is None
    assert result["mapping_status"] == "AMBIGUOUS"


def test_unmapped_team_stays_unmapped(session):
    result = resolve_fifa_ranking_team_to_canonical({"team_name": "No Such Team"}, session)

    assert result["canonical_team_id"] is None
    assert result["mapping_status"] == "UNMAPPED"
