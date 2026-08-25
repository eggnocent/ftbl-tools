from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.routes import router
from backend.api import routes
from backend.models.database import (
    Base,
    TeamCanonical,
    TeamProviderId,
    TeamStatSnapshot,
    TeamStats,
    get_db,
)
from backend.scraper.espn import canonical_season


def _client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    def override_db():
        yield db

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    return TestClient(app), db, engine


def _snapshot(
    *,
    snapshot_key: str,
    run_id: str,
    provider_team_id: str,
    provider_team_name: str,
    canonical_team_id: int | None,
    season: str,
    scraped_at: datetime,
    league_key: str = "eng.1",
    league_name: str = "Premier League",
) -> TeamStatSnapshot:
    return TeamStatSnapshot(
        snapshot_key=snapshot_key,
        content_hash=f"content-{snapshot_key}",
        metric_count=2,
        ingestion_run_id=run_id,
        provider="whoscored",
        source="whoscored_team_stats",
        canonical_team_id=canonical_team_id,
        provider_team_id=provider_team_id,
        provider_team_name=provider_team_name,
        competition_key=league_key,
        competition_name=league_name,
        season_key=season,
        stage_key="stage-test",
        scope="overall",
        is_national_team=False,
        available_at=scraped_at,
        scraped_at=scraped_at,
        field_completeness=1.0,
        quality_status="READY",
        payload_hash=f"payload-{snapshot_key}",
        adapter_version="test",
        schema_version="test",
    )


def _coverage_by_name(api: TestClient, name: str) -> dict:
    response = api.get("/api/tiers/A/coverage")
    assert response.status_code == 200
    payload = response.json()
    return next(league for league in payload["leagues"] if league["name"] == name)


def test_tier_a_coverage_does_not_enable_the_sofascore_bulk_helper() -> None:
    with pytest.raises(HTTPException) as exc:
        routes._tier_league_list("A")
    assert exc.value.status_code == 400


def test_leagues_always_labels_registry_members_as_tier_a_without_stats() -> None:
    api, db, engine = _client()
    try:
        db.add(TeamStats(
            team_name="Cup Team",
            league="FA Cup",
            season=canonical_season("FA Cup"),
            ws_xg_per_match=1.4,
            ws_xga_per_match=1.1,
        ))
        db.commit()
        payload = api.get("/api/leagues").json()
        competitions = [
            competition
            for continent in payload
            for country in continent["countries"]
            for competition in country["competitions"]
        ]
        tier_a = {item["name"] for item in competitions if item["tier"] == "A"}

        assert len(tier_a) == 17
        assert "Premier League" in tier_a
        assert "MLS" in tier_a
        # WhoScored-shaped data cannot silently promote an unmanaged competition
        # into the product tier; membership is registry-owned.
        assert next(item for item in competitions if item["name"] == "FA Cup")["tier"] == "C"
    finally:
        db.close()
        engine.dispose()


def test_empty_tier_a_coverage_reports_all_registry_leagues_as_missing() -> None:
    api, db, engine = _client()
    try:
        response = api.get("/api/tiers/A/coverage")
        assert response.status_code == 200
        payload = response.json()

        assert payload["tier"] == "A"
        assert payload["provider"] == "whoscored"
        assert payload["total"] == 17
        assert len(payload["leagues"]) == 17
        assert {item["status"] for item in payload["leagues"]} == {"missing"}
        assert all(item["coverage_pct"] == 0.0 for item in payload["leagues"])
        assert all(item["identity_conflicts"] == 0 for item in payload["leagues"])
        assert all(item["duplicate_logical_rows"] == 0 for item in payload["leagues"])
        assert all(item["merged_redirect_missing"] == 0 for item in payload["leagues"])
        assert next(item for item in payload["leagues"] if item["name"] == "MLS")["target_season"] == canonical_season("MLS")
    finally:
        db.close()
        engine.dispose()


def test_tier_a_coverage_uses_logical_teams_and_latest_provider_run() -> None:
    api, db, engine = _client()
    try:
        season = canonical_season("Premier League")
        now = datetime(2026, 8, 25, 8, 0, 0)
        arsenal = TeamCanonical(canonical_name="Arsenal", country="England")
        chelsea = TeamCanonical(canonical_name="Chelsea", country="England")
        db.add_all([arsenal, chelsea])
        db.flush()
        db.add_all([
            TeamStats(
                team_name="Arsenal",
                canonical_team_id=arsenal.id,
                league="Premier League",
                season=season,
                ws_xg_per_match=1.8,
                ws_xga_per_match=0.9,
            ),
            TeamStats(
                team_name="Arsenal FC",
                canonical_team_id=arsenal.id,
                league="Premier League",
                season=season,
                ws_xg_per_match=None,
                ws_xga_per_match=None,
            ),
            TeamStats(
                team_name="Chelsea",
                canonical_team_id=chelsea.id,
                league="Premier League",
                season=season,
                ws_xg_per_match=1.5,
                ws_xga_per_match=1.1,
            ),
        ])
        # An older, larger run must not inflate the provider count.
        db.add_all([
            _snapshot(
                snapshot_key=f"old-{index}",
                run_id="old-run",
                provider_team_id=str(index),
                provider_team_name=f"Old {index}",
                canonical_team_id=None,
                season=season,
                scraped_at=now - timedelta(days=1),
            )
            for index in range(3)
        ])
        db.add_all([
            _snapshot(
                snapshot_key="new-arsenal",
                run_id="latest-run",
                provider_team_id="1",
                provider_team_name="Arsenal",
                canonical_team_id=arsenal.id,
                season=season,
                scraped_at=now,
            ),
            _snapshot(
                snapshot_key="new-chelsea",
                run_id="latest-run",
                provider_team_id="2",
                provider_team_name="Chelsea",
                canonical_team_id=chelsea.id,
                season=season,
                scraped_at=now,
            ),
        ])
        db.commit()

        coverage = _coverage_by_name(api, "Premier League")

        assert coverage["raw_team_rows"] == 3
        assert coverage["logical_team_count"] == 2
        assert coverage["provider_team_count"] == 2
        assert coverage["ws_complete_count"] == 2
        assert coverage["identity_unmapped"] == 0
        assert coverage["coverage_pct"] == 100.0
        assert coverage["latest_provider_season"] == season
        assert coverage["duplicate_logical_rows"] == 1
        assert coverage["identity_conflicts"] == 0
        assert coverage["merged_redirect_missing"] == 0
        assert coverage["status"] == "partial"
    finally:
        db.close()
        engine.dispose()


def test_tier_a_coverage_distinguishes_partial_and_stale() -> None:
    api, db, engine = _client()
    try:
        season = canonical_season("Premier League")
        old_season = "2025-2026" if season != "2025-2026" else "2024-2025"
        now = datetime(2026, 8, 25, 8, 0, 0)
        arsenal = TeamCanonical(canonical_name="Arsenal", country="England")
        db.add(arsenal)
        db.flush()
        db.add(TeamStats(
            team_name="Arsenal",
            canonical_team_id=arsenal.id,
            league="Premier League",
            season=season,
            ws_xg_per_match=1.8,
            ws_xga_per_match=0.9,
        ))
        db.add_all([
            _snapshot(
                snapshot_key="partial-mapped",
                run_id="partial-run",
                provider_team_id="1",
                provider_team_name="Arsenal",
                canonical_team_id=arsenal.id,
                season=season,
                scraped_at=now,
            ),
            _snapshot(
                snapshot_key="partial-unmapped",
                run_id="partial-run",
                provider_team_id="2",
                provider_team_name="Unknown FC",
                canonical_team_id=None,
                season=season,
                scraped_at=now,
            ),
            _snapshot(
                snapshot_key="stale-mls",
                run_id="stale-run",
                provider_team_id="10",
                provider_team_name="LA Galaxy",
                canonical_team_id=None,
                season=old_season,
                scraped_at=now - timedelta(days=2),
                league_key="usa.1",
                league_name="MLS",
            ),
        ])
        db.commit()

        partial = _coverage_by_name(api, "Premier League")
        stale = _coverage_by_name(api, "MLS")

        assert partial["provider_team_count"] == 2
        assert partial["identity_unmapped"] == 1
        assert partial["coverage_pct"] == 50.0
        assert partial["status"] == "partial"
        assert stale["latest_provider_season"] == old_season
        assert stale["provider_team_count"] == 0
        assert stale["status"] == "stale"
    finally:
        db.close()
        engine.dispose()


def test_tier_a_coverage_rejects_equal_counts_with_different_identities() -> None:
    api, db, engine = _client()
    try:
        season = canonical_season("Premier League")
        now = datetime(2026, 8, 25, 8, 0, 0)
        arsenal = TeamCanonical(canonical_name="Arsenal", country="England")
        chelsea = TeamCanonical(canonical_name="Chelsea", country="England")
        db.add_all([arsenal, chelsea])
        db.flush()
        db.add(TeamStats(
            team_name="Arsenal",
            canonical_team_id=arsenal.id,
            league="Premier League",
            season=season,
            ws_xg_per_match=1.8,
            ws_xga_per_match=0.9,
        ))
        db.add(_snapshot(
            snapshot_key="wrong-set",
            run_id="latest-run",
            provider_team_id="2",
            provider_team_name="Chelsea",
            canonical_team_id=chelsea.id,
            season=season,
            scraped_at=now,
        ))
        db.commit()

        coverage = _coverage_by_name(api, "Premier League")

        assert coverage["provider_team_count"] == coverage["logical_team_count"] == 1
        assert coverage["identity_unmapped"] == 0
        assert coverage["status"] == "partial"
    finally:
        db.close()
        engine.dispose()


def test_tier_a_coverage_reports_provider_name_conflict_and_missing_redirect() -> None:
    api, db, engine = _client()
    try:
        season = canonical_season("Premier League")
        now = datetime(2026, 8, 25, 8, 0, 0)
        antwerp = TeamCanonical(canonical_name="Royal Antwerp FC")
        legacy = TeamCanonical(canonical_name="Legacy Club", status="MERGED")
        db.add_all([antwerp, legacy])
        db.flush()
        db.add(TeamProviderId(
            canonical_team_id=antwerp.id,
            provider="whoscored",
            provider_team_id="752",
            provider_team_name="Royal Antwerp FC",
            status="AUTO_VERIFIED",
        ))
        db.add_all([
            TeamStats(
                team_name="Royal Antwerp FC",
                canonical_team_id=antwerp.id,
                league="Premier League",
                season=season,
                ws_xg_per_match=1.8,
                ws_xga_per_match=0.9,
            ),
            TeamStats(
                team_name="Legacy Club",
                canonical_team_id=legacy.id,
                league="Premier League",
                season=season,
                ws_xg_per_match=1.1,
                ws_xga_per_match=1.2,
            ),
            _snapshot(
                snapshot_key="conflict",
                run_id="latest-run",
                provider_team_id="752",
                provider_team_name="Royal Charleroi SC",
                canonical_team_id=antwerp.id,
                season=season,
                scraped_at=now,
            ),
            _snapshot(
                snapshot_key="legacy",
                run_id="latest-run",
                provider_team_id="legacy",
                provider_team_name="Legacy Club",
                canonical_team_id=legacy.id,
                season=season,
                scraped_at=now,
            ),
        ])
        db.commit()

        coverage = _coverage_by_name(api, "Premier League")

        assert coverage["identity_conflicts"] == 1
        assert coverage["merged_redirect_missing"] == 1
        assert coverage["status"] == "partial"
    finally:
        db.close()
        engine.dispose()
