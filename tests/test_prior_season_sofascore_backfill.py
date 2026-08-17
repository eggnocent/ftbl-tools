from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models.database import Base, Match, MatchStatistics, TeamStats, TeamXgEstimate
from backend.models import database as database_module
from backend.services import prior_season_sofascore_backfill as backfill
from backend.api import routes
from backend.core.prediction.prior_xg_resolver import MODEL_VERSION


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
    assert item["routine_refresh_eligible"] is False
    assert item["routine_refresh_gate_reason"] == "NATIVE_XGA_INCOMPLETE"


def test_prior_xg_backfill_candidates_include_primera_without_promoting_refresh() -> None:
    assert "Primera Nacional" in backfill.PRIOR_XG_BACKFILL_CANDIDATES
    assert "Primera Nacional" in backfill.domestic_sofascore_leagues()


def test_primera_historical_alias_only_resolves_inside_active_roster() -> None:
    assert routes._roster_scoped_team_name(
        "Agropecuario Argentino", ["Agropecuario", "Central Norte"]
    ) == "Agropecuario"
    assert routes._roster_scoped_team_name(
        "Agropecuario Argentino", ["Central Norte"]
    ) == "Agropecuario Argentino"


def test_sofascore_payload_labels_materialized_estimate_without_mutating_native(db) -> None:
    row = TeamStats(team_name="Central Norte", league="Primera Nacional", season="2025-2026", matches_played=20)
    db.add(row)
    db.flush()
    db.add(TeamXgEstimate(
        team_stats_id=row.id,
        league=row.league,
        season=row.season,
        team_name=row.team_name,
        xg_per_match=1.0734,
        xga_per_match=2.1687,
        xg_home_pm=1.2,
        xga_home_pm=2.0,
        xg_away_pm=0.9,
        xga_away_pm=2.3,
        source="calibrated_non_goal_v1",
        confidence_haircut=0.08,
        model_version=MODEL_VERSION,
        training_cutoff_season="2026-2027",
        training_rows=721,
        feature_coverage=0.375,
        provenance_json={"policy": "non_goal_prior_xg_v1"},
    ))
    db.commit()

    payload = routes._sofascore_stats_payload(db, row)

    assert payload["xg_for"] == 1.0734
    assert payload["xg_against"] == 2.1687
    assert payload["xg_home"] == 1.2
    assert payload["xg_provenance"] == {
        "kind": "estimated",
        "source": "calibrated_non_goal_v1",
        "season": "2025-2026",
        "confidence_haircut": 0.08,
    }
    assert row.sc_xg_per_match is None
    assert row.sc_xga_per_match is None


def test_sofascore_payload_fills_missing_xga_per_metric_from_native_team_history(db) -> None:
    prior = TeamStats(
        team_name="Odense Boldklub", canonical_team_id=1653,
        league="Danish Superliga", season="2025-2026", matches_played=32,
        xg_per_match=1.50, xga_per_match=1.54,
        xga_home_pm=1.60, xga_away_pm=1.48,
    )
    current = TeamStats(
        team_name="Odense Boldklub", canonical_team_id=1653,
        league="Danish Superliga", season="2026-2027", matches_played=3,
        sc_xg_per_match=1.66, sc_xga_per_match=None,
    )
    db.add_all([prior, current])
    db.commit()

    payload = routes._sofascore_stats_payload(db, current)

    assert payload["xg_for"] == 1.66
    assert payload["xg_against"] == 1.54
    assert payload["xga_home"] == 1.60
    assert payload["xga_away"] == 1.48
    assert payload["xg_provenance"]["kind"] == "partial_native"
    assert payload["xg_provenance"]["xga_fallback"]["kind"] == "historical_team_native"


def test_sofascore_payload_fills_missing_xg_from_native_team_history(db) -> None:
    prior = TeamStats(
        team_name="Burgos", canonical_team_id=485,
        league="La Liga 2", season="2025-2026", matches_played=42,
        xg_per_match=1.03, xga_per_match=0.96,
        xg_home_pm=1.13, xg_away_pm=1.27,
    )
    current = TeamStats(
        team_name="Burgos CF", canonical_team_id=485,
        league="La Liga 2", season="2026-2027", matches_played=1,
        sc_xg_per_match=None, sc_xga_per_match=0.96,
    )
    db.add_all([prior, current])
    db.commit()

    payload = routes._sofascore_stats_payload(db, current)

    assert payload["xg_for"] == 1.03
    assert payload["xg_home"] == 1.13
    assert payload["xg_away"] == 1.27
    assert payload["xg_provenance"]["kind"] == "partial_native"
    assert payload["xg_provenance"]["xg_fallback"]["kind"] == "historical_team_native"


def test_sofascore_payload_uses_labelled_prior_estimate_when_native_xg_is_absent(db) -> None:
    prior = TeamStats(
        team_name="Al-Wahda FC", canonical_team_id=1999,
        league="Arabian Gulf League", season="2025-2026", matches_played=26,
    )
    current = TeamStats(
        team_name="Al-Wahda FC", canonical_team_id=1999,
        league="Arabian Gulf League", season="2026-2027", matches_played=1,
        sc_xg_per_match=0.0, sc_xga_per_match=None,
    )
    db.add_all([prior, current])
    db.flush()
    db.add(TeamXgEstimate(
        team_stats_id=prior.id,
        league=prior.league,
        season=prior.season,
        team_name=prior.team_name,
        xg_per_match=1.35,
        xga_per_match=1.42,
        xg_home_pm=1.35,
        xga_home_pm=1.42,
        xg_away_pm=1.35,
        xga_away_pm=1.42,
        source="calibrated_non_goal_v1",
        confidence_haircut=0.08,
        model_version=MODEL_VERSION,
        training_cutoff_season="2026-2027",
        training_rows=721,
        feature_coverage=0.5,
        provenance_json={"policy": "non_goal_prior_xg_v1"},
    ))
    db.commit()

    payload = routes._sofascore_stats_payload(db, current)

    assert payload["xg_for"] == 1.35
    assert payload["xg_against"] == 1.42
    assert payload["xg_provenance"]["kind"] == "estimated"
    assert payload["xg_provenance"]["source"] == "calibrated_non_goal_v1"
    assert payload["xg_provenance"]["confidence_haircut"] == 0.08
    assert payload["xg_provenance"]["xg_fallback"]["kind"] == "historical_team_estimate"


def test_sofascore_payload_uses_league_estimate_for_new_tier_b_team(db) -> None:
    prior = TeamStats(
        team_name="Established", canonical_team_id=1,
        league="Arabian Gulf League", season="2025-2026", matches_played=26,
    )
    current = TeamStats(
        team_name="Promoted", canonical_team_id=2,
        league="Arabian Gulf League", season="2026-2027", matches_played=1,
    )
    db.add_all([prior, current])
    db.flush()
    db.add(TeamXgEstimate(
        team_stats_id=prior.id,
        league=prior.league,
        season=prior.season,
        team_name=prior.team_name,
        xg_per_match=1.30,
        xga_per_match=1.50,
        xg_home_pm=1.30,
        xga_home_pm=1.50,
        xg_away_pm=1.30,
        xga_away_pm=1.50,
        source="league_intercept_non_goal_v1",
        confidence_haircut=0.15,
        model_version=MODEL_VERSION,
        training_cutoff_season="2026-2027",
        training_rows=20,
        feature_coverage=None,
        provenance_json={"policy": "non_goal_prior_xg_v1"},
    ))
    db.commit()

    payload = routes._sofascore_stats_payload(db, current)

    assert payload["xg_for"] == 1.30
    assert payload["xg_against"] == 1.50
    assert payload["xg_provenance"]["kind"] == "estimated"
    assert payload["xg_provenance"]["xg_fallback"]["kind"] == "historical_league_estimate"


def test_sofascore_payload_uses_league_native_median_for_new_team_xga(db) -> None:
    db.add_all([
        TeamStats(team_name="A", league="Danish Superliga", season="2025-2026",
                  matches_played=32, xg_per_match=1.2, xga_per_match=1.0),
        TeamStats(team_name="B", league="Danish Superliga", season="2025-2026",
                  matches_played=32, xg_per_match=1.4, xga_per_match=1.4),
        TeamStats(team_name="New Team", league="Danish Superliga", season="2026-2027",
                  matches_played=3, sc_xg_per_match=0.8),
    ])
    db.commit()
    row = db.query(TeamStats).filter(TeamStats.team_name == "New Team").one()

    payload = routes._sofascore_stats_payload(db, row)

    assert payload["xg_for"] == 0.8
    assert payload["xg_against"] == pytest.approx(1.2)
    assert payload["xga_home"] == pytest.approx(1.2)
    assert payload["xg_provenance"]["xga_fallback"]["kind"] == "historical_league_native_median"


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
    # 2026-08-15: agregat musim butuh ≥3 laga ber-xG (`_MIN_VENUE_XG_MATCHES`),
    # jadi fixture satu-laga ini tak lagi menerbitkan rate musim. Guard yang
    # jadi SUBJEK test — scoping ke musim target — dibawa assertion
    # `MatchStatistics` di atas dan tetap berlaku. Materialisasi agregatnya
    # diuji oleh test bersampel cukup di bawah. Dampak nyata di data prior
    # season: 2 tim-musim tertahan vs 326 terbit.
    assert home.sc_xg_per_match is None
    assert away.sc_xg_per_match is None


def test_match_xg_backfill_publishes_aggregate_once_sample_is_sufficient(monkeypatch, db) -> None:
    """KONTROL pasangan test di atas: dengan sampel cukup, agregat TETAP terbit.

    Tanpa ini, ambang minimum yang terlalu tinggi — atau yang keliru menahan
    semuanya — akan lolos hijau dan backfill musim-lalu mati diam-diam.
    """
    db.add_all([
        TeamStats(team_name="Home", league="Demo League", season="2025-2026"),
        TeamStats(team_name="Away", league="Demo League", season="2025-2026"),
    ])
    for index, day in enumerate((1, 8, 15), start=1):
        db.add(Match(
            id=index, league="Demo League", season="2025-2026", status="finished",
            home_team="Home", away_team="Away", match_date=datetime(2025, 8, day),
            home_score=2, away_score=1,
        ))
    db.commit()

    def fake_fetch(rows, *, raise_on_challenge):
        assert raise_on_challenge is True
        return [
            {"match_id": 1, "event_id": 701, "home_xg": 1.5, "away_xg": 0.8},
            {"match_id": 2, "event_id": 702, "home_xg": 1.7, "away_xg": 0.8},
            {"match_id": 3, "event_id": 703, "home_xg": 1.9, "away_xg": 0.8},
        ]

    backfill.backfill_match_xg_for_season(
        db, team_stats_league="Demo League", season="2025-2026", fetch=fake_fetch,
    )

    home = db.query(TeamStats).filter_by(team_name="Home", season="2025-2026").one()
    assert home.sc_xg_per_match == pytest.approx(1.7)
    assert home.sc_xga_per_match == pytest.approx(0.8)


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
