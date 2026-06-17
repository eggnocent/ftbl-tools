from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, FotMobManagerProfile, FotMobMatchLineup, MatchManagerAssignment
from backend.services.fotmob_manager_profile_service import (
    extract_managers_from_fotmob_lineup,
    parse_fotmob_manager_profile,
    scrape_manager_context_for_match,
    upsert_fotmob_manager_profile,
    upsert_match_manager_assignment,
)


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


def add_lineups(session, *, with_ids=True):
    session.add_all([
        FotMobMatchLineup(
            match_id="10", fotmob_match_id="4667825", canonical_team_id=1, fotmob_team_id="eng",
            team_name="England", side="home", manager_name="Thomas Tuchel",
            fotmob_manager_id="179347" if with_ids else None,
            manager_profile_url="https://www.fotmob.com/players/179347/thomas-tuchel" if with_ids else None,
        ),
        FotMobMatchLineup(
            match_id="10", fotmob_match_id="4667825", canonical_team_id=2, fotmob_team_id="cro",
            team_name="Croatia", side="away", manager_name="Zlatko Dalic",
            fotmob_manager_id="123" if with_ids else None,
            manager_profile_url="https://www.fotmob.com/players/123/zlatko-dalic" if with_ids else None,
        ),
    ])
    session.commit()


def profile_raw():
    return {
        "id": "179347",
        "name": "Thomas Tuchel",
        "nationality": "Germany",
        "age": 52,
        "stats": {"matches": 20, "wins": 12, "draws": 4, "losses": 4, "preferred_formation": "4-2-3-1"},
    }


def test_extract_manager_from_lineup_and_store_assignments(session):
    add_lineups(session)
    managers = extract_managers_from_fotmob_lineup(session, "10")
    inserted, updated = upsert_match_manager_assignment(session, managers)
    session.commit()

    assert len(managers) == 2
    assert managers[0]["manager_name"]
    assert (inserted, updated) == (2, 0)
    assert session.query(MatchManagerAssignment).count() == 2


def test_parse_manager_profile_and_missing_metrics_null(session):
    parsed = parse_fotmob_manager_profile(profile_raw())
    minimal = parse_fotmob_manager_profile({"id": "1", "name": "No Stats"})

    assert parsed["manager_name"] == "Thomas Tuchel"
    assert parsed["matches_managed"] == 20
    assert float(parsed["win_rate"]) == 0.6
    assert minimal["matches_managed"] is None


def test_manager_profile_upsert_idempotent(session):
    parsed = parse_fotmob_manager_profile(profile_raw())
    row, inserted = upsert_fotmob_manager_profile(session, parsed)
    row_again, inserted_again = upsert_fotmob_manager_profile(session, {**parsed, "age": 53})
    session.commit()

    assert inserted is True
    assert inserted_again is False
    assert row.id == row_again.id
    assert session.query(FotMobManagerProfile).one().age == 53


def test_missing_manager_profile_id_does_not_fail_assignment(session):
    add_lineups(session, with_ids=False)

    result = scrape_manager_context_for_match(session, "10", "force_refresh")

    assert result["status"] == "PARTIAL_SUCCESS"
    assert result["manager_assignments_upserted"] == 2
    assert result["managers_with_profile_id"] == 0
