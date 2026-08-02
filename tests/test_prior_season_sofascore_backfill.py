from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models.database import Base, Match, MatchStatistics, TeamStats
from backend.models import database as database_module
from backend.services import prior_season_sofascore_backfill as backfill
from backend.api import routes


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def test_manifest_requires_exact_provider_season_and_reports_local_coverage(monkeypatch, db) -> None:
    db.add_all([
        TeamStats(team_name="Home", league="Demo League", season="2025-2026", sc_xg_per_match=1.2),
        TeamStats(team_name="Away", league="Demo League", season="2025-2026", sc_xg_per_match=1.1, sc_xga_per_match=1.0),
    ])
    db.commit()
    monkeypatch.setattr(backfill, "canonical_season", lambda _league: "2026-2027")
    monkeypatch.setattr(backfill, "discover_league_seasons", lambda *_args, **_kwargs: [
        {"sofascore_season_id": 10, "sofascore_season_name": "25/26", "season": "2025-2026"},
    ])
    monkeypatch.setattr(backfill, "discover_league_season_teams", lambda *_args, **_kwargs: [
        {"sofascore_team_id": 1, "sofascore_team_name": "Home"},
        {"sofascore_team_id": 2, "sofascore_team_name": "Away"},
    ])

    report = backfill.build_prior_season_manifest(db, leagues=["Demo League"], session=object())

    item = report["items"][0]
    assert item["status"] == "READY"
    assert item["target_season"] == "2025-2026"
    assert item["sofascore_season_id"] == 10
    assert item["provider_team_count"] == 2
    assert item["team_stats_rows"] == 2
    assert item["xg_rows"] == 2
    assert item["xga_rows"] == 1


def test_manifest_rejects_ambiguous_provider_season(monkeypatch, db) -> None:
    monkeypatch.setattr(backfill, "canonical_season", lambda _league: "2026")
    monkeypatch.setattr(backfill, "discover_league_seasons", lambda *_args, **_kwargs: [
        {"sofascore_season_id": 1, "sofascore_season_name": "2025", "season": "2025"},
        {"sofascore_season_id": 2, "sofascore_season_name": "2025 Playoff", "season": "2025"},
    ])
    monkeypatch.setattr(backfill, "discover_league_season_teams", lambda *_args, **_kwargs: [])

    report = backfill.build_prior_season_manifest(db, leagues=["Demo League"], session=object())

    assert report["items"][0]["status"] == "SEASON_ID_DISCOVERY_REQUIRED"
    assert report["items"][0]["sofascore_season_id"] is None


def test_match_xg_backfill_is_strictly_scoped_to_target_season(monkeypatch, db) -> None:
    db.add_all([
        TeamStats(team_name="Home", league="Demo League", season="2025-2026"),
        TeamStats(team_name="Away", league="Demo League", season="2025-2026"),
        Match(
            id=1, league="Demo League", season="2025-2026", status="finished",
            home_team="Home", away_team="Away", match_date=datetime(2025, 8, 1),
            home_score=2, away_score=1,
        ),
        Match(
            id=2, league="Demo League", season="2026-2027", status="finished",
            home_team="Home", away_team="Away", match_date=datetime(2026, 8, 1),
            home_score=1, away_score=0,
        ),
    ])
    db.commit()
    fetched: list[int] = []

    def fake_fetch(rows, *, raise_on_challenge):
        assert raise_on_challenge is True
        fetched.extend(row["match_id"] for row in rows)
        return [{"match_id": 1, "event_id": 700, "home_xg": 1.7, "away_xg": 0.8}]

    result = backfill.backfill_match_xg_for_season(
        db,
        team_stats_league="Demo League",
        season="2025-2026",
        fetch=fake_fetch,
    )

    assert fetched == [1]
    assert result["resolved_matches"] == 1
    assert db.query(MatchStatistics).filter_by(match_id=1).one().home_xg == 1.7
    assert db.query(MatchStatistics).filter_by(match_id=2).first() is None
    home = db.query(TeamStats).filter_by(team_name="Home", season="2025-2026").one()
    away = db.query(TeamStats).filter_by(team_name="Away", season="2025-2026").one()
    assert home.sc_xg_per_match == 1.7
    assert home.sc_xga_per_match == 0.8
    assert away.sc_xg_per_match == 0.8
    assert away.sc_xga_per_match == 1.7


def test_missing_xg_is_retryable_not_persisted_as_a_done_sentinel(monkeypatch, db) -> None:
    db.add_all([
        TeamStats(team_name="Home", league="Demo League", season="2025-2026"),
        TeamStats(team_name="Away", league="Demo League", season="2025-2026"),
        Match(
            id=1, league="Demo League", status="finished", home_team="Home", away_team="Away",
            match_date=datetime(2025, 8, 1), home_score=0, away_score=0,
        ),
    ])
    db.commit()

    result = backfill.backfill_match_xg_for_season(
        db,
        team_stats_league="Demo League",
        season="2025-2026",
        fetch=lambda _rows, **_kwargs: [{"match_id": 1, "home_xg": None, "away_xg": None}],
    )

    assert result["resolved_matches"] == 0
    assert db.query(MatchStatistics).filter_by(match_id=1).first() is None


def test_historical_fixture_ingest_uses_exact_event_scope_and_keeps_distinct_games(db) -> None:
    db.add(Match(
        id=91, league="Demo League", season="2025-2026", status="finished",
        home_team="Home FC", away_team="Away FC", match_date=datetime(2025, 8, 1, 19),
        home_score=0, away_score=0,
    ))
    db.commit()
    events = [
        {
            "id": 700, "startTimestamp": int(datetime(2025, 8, 1, 19).timestamp()),
            "status": {"type": "finished"},
            "homeTeam": {"id": 10, "name": "Home FC"},
            "awayTeam": {"id": 20, "name": "Away FC"},
            "homeScore": {"current": 2}, "awayScore": {"current": 1},
            "tournament": {"uniqueTournament": {"id": 500}},
        },
        {
            "id": 701, "startTimestamp": int(datetime(2025, 8, 8, 19).timestamp()),
            "status": {"type": "finished"},
            "homeTeam": {"id": 20, "name": "Away FC"},
            "awayTeam": {"id": 10, "name": "Home FC"},
            "homeScore": {"current": 0}, "awayScore": {"current": 3},
            "tournament": {"uniqueTournament": {"id": 500}},
        },
    ]

    result = backfill.ingest_historical_fixtures_for_season(
        db, team_stats_league="Demo League", season="2025-2026", events=events,
    )

    assert result == {
        "provider_events": 2,
        "provider_active_teams": 2,
        "inserted_matches": 1,
        "updated_matches": 1,
        "skipped_events": 0,
    }
    upgraded = db.query(Match).filter_by(id=91).one()
    assert upgraded.sofascore_id == "700"
    assert upgraded.home_score == 2
    assert upgraded.home_team_sofascore_id == 10
    created = db.query(Match).filter_by(sofascore_id="701").one()
    assert created.season == "2025-2026"
    assert created.home_team == "Away FC"


def test_provider_season_coverage_excludes_roster_team_without_finished_event(db) -> None:
    db.add_all([
        TeamStats(team_name="Played", sofascore_team_id=1, league="Demo League", season="2025-2026", sc_xg_per_match=1.1, sc_xga_per_match=0.9),
        TeamStats(team_name="Stale roster", sofascore_team_id=2, league="Demo League", season="2025-2026"),
    ])
    db.commit()

    coverage = backfill._coverage_for_provider_season(
        backfill._rows_for_target(db, "Demo League", "2025-2026"),
        active_team_ids={1},
        active_team_names={"played"},
    )

    assert coverage["team_stats_rows"] == 1
    assert coverage["xg_coverage"] == 1.0
    assert coverage["xga_coverage"] == 1.0


def test_missing_provider_team_stats_get_fixture_baseline_without_xg_proxy(db) -> None:
    event = {
        "id": 500, "status": {"type": "finished"},
        "homeTeam": {"id": 10, "name": "Provider Home"},
        "awayTeam": {"id": 20, "name": "Provider Away"},
        "homeScore": {"current": 2}, "awayScore": {"current": 1},
    }

    result = backfill.materialize_fixture_baselines_for_missing_teams(
        db, team_stats_league="Demo League", season="2025-2026", events=[event],
    )

    assert result["created_count"] == 2
    home = db.query(TeamStats).filter_by(team_name="Provider Home").one()
    assert home.matches_played == 1
    assert home.avg_goals_for == 2.0
    assert home.sc_xg_per_match is None
    assert home.sc_xga_per_match is None


def test_strict_historical_team_stats_mapping_does_not_create_fuzzy_row(monkeypatch) -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(database_module, "SessionLocal", Session)
    monkeypatch.setattr(routes, "sofascore_team_stats", lambda *_args, **_kwargs: [{
        "sofascore_team_id": 999,
        "sofascore_team_name": "Unmapped Provider Team",
        "matches_played": 30,
        "sc_xg_per_match": 1.3,
        "_expected_team_count": 1,
    }])

    result = routes._save_sofascore_team_stats(
        "Demo League",
        session=object(),
        season="2025-2026",
        sofa_season_id=99,
        strict_roster_match=True,
    )

    db = Session()
    try:
        assert result["saved_teams"] == 0
        assert result["unmapped"] == ["Unmapped Provider Team"]
        assert db.query(TeamStats).count() == 0
    finally:
        db.close()
        engine.dispose()


def test_strict_verified_roster_repairs_legacy_wrong_fuzzy_provider_id(monkeypatch) -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    seed = Session()
    seed.add(TeamStats(
        team_name="Athletico", sofascore_team_id=342775,
        league="Demo League", season="2025-2026",
    ))
    seed.commit()
    seed.close()
    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(database_module, "SessionLocal", Session)
    monkeypatch.setattr(routes, "sofascore_team_stats", lambda *_args, **_kwargs: [
        {"sofascore_team_id": 342775, "sofascore_team_name": "Athletic Club", "matches_played": 30, "_expected_team_count": 2},
        {"sofascore_team_id": 1967, "sofascore_team_name": "Athletico", "matches_played": 30, "_expected_team_count": 2},
    ])

    routes._save_sofascore_team_stats(
        "Demo League", session=object(), season="2025-2026", sofa_season_id=99,
        strict_roster_match=True, allow_verified_provider_roster_create=True,
    )

    db = Session()
    try:
        rows = {row.team_name: row.sofascore_team_id for row in db.query(TeamStats).all()}
        assert rows == {"Athletic Club": 342775, "Athletico": 1967}
    finally:
        db.close()
        engine.dispose()
