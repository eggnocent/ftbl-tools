import json

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models.database import Base, WhoScoredCompetition, WhoScoredStage, WhoScoredTeamStatsCanonical, WhoScoredTeamStatsRaw
from backend.services.whoscored_mapping_service import materialize_raw_canonical


def test_materialize_raw_whoscored_detailed_capture_is_idempotent():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add_all([
        WhoScoredCompetition(
            provider="whoscored", league_key_internal="bundesliga", season_id="2025-2026",
            region_id=81, tournament_id=3, tournament_name="Bundesliga", season_label="2025-2026",
        ),
        WhoScoredStage(
            provider="whoscored", league_key_internal="bundesliga", season_id="2025-2026",
            stage_id="24478", stage_name="Bundesliga 2025/2026", region_id=81, tournament_id=3,
        ),
        WhoScoredTeamStatsRaw(
            provider="whoscored", cache_key="raw-1", league_key_internal="bundesliga",
            season_id="2025-2026", stage_id="24478", scope="overall", category_key="tackles",
            rate_mode="per_game", team_id=33, team_name="Wolfsburg",
            raw_field_name="tackleTotalAttempted", raw_value=24.0,
            raw_payload=json.dumps({"teamId": 33, "teamName": "Wolfsburg", "apps": 34, "tackleTotalAttempted": 24.0}),
        ),
    ])
    db.commit()
    try:
        first = materialize_raw_canonical(db, league_key_internal="bundesliga", season_id="2025-2026", stage_id="24478")
        second = materialize_raw_canonical(db, league_key_internal="bundesliga", season_id="2025-2026", stage_id="24478")
        assert first["canonical_rows"] == 1
        assert second["canonical_rows"] == 1
        assert db.query(WhoScoredTeamStatsCanonical).filter_by(team_id=33, scope="overall").count() == 1
    finally:
        db.close()
        engine.dispose()
