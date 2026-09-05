from __future__ import annotations

import json
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.api import routes
from backend.models.database import (
    Base,
    Prediction,
    TeamAliasCanonical,
    TeamCanonical,
    TeamProviderId,
    TeamStatSnapshot,
    TeamStats,
    WhoScoredCompetition,
    WhoScoredStage,
)
from backend.services.ai_analysis_service import _build_prompt, _data_quality_from_predictions
from backend.services.prediction_service import PredictionService


def test_roster_scoped_alias_never_crosses_competitions() -> None:
    assert routes._TEAM_NAME_MAP["Everton"] == "Everton CD"
    assert routes._roster_scoped_team_name("Everton", ["Everton"]) == "Everton"
    assert routes._roster_scoped_team_name("Everton", ["Everton CD"]) == "Everton CD"
    assert routes._roster_scoped_team_name(
        "Bournemouth",
        ["AFC Bournemouth"],
    ) == "AFC Bournemouth"


def test_team_stats_resolves_provider_name_through_canonical_alias() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    team = TeamCanonical(
        canonical_name="Anzoategui FC",
        country="Venezuela",
        is_national_team=False,
        status="ACTIVE",
    )
    db.add(team)
    db.flush()
    db.add(TeamAliasCanonical(
        canonical_team_id=team.id,
        alias="Academia Anzoátegui",
        source="manual_seed",
    ))
    db.add(TeamStats(
        team_name="Academia Anzoátegui",
        league="Venezuelan Primera División",
        season="2026",
        avg_shots=12.77,
    ))
    db.add(TeamStats(
        team_name="Cusco FC",
        league="Liga 1 Peru",
        season="2026",
        avg_shots=12.0,
    ))
    db.commit()

    row = routes._team_stats_row_for(
        db,
        "Anzoátegui FC",
        "Venezuelan Primera División",
        team.id,
    )
    assert row is not None
    assert row.team_name == "Academia Anzoátegui"

    # A short name must never fall through to an unrelated fuzzy match.
    assert routes._team_stats_row_for(db, "UTC", "Liga 1 Peru") is None

    db.close()
    engine.dispose()


def test_prediction_service_uses_canonical_team_stats_mapping() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    team = TeamCanonical(
        canonical_name="Anzoategui FC",
        country="Venezuela",
        is_national_team=False,
        status="ACTIVE",
    )
    db.add(team)
    db.flush()
    db.add(TeamAliasCanonical(
        canonical_team_id=team.id,
        alias="Academia Anzoátegui",
        source="manual_seed",
    ))
    db.add(TeamStats(
        team_name="Academia Anzoátegui",
        league="Venezuelan Primera División",
        season="2026",
        matches_played=20,
        avg_goals_for=1.2,
        xg_per_match=1.05,
        avg_shots=12.77,
    ))
    db.commit()

    stats = PredictionService(db)._get_enriched_stats(
        "Anzoátegui FC", "Venezuelan Primera División", team.id
    )
    assert stats["stats_source"] == "Venezuelan Primera División"
    assert stats["matches_played"] == 20
    assert stats["xg_per_match"] == pytest.approx(1.05)

    db.close()
    engine.dispose()


def test_ai_analysis_receives_quality_and_marks_low_quality() -> None:
    prediction = Prediction(
        match_id=1,
        prediction_type="asian_handicap",
        prediction_value="Home -0.25",
        confidence=0.61,
        feature_snapshot=json.dumps({
            "data_quality": {
                "tier": "low",
                "issues": ["λ memakai default 1.3 karena statistik tim absen"],
            }
        }),
    )
    quality = _data_quality_from_predictions([prediction])
    assert quality["tier"] == "low"
    assert "default 1.3" in quality["issues"][0]

    prompt = _build_prompt(
        type("Match", (), {"home_team": "Home", "away_team": "Away", "league": "Test"})(),
        [{
            "type": "asian_handicap", "label": "Asian Handicap",
            "pick": "Home -0.25", "confidence_pct": 61,
            "edge_pp": 6.0, "edge_source": "pasar", "gated": False,
            "value_bet": True, "odds": 1.8, "policy_excluded": False,
            "ai_eligible": True,
        }],
        None,
        data_quality=quality,
    )
    assert "KUALITAS DATA PREDIKSI: tier=LOW" in prompt
    assert "default 1.3" in prompt


def test_xg_guard_rejects_nonfinite_values() -> None:
    row = type("Row", (), {"xg_per_match": 1.2, "xga_per_match": 1.1})()

    rejected = routes._apply_valid_xg_fields(
        row,
        {"xg_per_match": float("nan"), "xga_per_match": float("inf")},
        {"xg_per_match", "xga_per_match"},
    )

    assert rejected == 2
    assert row.xg_per_match == pytest.approx(1.2)
    assert row.xga_per_match == pytest.approx(1.1)


def test_scrape_xg_preserves_provider_identity_and_rejects_zero(monkeypatch) -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    league = "Premier League"
    season = routes.canonical_season(league)
    db.add(
        TeamStats(
            team_name="Everton",
            league=league,
            season=season,
            xg_per_match=1.7,
            xga_per_match=1.1,
        )
    )
    db.commit()

    provider_records = [
        {
            "team_name": "Everton",
            "matches_played": 5,
            "xg_per_match": 0.0,
            "xga_per_match": 1.4,
        }
    ]
    captured: dict[str, object] = {}
    monkeypatch.setattr(routes, "UNDERSTAT_LEAGUES", {league: object()})
    monkeypatch.setattr(routes, "scrape_understat_stats", lambda _league: provider_records)

    def _capture(_db, records, **kwargs):
        captured["records"] = records
        captured.update(kwargs)

    monkeypatch.setattr(routes, "_dual_write_generic_xg_snapshots", _capture)

    response = routes.scrape_xg_only(league, db)
    db.expire_all()
    row = db.query(TeamStats).one()

    assert response["updated"] == 1
    assert response["zero_xg_rejected"] == 1
    assert row.team_name == "Everton"
    assert row.xg_per_match == pytest.approx(1.7)
    assert row.xga_per_match == pytest.approx(1.4)
    assert captured["records"] is provider_records
    assert provider_records[0]["team_name"] == "Everton"
    assert captured["source"] == "understat"

    db.close()
    engine.dispose()


def test_whoscored_empty_response_refuses_false_success(monkeypatch) -> None:
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter

    monkeypatch.setattr(
        WhoScoredTeamStatsAdapter,
        "fetch",
        lambda _self, **_kwargs: [],
    )

    with pytest.raises(HTTPException) as exc_info:
        routes.scrape_whoscored_team_stats(
            stage_id=123,
            region_id=1,
            tournament_id=2,
            season_id=3,
            competition="Test League",
            season="2026-2027",
            scopes="Overall",
            persist=False,
            db=None,
        )

    assert exc_info.value.status_code == 502
    assert "refusing false success" in str(exc_info.value.detail)


def test_whoscored_legacy_persist_repairs_canonical_id_from_verified_provider() -> None:
    """The legacy writer must agree with the provider-ID snapshot writer.

    This is the production Barcelona failure pattern: name matching selected a
    valid-looking TeamStats row that still pointed at Barcelona SC, while
    WhoScored team ID 65 resolved unambiguously to FC Barcelona.
    """
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    fc_barcelona = TeamCanonical(
        canonical_name="Barcelona",
        country="Spain",
        is_national_team=False,
        status="ACTIVE",
    )
    barcelona_sc = TeamCanonical(
        canonical_name="Barcelona SC",
        country="Ecuador",
        is_national_team=False,
        status="ACTIVE",
    )
    db.add_all([fc_barcelona, barcelona_sc])
    db.flush()
    db.add(TeamProviderId(
        canonical_team_id=fc_barcelona.id,
        provider="whoscored",
        provider_team_id="65",
        provider_team_name="Barcelona",
        status="AUTO_VERIFIED",
    ))
    row = TeamStats(
        team_name="Barcelona",
        league="La Liga",
        season="2025-2026",
        canonical_team_id=barcelona_sc.id,
    )
    db.add(row)
    db.commit()

    result = routes._save_whoscored_team_stats_club(
        db,
        [{
            "scope": "Overall",
            "team_id": 65,
            "team_name": "Barcelona",
            "xg_pm": 2.5,
            "xga_pm": 1.3,
            "apps": 38,
        }],
        "La Liga",
        "2025-2026",
    )
    db.refresh(row)

    assert result["saved_teams"] == 1
    assert row.canonical_team_id == fc_barcelona.id
    assert row.ws_xg_per_match == pytest.approx(2.5)
    assert row.ws_xga_per_match == pytest.approx(1.3)

    db.close()
    engine.dispose()


def _tier_a_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    season = routes.canonical_season("Premier League")
    db.add(WhoScoredCompetition(
        provider="whoscored",
        league_key_internal="eng.1",
        region_id=252,
        tournament_id=2,
        season_id="11111",
        season_label=season,
        season_key_canonical=season,
        scan_status="OK",
        status="OK",
    ))
    db.add(WhoScoredStage(
        provider="whoscored",
        league_key_internal="eng.1",
        region_id=252,
        tournament_id=2,
        season_id="11111",
        stage_id="25555",
        stage_name="Premier League",
        stage_slug=f"premier-league-{season}",
        scan_status="OK",
        status="OK",
    ))
    db.commit()
    return engine, db, season


def _complete_whoscored_records():
    return [
        {
            "scope": "Overall",
            "team_id": 101,
            "team_name": "Alpha",
            "xg_pm": 1.7,
            "xga_pm": 1.1,
            "apps": 3,
        },
        {
            "scope": "Overall",
            "team_id": 102,
            "team_name": "Beta",
            "xg_pm": 1.3,
            "xga_pm": 1.2,
            "apps": 3,
        },
    ]


def test_tier_a_persist_commits_legacy_rows_and_snapshots_together(monkeypatch) -> None:
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter

    engine, db, season = _tier_a_db()
    db.add_all([
        TeamStats(team_name="Alpha", league="Premier League", season=season),
        TeamStats(team_name="Beta", league="Premier League", season=season),
    ])
    db.commit()
    monkeypatch.setattr(
        WhoScoredTeamStatsAdapter,
        "fetch",
        lambda _self, **_kwargs: _complete_whoscored_records(),
    )

    response = routes.scrape_whoscored_team_stats(
        league="eng.1",
        scopes="Overall",
        persist=True,
        db=db,
    )

    assert response["status"] == "success"
    assert response["target_season"] == season
    assert response["provider_season"] == season
    assert response["season_id"] == 11111
    assert response["persisted"]["saved_teams"] == 2
    assert response["persisted"]["snapshots"]["persisted"] == 2
    assert db.query(TeamStatSnapshot).count() == 2
    assert all(row.ws_xga_per_match is not None for row in db.query(TeamStats).all())

    db.close()
    engine.dispose()


def test_tier_a_duplicate_team_target_rolls_back_bootstrap(monkeypatch) -> None:
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter

    engine, db, _season = _tier_a_db()
    records = _complete_whoscored_records()
    records[1]["team_name"] = records[0]["team_name"]
    monkeypatch.setattr(WhoScoredTeamStatsAdapter, "fetch", lambda _self, **_kwargs: records)
    try:
        with pytest.raises(HTTPException) as error:
            routes.scrape_whoscored_team_stats(league="eng.1", scopes="Overall", persist=True, db=db)
        assert error.value.detail["code"] == "TEAM_PERSIST_COUNT_MISMATCH"
        assert db.query(TeamStats).count() == 0
        assert db.query(TeamStatSnapshot).count() == 0
    finally:
        db.close()
        engine.dispose()


def test_tier_a_missing_season_team_is_created_atomically(monkeypatch) -> None:
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter

    engine, db, season = _tier_a_db()
    row = TeamStats(team_name="Alpha", league="Premier League", season=season)
    db.add(row)
    db.commit()
    monkeypatch.setattr(
        WhoScoredTeamStatsAdapter,
        "fetch",
        lambda _self, **_kwargs: _complete_whoscored_records(),
    )

    response = routes.scrape_whoscored_team_stats(
        league="eng.1", scopes="Overall", persist=True, db=db,
    )

    db.refresh(row)
    assert response["n_teams"] == response["saved_teams"] == 2
    assert response["persisted"]["created_rows"] == 1
    assert row.ws_xg_per_match == pytest.approx(1.7)
    assert db.query(TeamStats).count() == 2
    assert db.query(TeamStatSnapshot).count() == 2
    new = db.query(TeamStats).filter_by(team_name="Beta").one()
    assert new.ws_xga_per_match == pytest.approx(1.2)
    assert new.goals_against is None

    db.close()
    engine.dispose()


@pytest.mark.parametrize("existing_team_stats", [True, False])
def test_tier_a_snapshot_count_mismatch_rolls_back_legacy_stats(monkeypatch, existing_team_stats) -> None:
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter
    from backend.services import team_stat_ingestion_service

    engine, db, season = _tier_a_db()
    rows = [
        TeamStats(team_name="Alpha", league="Premier League", season=season),
        TeamStats(team_name="Beta", league="Premier League", season=season),
    ]
    if existing_team_stats:
        db.add_all(rows)
    db.commit()
    monkeypatch.setattr(
        WhoScoredTeamStatsAdapter,
        "fetch",
        lambda _self, **_kwargs: _complete_whoscored_records(),
    )
    monkeypatch.setattr(
        team_stat_ingestion_service,
        "persist_whoscored_snapshots",
        lambda *_args, **_kwargs: {"persisted": 1, "snapshot_ids": [], "unmapped": []},
    )

    with pytest.raises(HTTPException) as exc_info:
        routes.scrape_whoscored_team_stats(
            league="eng.1",
            scopes="Overall",
            persist=True,
            db=db,
        )

    for row in rows if existing_team_stats else []:
        db.refresh(row)
        assert row.ws_xg_per_match is None
    assert db.query(TeamStats).count() == (2 if existing_team_stats else 0)
    assert exc_info.value.detail["code"] == "SNAPSHOT_COUNT_MISMATCH"
    assert exc_info.value.detail["n_records"] == 2
    assert exc_info.value.detail["snapshot_count"] == 1

    db.close()
    engine.dispose()


def test_tier_a_rejects_incomplete_provider_stats_before_writing(monkeypatch) -> None:
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter

    engine, db, season = _tier_a_db()
    db.add(TeamStats(team_name="Alpha", league="Premier League", season=season))
    db.commit()
    incomplete = [_complete_whoscored_records()[0] | {"xga_pm": None}]
    monkeypatch.setattr(
        WhoScoredTeamStatsAdapter,
        "fetch",
        lambda _self, **_kwargs: incomplete,
    )
    monkeypatch.setattr("backend.api.routes.time.sleep", lambda _seconds: None)

    with pytest.raises(HTTPException) as exc_info:
        routes.scrape_whoscored_team_stats(
            league="eng.1",
            scopes="Overall",
            persist=True,
            db=db,
        )

    assert exc_info.value.detail["code"] == "PROVIDER_STATS_INCOMPLETE"
    assert exc_info.value.detail["missing_xga"] == ["Alpha"]
    assert db.query(TeamStatSnapshot).count() == 0

    db.close()
    engine.dispose()


@pytest.mark.parametrize(
    ("override_name", "override_value"),
    [
        ("stage_id", 123),
        ("region_id", 1),
        ("tournament_id", 2),
        ("season_id", 3),
        ("competition", "Premier League"),
        ("season", "2026-2027"),
    ],
)
def test_tier_a_rejects_provider_identity_overrides(override_name, override_value) -> None:
    kwargs = {
        "league": "eng.1",
        "scopes": "Overall",
        "persist": False,
        "db": None,
        override_name: override_value,
    }

    with pytest.raises(HTTPException) as exc_info:
        routes.scrape_whoscored_team_stats(**kwargs)

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["code"] == "TIER_A_OVERRIDE_NOT_ALLOWED"
    assert override_name in exc_info.value.detail["override_fields"]


def test_manual_historical_mode_keeps_explicit_provider_identity(monkeypatch) -> None:
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter

    captured = {}

    def _fetch(adapter, **_kwargs):
        captured.update({
            "stage_id": adapter.stage_id,
            "region_id": adapter.region_id,
            "tournament_id": adapter.tournament_id,
            "season_id": adapter.season_id,
            "season": adapter.season,
        })
        return _complete_whoscored_records()

    monkeypatch.setattr(WhoScoredTeamStatsAdapter, "fetch", _fetch)

    response = routes.scrape_whoscored_team_stats(
        stage_id=987,
        region_id=12,
        tournament_id=34,
        season_id=56,
        competition="Historical League",
        season="2024-2025",
        scopes="Overall",
        persist=False,
        db=None,
    )

    assert captured == {
        "stage_id": 987,
        "region_id": 12,
        "tournament_id": 34,
        "season_id": 56,
        "season": "2024-2025",
    }
    assert response["status"] == "success"
    assert response["season"] == "2024-2025"
