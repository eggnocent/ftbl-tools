from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.api import routes
from backend.models.database import Base, TeamStats


def test_roster_scoped_alias_never_crosses_competitions() -> None:
    assert routes._TEAM_NAME_MAP["Everton"] == "Everton CD"
    assert routes._roster_scoped_team_name("Everton", ["Everton"]) == "Everton"
    assert routes._roster_scoped_team_name("Everton", ["Everton CD"]) == "Everton CD"
    assert routes._roster_scoped_team_name(
        "Bournemouth",
        ["AFC Bournemouth"],
    ) == "AFC Bournemouth"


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
