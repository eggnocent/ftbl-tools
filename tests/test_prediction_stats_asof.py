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
            created_at=CUTOFF - timedelta(days=2),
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


def test_late_fixture_touch_does_not_hide_xg_observed_before_cutoff():
    """`Match.updated_at` is mutable, unlike the fixture's first observation.

    A later fixture sync must not erase the availability of statistics that
    were already ingested before the target prediction.  The actual
    Middlesbrough–Watford replay had precisely this shape.
    """
    engine, db, service = _service()
    try:
        historical = Match(
            id=10,
            home_team="Home",
            away_team="Away",
            league=LEAGUE,
            season=SEASON,
            match_date=EVENT_CUTOFF - timedelta(days=2),
            status="finished",
            home_score=2,
            away_score=1,
            created_at=CUTOFF - timedelta(days=2),
            # A later non-statistics sync touches this mutable field.
            updated_at=CUTOFF + timedelta(days=2),
        )
        target = Match(
            id=11,
            home_team="Home",
            away_team="Target Away",
            league=LEAGUE,
            season=SEASON,
            match_date=EVENT_CUTOFF,
            status="scheduled",
            created_at=CUTOFF - timedelta(days=1),
        )
        db.add_all([
            historical,
            MatchStatistics(
                id=10,
                match_id=10,
                home_xg=2.4,
                away_xg=0.7,
                updated_at=CUTOFF - timedelta(days=1),
            ),
        ])
        db.commit()

        fallback = service._get_xg_from_match_stats(
            "Home", league=LEAGUE, season=SEASON,
            cutoff_at=EVENT_CUTOFF, available_as_of=CUTOFF,
        )
        match_count, rates = service._seasonal_observed_rates(
            target, "Home", SEASON, league=LEAGUE, available_as_of=CUTOFF,
        )

        assert fallback["xg_per_match"] == 2.4
        assert fallback["xga_per_match"] == 0.7
        assert match_count == 1
        assert rates["xg_per_match"] == 2.4
    finally:
        db.close()
        engine.dispose()


def test_fixture_first_observed_after_cutoff_remains_ineligible():
    """Replacing mutable `updated_at` must not weaken the PIT boundary."""
    engine, db, service = _service()
    try:
        historical = Match(
            id=20,
            home_team="Home",
            away_team="Away",
            league=LEAGUE,
            season=SEASON,
            match_date=EVENT_CUTOFF - timedelta(days=2),
            status="finished",
            home_score=2,
            away_score=1,
            created_at=CUTOFF + timedelta(seconds=1),
            # Simulates an old mutable value restored by an import.
            updated_at=CUTOFF - timedelta(days=1),
        )
        target = Match(
            id=21,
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
                id=20, match_id=20, home_xg=9.0, away_xg=8.0,
                updated_at=CUTOFF - timedelta(days=1),
            ),
        ])
        db.commit()

        assert service._get_xg_from_match_stats(
            "Home", league=LEAGUE, season=SEASON,
            cutoff_at=EVENT_CUTOFF, available_as_of=CUTOFF,
        ) == {}
        assert service._seasonal_observed_rates(
            target, "Home", SEASON, league=LEAGUE, available_as_of=CUTOFF,
        )[0] == 0
    finally:
        db.close()
        engine.dispose()


def test_historical_fixture_season_overrides_current_read_season_for_pit_blend():
    """A historical replay must aggregate the fixture's own season.

    The runtime's current season can differ after a season rollover.  Using it
    here produces a zero-match aggregate even when the historical fixture's
    xG was available before kickoff.
    """
    engine, db, service = _service()
    try:
        target = Match(
            id=30,
            home_team="Home",
            away_team="Target Away",
            league=LEAGUE,
            season=SEASON,
            match_date=EVENT_CUTOFF,
            status="scheduled",
            created_at=CUTOFF - timedelta(days=1),
        )
        db.add(target)
        for index in range(3):
            match_id = 31 + index
            db.add(Match(
                id=match_id,
                home_team="Home",
                away_team=f"Away {index}",
                league=LEAGUE,
                season=SEASON,
                match_date=EVENT_CUTOFF - timedelta(days=6 + index),
                status="finished",
                home_score=2,
                away_score=1,
                created_at=CUTOFF - timedelta(days=7 + index),
                updated_at=CUTOFF + timedelta(days=1),
            ))
            db.add(MatchStatistics(
                id=match_id, match_id=match_id, home_xg=1.8, away_xg=0.9,
                updated_at=CUTOFF - timedelta(days=1),
            ))
        db.commit()

        # Model the real failure: system's current season differs from the
        # historical fixture season.
        service._resolve_season = lambda _league: "2099-2100"
        out = service._blend_one_early_season_stats(
            {"league": LEAGUE, "stats_source": LEAGUE, "matches_played": 3},
            target, "Home", None, available_as_of=CUTOFF,
        )

        assert out["seasonal_blend"]["current_completed_matches"] == 3
        assert out["xg_per_match"] == 1.8
        assert out["xga_per_match"] == 0.9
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
