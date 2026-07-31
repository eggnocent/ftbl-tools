from __future__ import annotations

import json
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.api import routes
from backend.models.database import Base, Prediction, TeamAliasCanonical, TeamCanonical, TeamStats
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
