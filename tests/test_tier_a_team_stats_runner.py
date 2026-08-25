from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.api.routes import canonical_season
from backend.models.database import (
    Base,
    TeamCanonical,
    TeamProviderId,
    TeamStatSnapshot,
    TeamStats,
    WhoScoredCompetition,
    WhoScoredStage,
)
from backend.services.tier_a_whoscored_service import TierAWhoScoredError


def test_runner_owns_one_league_fetch_validation_and_atomic_persist(monkeypatch) -> None:
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter
    from backend.services.tier_a_team_stats_runner import run_tier_a_team_stats

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    season = canonical_season("Premier League")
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
    db.add_all([
        TeamStats(team_name="Alpha", league="Premier League", season=season),
        TeamStats(team_name="Beta", league="Premier League", season=season),
    ])
    db.commit()
    records = [
        {"scope": "Overall", "team_id": 101, "team_name": "Alpha", "xg_pm": 1.7, "xga_pm": 1.1, "apps": 3},
        {"scope": "Overall", "team_id": 102, "team_name": "Beta", "xg_pm": 1.3, "xga_pm": 1.2, "apps": 3},
    ]
    monkeypatch.setattr(
        WhoScoredTeamStatsAdapter,
        "fetch",
        lambda _self, **_kwargs: records,
    )
    try:
        result = run_tier_a_team_stats(
            db,
            "eng.1",
            scopes=("Overall",),
            scrape_job_id=417,
        )

        assert result["league_key"] == "eng.1"
        assert result["target_season"] == season
        assert result["provider_season"] == season
        assert result["n_teams"] == 2
        assert result["saved_teams"] == 2
        assert result["snapshot_count"] == 2
        assert result["persisted"]["snapshots"]["persisted"] == 2
        assert result["records"] is records
        snapshots = db.query(TeamStatSnapshot).all()
        assert len(snapshots) == 2
        assert {snapshot.scrape_job_id for snapshot in snapshots} == {417}
    finally:
        db.close()
        engine.dispose()


def test_runner_rolls_back_team_stats_when_provider_identity_conflicts(monkeypatch) -> None:
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter
    from backend.services.tier_a_team_stats_runner import run_tier_a_team_stats

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    season = canonical_season("Premier League")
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
    antwerp = TeamCanonical(canonical_name="Royal Antwerp FC")
    charleroi = TeamCanonical(canonical_name="Royal Charleroi SC")
    db.add_all([antwerp, charleroi])
    db.flush()
    db.add(TeamProviderId(
        canonical_team_id=antwerp.id,
        provider="whoscored",
        provider_team_id="752",
        provider_team_name="Royal Antwerp FC",
        status="AUTO_VERIFIED",
    ))
    db.add(TeamStats(
        team_name="Royal Charleroi SC",
        canonical_team_id=charleroi.id,
        league="Premier League",
        season=season,
    ))
    db.commit()
    monkeypatch.setattr(
        WhoScoredTeamStatsAdapter,
        "fetch",
        lambda _self, **_kwargs: [{
            "scope": "Overall",
            "team_id": 752,
            "team_name": "Royal Charleroi SC",
            "xg_pm": 1.7,
            "xga_pm": 1.1,
            "apps": 3,
        }],
    )
    try:
        with pytest.raises(TierAWhoScoredError) as error:
            run_tier_a_team_stats(db, "eng.1", scopes=("Overall",))

        assert error.value.code == "PROVIDER_IDENTITY_CONFLICT"
        row = db.query(TeamStats).one()
        assert row.ws_xg_per_match is None
        assert row.ws_xga_per_match is None
        assert db.query(TeamStatSnapshot).count() == 0
    finally:
        db.close()
        engine.dispose()
