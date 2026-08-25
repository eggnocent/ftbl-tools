from __future__ import annotations

from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    TeamCanonical,
    TeamProviderId,
    TeamStats,
)
from backend.services import tier_bc_coverage_service as coverage
from backend.services.team_stat_ingestion_service import persist_sofascore_snapshots


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine)()


def _identity(db, *, canonical_id: int, name: str, provider_id: int) -> None:
    db.add(TeamCanonical(id=canonical_id, canonical_name=name))
    db.add(TeamProviderId(
        canonical_team_id=canonical_id,
        provider="sofascore",
        provider_team_id=str(provider_id),
        provider_team_name=name,
        league_key="test",
        status="AUTO_VERIFIED",
        source="test",
    ))


def _snapshot(
    db,
    *,
    league: str,
    season: str,
    name: str,
    provider_id: int,
    season_name: str,
    run: str,
) -> None:
    persist_sofascore_snapshots(
        db,
        [{
            "sofascore_team_id": provider_id,
            "sofascore_team_name": name,
            "season_name": season_name,
            "matches_played": 20,
            "avg_goals_for": 1.5,
            "avg_goals_against": 1.0,
            "_expected_team_count": 1,
            "_verified_nonparticipant_count": 0,
            "_unresolved_absent_count": 0,
            "_unavailable_team_count": 0,
        }],
        league=league,
        season=season,
        ingestion_run_id=run,
        available_at=datetime(2026, 8, 20, 12, 0),
    )
    db.commit()


def _issue_codes(result: dict) -> set[str]:
    return {issue["code"] for issue in result["issues"]}


def test_coverage_exposes_stale_provider_season_instead_of_old_richness(monkeypatch) -> None:
    engine, db = _db()
    try:
        _identity(db, canonical_id=1, name="Bangkok FC", provider_id=101)
        db.add(TeamStats(
            team_name="Bangkok FC",
            canonical_team_id=1,
            sofascore_team_id=101,
            league="Thai League 1",
            season="2025-2026",
            matches_played=30,
            sc_big_chances_pm=2.0,
            xg_per_match=1.5,
        ))
        db.commit()
        _snapshot(
            db,
            league="Thai League 1",
            season="2025-2026",
            name="Bangkok FC",
            provider_id=101,
            season_name="25/26",
            run="sofascore:thai:old",
        )
        monkeypatch.setattr(
            coverage,
            "canonical_season",
            lambda _league: "2026-2027",
        )

        result = coverage._league_coverage(db, "Thai League 1", "B")

        assert result["target_season"] == "2026-2027"
        assert result["provider_season"] == "2025-2026"
        assert result["seasonal_status"] == "stale"
        assert result["teams"] == 0
        assert "PROVIDER_SEASON_STALE" in _issue_codes(result)
        assert result["seasonal_snapshot_at"] == "2026-08-20T12:00:00"
    finally:
        db.close()
        engine.dispose()


def test_ready_coverage_requires_exact_provider_set_and_verified_identity(monkeypatch) -> None:
    engine, db = _db()
    try:
        _identity(db, canonical_id=2, name="Persija", provider_id=202)
        db.add(TeamStats(
            team_name="Persija",
            canonical_team_id=2,
            sofascore_team_id=202,
            league="Liga 1",
            season="2026-2027",
            matches_played=4,
            sc_big_chances_pm=1.2,
            avg_possession=53.0,
        ))
        db.commit()
        _snapshot(
            db,
            league="Liga 1",
            season="2026-2027",
            name="Persija",
            provider_id=202,
            season_name="26/27",
            run="sofascore:liga1:new",
        )
        monkeypatch.setattr(
            coverage,
            "canonical_season",
            lambda _league: "2026-2027",
        )

        result = coverage._league_coverage(db, "Liga 1", "B")

        assert result["seasonal_status"] == "ready"
        assert result["logical_team_count"] == 1
        assert result["provider_team_count"] == 1
        assert result["identity_unmapped"] == 0
        assert result["identity_conflicts"] == 0
        assert result["duplicate_logical_rows"] == 0
        assert result["xg_status"] == "missing"
        assert "XG_CURRENT_MISSING" in _issue_codes(result)
    finally:
        db.close()
        engine.dispose()


def test_duplicate_logical_team_keeps_seasonal_coverage_partial(monkeypatch) -> None:
    engine, db = _db()
    try:
        _identity(db, canonical_id=3, name="Duplicate FC", provider_id=303)
        db.add_all([
            TeamStats(
                team_name="Duplicate FC",
                canonical_team_id=3,
                sofascore_team_id=303,
                league="Liga 1",
                season="2026-2027",
            ),
            TeamStats(
                team_name="Duplicate FC Alias",
                canonical_team_id=3,
                sofascore_team_id=303,
                league="Liga 1",
                season="2026-2027",
            ),
        ])
        db.commit()
        _snapshot(
            db,
            league="Liga 1",
            season="2026-2027",
            name="Duplicate FC",
            provider_id=303,
            season_name="26/27",
            run="sofascore:liga1:duplicate",
        )
        monkeypatch.setattr(
            coverage,
            "canonical_season",
            lambda _league: "2026-2027",
        )

        result = coverage._league_coverage(db, "Liga 1", "B")

        assert result["seasonal_status"] == "partial"
        assert result["raw_team_rows"] == 2
        assert result["logical_team_count"] == 1
        assert result["duplicate_logical_rows"] == 1
        assert "DUPLICATE_LOGICAL_TEAM" in _issue_codes(result)
    finally:
        db.close()
        engine.dispose()

