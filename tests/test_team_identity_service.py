from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services.team_identity_service import TeamIdentityService
from backend.scraper.team_alias import search_terms, team_fuzzy
from backend.scraper.espn import TIER_A_LEAGUES, TIER_B_LEAGUES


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


def test_provider_id_exact_match_resolves_to_canonical(session):
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("United States", country="United States", is_national_team=True)
    svc.upsert_provider_mapping(team.id, "espn", "660", "United States", status="AUTO_VERIFIED")
    session.commit()

    assert svc.resolve_team_by_provider("espn", "660") == team.id


def test_alias_exact_match_resolves_single_canonical(session):
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("United States", country="United States", is_national_team=True)
    svc.upsert_alias(team.id, "USA")
    session.commit()

    result = svc.resolve_team_by_name("fotmob", "USA", is_national_team=True)

    assert len(result) == 1
    assert result[0].canonical_team_id == team.id
    assert result[0].status == "AUTO_VERIFIED"


def test_fuzzy_match_is_candidate_only(session):
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("Manchester United")
    session.commit()

    result = svc.resolve_team_by_name("espn", "Manchester Untied")

    assert result
    assert result[0].canonical_team_id == team.id
    assert result[0].status == "CANDIDATE"


def test_united_states_and_usa_resolve_same_canonical(session):
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("United States", country="United States", is_national_team=True)
    for alias in ("United States", "USA", "USMNT"):
        svc.upsert_alias(team.id, alias)
    session.commit()

    assert svc.resolve_team_by_name("espn", "United States", is_national_team=True)[0].canonical_team_id == team.id
    assert svc.resolve_team_by_name("fotmob", "USA", is_national_team=True)[0].canonical_team_id == team.id


def test_south_korea_and_korea_republic_resolve_same_canonical(session):
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("South Korea", country="South Korea", is_national_team=True)
    for alias in ("South Korea", "Korea Republic", "Republic of Korea"):
        svc.upsert_alias(team.id, alias)
    session.commit()

    assert svc.resolve_team_by_name("espn", "South Korea", is_national_team=True)[0].canonical_team_id == team.id
    assert svc.resolve_team_by_name("whoscored", "Korea Republic", is_national_team=True)[0].canonical_team_id == team.id


def test_duplicate_provider_id_is_rejected(session):
    svc = TeamIdentityService(session)
    a = svc.upsert_canonical_team("Team A")
    b = svc.upsert_canonical_team("Team B")
    svc.upsert_provider_mapping(a.id, "fotmob", "123", "Team A", status="AUTO_VERIFIED")

    with pytest.raises(ValueError):
        svc.upsert_provider_mapping(b.id, "fotmob", "123", "Team B", status="AUTO_VERIFIED")


def test_candidate_not_used_for_production_dependency(session):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Home")
    away = svc.upsert_canonical_team("Away")
    svc.upsert_provider_mapping(home.id, "espn", "h1", "Home", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(home.id, "fotmob", "fh1", "Home", status="CANDIDATE")
    svc.upsert_provider_mapping(home.id, "whoscored", "wh1", "Home", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(away.id, "espn", "a1", "Away", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(away.id, "fotmob", "fa1", "Away", status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(away.id, "whoscored", "wa1", "Away", status="AUTO_VERIFIED")
    match = Match(
        home_team="Home",
        away_team="Away",
        league="Test League",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.commit()

    deps = svc.prepare_match_scrape_dependencies(match.id)

    assert deps["status"] == "TEAM_MAPPING_REQUIRED"
    assert "home.fotmob_team_id" in deps["missing"]


def test_manual_approved_used_for_production_dependency(session):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Home")
    away = svc.upsert_canonical_team("Away")
    for team, prefix in ((home, "h"), (away, "a")):
        svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        svc.upsert_provider_mapping(team.id, "fotmob", f"{prefix}f", team.canonical_name, status="MANUAL_APPROVED")
        svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    match = Match(
        home_team="Home",
        away_team="Away",
        league="Test League",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.commit()

    deps = svc.prepare_match_scrape_dependencies(match.id)

    assert deps["status"] == "READY"
    assert deps["home"]["fotmob_team_id"] == "hf"


def test_merged_canonical_is_excluded_from_future_name_resolution(session):
    svc = TeamIdentityService(session)
    active = svc.upsert_canonical_team("Vejle Boldklub")
    svc.upsert_alias(active.id, "Vejle", provider="espn", source="identity_merge")
    merged = svc.upsert_canonical_team("Vejle")
    merged.status = "MERGED"
    session.commit()

    result = TeamIdentityService(session).resolve_team_by_name("espn", "Vejle")

    assert len(result) == 1
    assert result[0].canonical_team_id == active.id


def test_danish_odense_alias_matches_fotmob_abbreviation():
    assert team_fuzzy("Odense Boldklub", "OB") >= 0.92


@pytest.mark.parametrize(
    ("canonical", "provider"),
    [
        ("F.C. København", "FC Copenhagen"),
        ("FC Nordsjælland", "Nordsjaelland"),
        ("FC Midtjylland", "Midtjylland"),
        ("Sønderjyske Fodbold", "Sonderjyske"),
        ("Lyngby Boldklub", "Lyngby"),
        ("Vejle Boldklub", "Vejle"),
        ("AaB", "Aalborg BK"),
    ],
)
def test_danish_superliga_provider_spellings_match(canonical, provider):
    assert team_fuzzy(canonical, provider, "Danish Superliga") >= 0.92


def test_danish_aliases_are_scoped_and_search_terms_include_provider_name():
    assert team_fuzzy("F.C. København", "FC Copenhagen", "Premier League") < 0.92
    terms = search_terms("FC Nordsjælland", "Viborg FF", "Danish Superliga")
    assert "nordsjaelland viborg" in terms


def test_team_fuzzy_handles_diacritics_without_league_alias():
    assert team_fuzzy("Sønderjyske", "Sonderjyske") >= 0.92


def test_tier_b_registry_has_the_29_verified_sofascore_leagues():
    assert len(TIER_B_LEAGUES) == 29
    assert len(set(TIER_B_LEAGUES)) == 29
    assert {"Super League", "SuperLiga", "J1 League", "J2 League"} <= set(TIER_B_LEAGUES)
    assert {"A-League Men", "La Liga 2", "ISL", "Liga 1"}.isdisjoint(TIER_B_LEAGUES)


def test_tier_a_registry_has_all_17_leagues():
    assert len(TIER_A_LEAGUES) == 17
    assert len(set(TIER_A_LEAGUES)) == 17


@pytest.mark.parametrize("league", TIER_B_LEAGUES)
def test_tier_b_provider_club_marker_normalization_is_scoped(league):
    assert team_fuzzy("FC Example", "Example", league) >= 0.92


@pytest.mark.parametrize("league", TIER_A_LEAGUES)
def test_tier_a_provider_club_marker_normalization(league):
    assert team_fuzzy("FC Example", "Example", league) >= 0.92
