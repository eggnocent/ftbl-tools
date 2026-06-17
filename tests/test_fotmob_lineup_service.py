from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    FotMobMatchLineupPlayer,
    FotMobMatchLineupRaw,
    Match,
)
from backend.services.fotmob_lineup_service import (
    duplicate_lineup_players,
    parse_fotmob_lineup,
    scrape_lineup_for_match,
    upsert_fotmob_lineup_raw,
    upsert_fotmob_lineup_players,
)
from backend.services.match_identity_service import MatchIdentityService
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


def sample_raw():
    return {
        "lineups": {
            "home": {
                "formation": "4-3-3",
                "starting": [
                    {"id": 101, "name": "Home One", "shirtNumber": 1, "role": "GK", "rating": 7.1},
                    {"id": 102, "name": "Home Two", "shirtNumber": 2, "role": "DF"},
                ],
                "bench": [{"id": 103, "name": "Home Sub", "shirtNumber": 12, "role": "MF"}],
            },
            "away": {
                "formation": "4-4-2",
                "starting": [{"player_id": 201, "name": "Away One", "number": 9, "position": "FW"}],
                "bench": [{"player_id": 202, "name": "Away Sub", "number": 20, "position": "MF"}],
            },
        }
    }


def mapped_match(session):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Argentina", is_national_team=True)
    away = svc.upsert_canonical_team("Brazil", is_national_team=True)
    for team, prefix in ((home, "h"), (away, "a")):
        svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        svc.upsert_provider_mapping(team.id, "fotmob", f"{prefix}f", team.canonical_name, status="MANUAL_APPROVED")
        svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    match = Match(
        id=15711,
        home_team="Argentina",
        away_team="Brazil",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.flush()
    MatchIdentityService(session).upsert_match_provider_id(
        match_id=match.id,
        provider="fotmob",
        provider_match_id="4500001",
        provider_match_name="Argentina vs Brazil",
        status="MANUAL_APPROVED",
    )
    session.commit()
    return match


def test_parser_extracts_home_away_starters_substitutes_and_player_ids(session):
    match = mapped_match(session)
    context = {
        "match_id": str(match.id),
        "fotmob_match_id": "4500001",
        "home": {"canonical_team_id": match.home_canonical_team_id, "fotmob_team_id": "hf", "team_name": "Argentina"},
        "away": {"canonical_team_id": match.away_canonical_team_id, "fotmob_team_id": "af", "team_name": "Brazil"},
    }

    parsed = parse_fotmob_lineup(sample_raw(), context)

    assert [team["side"] for team in parsed.teams] == ["home", "away"]
    assert len([p for p in parsed.players if p["lineup_role"] == "starter"]) == 3
    assert len([p for p in parsed.players if p["lineup_role"] == "substitute"]) == 2
    assert {p["fotmob_player_id"] for p in parsed.players} == {"101", "102", "103", "201", "202"}


def test_upsert_raw_and_lineup_players_are_idempotent(session):
    _, inserted = upsert_fotmob_lineup_raw(session, "15711", "4500001", sample_raw())
    _, inserted_again = upsert_fotmob_lineup_raw(session, "15711", "4500001", sample_raw())
    players = [{
        "match_id": "15711",
        "fotmob_match_id": "4500001",
        "canonical_team_id": 1,
        "fotmob_team_id": "hf",
        "fotmob_player_id": "101",
        "player_name": "Home One",
        "side": "home",
        "lineup_role": "starter",
    }]
    first = upsert_fotmob_lineup_players(session, players)
    second = upsert_fotmob_lineup_players(session, [{**players[0], "player_name": "Home One Updated"}])
    session.commit()

    assert inserted is True
    assert inserted_again is False
    assert first == (1, 0)
    assert second == (0, 1)
    assert session.query(FotMobMatchLineupPlayer).count() == 1
    assert duplicate_lineup_players(session, "15711") == 0


def test_missing_only_cache_hit_skips_fetch(monkeypatch, session):
    match = mapped_match(session)
    upsert_fotmob_lineup_raw(session, match.id, "4500001", sample_raw())
    upsert_fotmob_lineup_players(session, [{
        "match_id": str(match.id),
        "fotmob_match_id": "4500001",
        "canonical_team_id": match.home_canonical_team_id,
        "fotmob_team_id": "hf",
        "fotmob_player_id": "101",
        "player_name": "Home One",
        "side": "home",
        "lineup_role": "starter",
    }])
    session.commit()
    monkeypatch.setattr(
        "backend.services.fotmob_lineup_service.fetch_fotmob_match_lineup",
        lambda *args, **kwargs: pytest.fail("provider fetch should not run on cache hit"),
    )

    result = scrape_lineup_for_match(session, match.id, "missing_only")

    assert result["status"] == "SKIPPED_CACHE_HIT"
    assert result["used_cache"] is True
    assert result["provider_fetch_attempted"] is False


def test_force_refresh_updates_raw_scraped_at(monkeypatch, session):
    match = mapped_match(session)
    raw, _ = upsert_fotmob_lineup_raw(session, match.id, "4500001", sample_raw())
    old_time = datetime.utcnow() - timedelta(days=1)
    raw.scraped_at = old_time
    session.commit()
    monkeypatch.setattr(
        "backend.services.fotmob_lineup_service.fetch_fotmob_match_lineup",
        lambda *args, **kwargs: sample_raw(),
    )

    result = scrape_lineup_for_match(session, match.id, "force_refresh")
    row = session.query(FotMobMatchLineupRaw).one()

    assert result["status"] == "SUCCESS"
    assert result["provider_fetch_attempted"] is True
    assert result["provider_fetch_success"] is True
    assert result["raw_rows_updated"] == 1
    assert row.scraped_at > old_time
