from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, MatchStatistics, TeamStats
from backend.services.prediction_service import PredictionService


CUTOFF = datetime(2026, 8, 25, 18, 45)
EVENT_CUTOFF = datetime(2026, 8, 26, 1, 45)
LEAGUE = "AsOf Test League"
SEASON = "2026-2027"


def _service():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    return engine, db, PredictionService(db, read_season=SEASON)


def test_match_xg_scraped_after_cutoff_is_not_available_to_fallback_or_blend():
    engine, db, service = _service()
    try:
        historical = Match(
            id=1,
            home_team="Home",
            away_team="Away",
            league=LEAGUE,
            season=SEASON,
            match_date=EVENT_CUTOFF - timedelta(days=2),
            status="finished",
            home_score=2,
            away_score=1,
            updated_at=CUTOFF - timedelta(days=1),
        )
        target = Match(
            id=2,
            home_team="Home",
            away_team="Target Away",
            league=LEAGUE,
            season=SEASON,
            match_date=EVENT_CUTOFF,
            status="scheduled",
        )
        db.add_all([
            historical,
            MatchStatistics(
                id=1,
                match_id=1,
                home_xg=9.0,
                away_xg=8.0,
                updated_at=CUTOFF + timedelta(seconds=1),
            ),
        ])
        db.commit()

        fallback = service._get_xg_from_match_stats(
            "Home",
            league=LEAGUE,
            season=SEASON,
            cutoff_at=EVENT_CUTOFF,
            available_as_of=CUTOFF,
        )
        match_count, rates = service._seasonal_observed_rates(
            target,
            "Home",
            SEASON,
            league=LEAGUE,
            available_as_of=CUTOFF,
        )

        assert fallback == {}
        assert match_count == 1, "known pre-kickoff result remains usable"
        assert rates["avg_goals_for"] == 2.0
        assert "xg_per_match" not in rates
    finally:
        db.close()
        engine.dispose()


def test_late_mutable_team_stats_cannot_form_league_reference_baselines():
    engine, db, service = _service()
    try:
        db.add_all([
            TeamStats(
                team_name=f"Team {index}",
                league=LEAGUE,
                season=SEASON,
                matches_played=10,
                xg_per_match=1.0,
                avg_goals_for=2.0,
                xga_home_pm=1.0,
                xga_away_pm=1.0,
                updated_at=CUTOFF + timedelta(seconds=index + 1),
            )
            for index in range(8)
        ])
        db.commit()
        home = {"xg_home_pm": 1.4, "xga_home_pm": 1.0}
        away = {"xg_away_pm": 1.1, "xga_away_pm": 1.0}

        assert service._compute_league_xg_efficiency(LEAGUE) == 2.0
        assert service._compute_adjusted_lambdas(home, away, LEAGUE)[0] is not None
        assert service._compute_league_xg_efficiency(
            LEAGUE, available_as_of=CUTOFF,
        ) is None
        assert service._compute_adjusted_lambdas(
            home, away, LEAGUE, available_as_of=CUTOFF,
        ) == (None, None)
    finally:
        db.close()
        engine.dispose()
