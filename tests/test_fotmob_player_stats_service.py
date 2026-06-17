from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    FotMobMatchLineupPlayer,
    FotMobMatchPlayerStats,
    Match,
)
from backend.services.fotmob_player_stats_service import (
    duplicate_player_stats,
    parse_fotmob_player_stats,
    scrape_player_stats_for_match,
    upsert_fotmob_match_player_stats,
    upsert_fotmob_player_stats_raw,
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


def raw_payload():
    return {
        "fotmob_match_id": "fm-1",
        "lineup": {
            "homeTeam": {
                "id": "home-fm",
                "starters": [{"id": 101, "name": "Home One", "positionId": 11}],
                "subs": [],
            },
            "awayTeam": {
                "id": "away-fm",
                "starters": [],
                "subs": [{"id": 201, "name": "Away Sub", "usualPlayingPositionId": 3}],
            },
        },
        "playerStats": {
            "101": {
                "id": 101,
                "name": "Home One",
                "teamId": "home-fm",
                "stats": [
                    {"stats": {
                        "FotMob rating": {"stat": {"value": 7.2}},
                        "Minutes played": {"stat": {"value": 90}},
                        "Goals": {"stat": {"value": 1}},
                        "Expected goals (xG)": {"stat": {"value": 0.45}},
                        "Accurate passes": {"stat": {"value": 30, "total": 36}},
                        "Mystery metric": {"stat": {"value": 99}},
                    }}
                ],
                "shotmap": [],
            },
            "201": {
                "id": 201,
                "name": "Away Sub",
                "teamId": "away-fm",
                "stats": [{"stats": {"Minutes played": {"stat": {"value": 10}}}}],
                "shotmap": [],
            },
        },
    }


def context():
    return {
        "match_id": "1",
        "fotmob_match_id": "fm-1",
        "home": {"canonical_team_id": 1, "fotmob_team_id": "home-fm"},
        "away": {"canonical_team_id": 2, "fotmob_team_id": "away-fm"},
        "lineup_players": {},
    }


def mapped_match(session, *, match_provider_status="AUTO_VERIFIED"):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Home", is_national_team=True)
    away = svc.upsert_canonical_team("Away", is_national_team=True)
    svc.upsert_provider_mapping(home.id, "fotmob", "home-fm", "Home", status="MANUAL_APPROVED")
    svc.upsert_provider_mapping(away.id, "fotmob", "away-fm", "Away", status="MANUAL_APPROVED")
    match = Match(
        id=1,
        home_team="Home",
        away_team="Away",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.flush()
    if match_provider_status:
        MatchIdentityService(session).upsert_match_provider_id(
            match_id=1,
            provider="fotmob",
            provider_match_id="fm-1",
            status=match_provider_status,
        )
    session.add_all([
        FotMobMatchLineupPlayer(
            match_id="1",
            fotmob_match_id="fm-1",
            canonical_team_id=home.id,
            fotmob_team_id="home-fm",
            fotmob_player_id="101",
            player_name="Home One",
            side="home",
            lineup_role="starter",
        ),
        FotMobMatchLineupPlayer(
            match_id="1",
            fotmob_match_id="fm-1",
            canonical_team_id=away.id,
            fotmob_team_id="away-fm",
            fotmob_player_id="201",
            player_name="Away Sub",
            side="away",
            lineup_role="substitute",
        ),
    ])
    session.commit()
    return match


def test_parser_extracts_player_identity_rating_minutes_and_raw_unknown_metrics():
    parsed = parse_fotmob_player_stats(raw_payload(), context())
    home = next(row for row in parsed.players if row["fotmob_player_id"] == "101")

    assert home["player_name"] == "Home One"
    assert home["side"] == "home"
    assert home["starter"] is True
    assert home["rating"] == pytest.approx(7.2)
    assert home["minutes_played"] == 90
    assert home["xg"] == pytest.approx(0.45)
    assert home["passes"] == 36
    assert home["accurate_passes"] == 30
    assert home["pass_accuracy"] == pytest.approx(30 / 36, abs=1e-5)
    assert "Mystery metric" in home["raw_stats_json"]["stats"]


def test_missing_metric_becomes_null_not_zero():
    parsed = parse_fotmob_player_stats(raw_payload(), context())
    away = next(row for row in parsed.players if row["fotmob_player_id"] == "201")

    assert away["goals"] is None
    assert away["rating"] is None


def test_raw_upsert_idempotent_and_updates_scraped_at(session):
    first, inserted = upsert_fotmob_player_stats_raw(session, "1", "fm-1", {"playerStats": {}})
    session.commit()
    first_time = first.scraped_at

    second, inserted_again = upsert_fotmob_player_stats_raw(session, "1", "fm-1", {"playerStats": {"x": {}}})
    session.commit()

    assert inserted is True
    assert inserted_again is False
    assert second.id == first.id
    assert second.scraped_at >= first_time
    assert second.raw_json["playerStats"] == {"x": {}}


def test_player_stats_upsert_idempotent(session):
    rows = parse_fotmob_player_stats(raw_payload(), context()).players

    inserted, updated = upsert_fotmob_match_player_stats(session, rows)
    inserted_again, updated_again = upsert_fotmob_match_player_stats(session, rows)
    session.commit()

    assert (inserted, updated) == (2, 0)
    assert (inserted_again, updated_again) == (0, 2)
    assert session.query(FotMobMatchPlayerStats).count() == 2
    assert duplicate_player_stats(session, "1") == 0


def test_missing_only_cache_hit_skips_provider_fetch(monkeypatch, session):
    mapped_match(session)
    monkeypatch.setattr(
        "backend.services.fotmob_player_stats_service.fetch_fotmob_match_player_stats",
        lambda *args, **kwargs: raw_payload(),
    )
    first = scrape_player_stats_for_match(session, 1, mode="force_refresh")
    monkeypatch.setattr(
        "backend.services.fotmob_player_stats_service.fetch_fotmob_match_player_stats",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("provider should not be fetched")),
    )

    second = scrape_player_stats_for_match(session, 1, mode="missing_only")

    assert first["status"] == "SUCCESS"
    assert second["status"] == "SKIPPED_CACHE_HIT"
    assert second["provider_fetch_attempted"] is False
    assert second["used_cache"] is True


def test_player_stats_without_lineup_generates_warning():
    payload = raw_payload()
    payload["playerStats"]["999"] = {
        "id": 999,
        "name": "Unlisted",
        "teamId": "home-fm",
        "stats": [{"stats": {"Minutes played": {"stat": {"value": 1}}}}],
    }

    parsed = parse_fotmob_player_stats(payload, context())

    assert "PLAYER_STATS_WITHOUT_LINEUP_PLAYER:999" in parsed.warnings
