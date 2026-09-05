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


@pytest.mark.parametrize("existing_team_stats", [True, False])
def test_runner_owns_one_league_fetch_validation_and_atomic_persist(monkeypatch, existing_team_stats) -> None:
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
    if existing_team_stats:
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
        assert db.query(TeamStats).count() == 2
        if not existing_team_stats:
            for row in db.query(TeamStats):
                assert row.matches_played == 3
                assert row.wins is None
                assert row.goals_against is None
                assert row.xg_per_match is None
                assert row.ws_xg_per_match is not None
        current_ids = {row.id for row in db.query(TeamStats)}
        second = run_tier_a_team_stats(db, "eng.1", scopes=("Overall",))
        assert second["saved_teams"] == 2
        assert second["persisted"]["created_rows"] == 0
        assert {row.id for row in db.query(TeamStats)} == current_ids
    finally:
        db.close()
        engine.dispose()


@pytest.mark.parametrize("linked_row", [True, False])
def test_compatibility_writer_matches_verified_provider_id_before_fuzzy_name(linked_row):
    from backend.services.tier_a_team_stats_runner import save_whoscored_team_stats_club
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, autoflush=False)() as db:
        club = TeamCanonical(canonical_name="York City")
        db.add(club)
        db.flush()
        db.add(TeamProviderId(canonical_team_id=club.id, provider="whoscored",
            provider_team_id="100", provider_team_name="York", status="AUTO_VERIFIED"))
        db.add(TeamStats(team_name="York City", league="League Two", season="2026-2027",canonical_team_id=club.id if linked_row else None))
        db.commit()
        result = save_whoscored_team_stats_club(db,[{"scope":"Overall","team_id":100,
            "team_name":"York","xg_pm":1.2,"xga_pm":1.1,"apps":4}],"League Two","2026-2027")
        assert result["saved_teams"] == 1
        assert result["unmatched"] == []
        assert db.query(TeamStats).one().ws_xg_per_match == pytest.approx(1.2)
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
