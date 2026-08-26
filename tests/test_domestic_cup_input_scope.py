from __future__ import annotations

from datetime import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    Match,
    Standing,
    TeamAliasCanonical,
    TeamCanonical,
)
from backend.services.domestic_cup_input_scope import (
    load_scoped_team_history,
    resolve_prediction_input_scope,
)
from backend.services.match_competition_context import (
    MatchCompetitionContext,
    TeamCompetitionContext,
)
from backend.services.prediction_service import PredictionService


NOW = datetime(2026, 8, 25, 12, 0)


def _match(league="Carabao Cup", season="2026-2027"):
    return Match(
        id=49185,
        home_team="Blackpool",
        away_team="Lincoln City",
        home_canonical_team_id=444,
        away_canonical_team_id=917,
        league=league,
        season=season,
        match_date=NOW,
    )


def _side(parent, level, *, season="2026-2027", stale=False, ambiguous=()):
    return TeamCompetitionContext(
        canonical_team_id=444,
        parent_competition_key=parent,
        pyramid_level=level,
        evidence_source="team_stats_current_season",
        evidence_season=season,
        stale=stale,
        ambiguous_candidates=ambiguous,
    )


def _context(home=None, away=None, *, season="2026-2027"):
    return MatchCompetitionContext(
        match_id=49185,
        competition_key="Carabao Cup",
        season_key=season,
        country_code="ENG",
        home=home or _side("League One", 3),
        away=away or _side("Championship", 2),
        division_gap=1,
        higher_division_side="AWAY",
        round_name="Second Round",
        round_number=2,
        tie_format="SINGLE_LEG",
        leg_number=None,
        venue_mode="HOME",
        resolution_status="READY",
        observed_at=NOW,
    )


def test_match_49185_uses_each_current_parent_league():
    scope = resolve_prediction_input_scope(
        _match(), _context(), default_season="2026-2027", mode="active"
    )

    assert scope.home.competition_key == "League One"
    assert scope.away.competition_key == "Championship"
    assert scope.home.season_key == scope.away.season_key == "2026-2027"
    assert scope.home.uses_parent_league is True
    assert scope.away.uses_parent_league is True
    assert scope.production_effect == "HISTORY_AND_STANDINGS_ONLY"


def test_partial_context_is_resolved_independently_per_side():
    unresolved = _side(None, None)
    context = _context(away=unresolved)

    scope = resolve_prediction_input_scope(
        _match(), context, default_season="2026-2027", mode="active"
    )

    assert scope.home.competition_key == "League One"
    assert scope.away.competition_key == "Carabao Cup"
    assert scope.away.scope_source == "CUP_FALLBACK"
    assert scope.away.reason_codes == ("CUP_AWAY_INPUT_SCOPE_PARENT_UNRESOLVED",)


def test_stale_or_wrong_season_parent_fails_closed_to_cup():
    context = _context(
        home=_side("League One", 3, stale=True),
        away=_side("Championship", 2, season="2025-2026"),
    )

    scope = resolve_prediction_input_scope(
        _match(), context, default_season="2026-2027", mode="active"
    )

    assert scope.home.competition_key == "Carabao Cup"
    assert "CUP_HOME_INPUT_SCOPE_EVIDENCE_STALE" in scope.home.reason_codes
    assert scope.away.competition_key == "Carabao Cup"
    assert "CUP_AWAY_INPUT_SCOPE_SEASON_MISMATCH" in scope.away.reason_codes


def test_legacy_mode_is_an_explicit_per_side_rollback():
    scope = resolve_prediction_input_scope(
        _match(), _context(), default_season="2026-2027", mode="legacy"
    )

    assert scope.home.competition_key == "Carabao Cup"
    assert scope.away.competition_key == "Carabao Cup"
    assert scope.production_effect == "NONE"
    assert scope.home.reason_codes == ("CUP_HOME_INPUT_SCOPE_LEGACY_MODE",)


def test_regular_league_scope_is_unchanged():
    scope = resolve_prediction_input_scope(
        _match(league="Premier League"), None,
        default_season="2026-2027", mode="active",
    )

    assert scope.domestic_cup is False
    assert scope.home.competition_key == "Premier League"
    assert scope.away.scope_source == "MATCH_COMPETITION"
    assert scope.production_effect == "NONE"


def test_standing_lookup_is_parent_season_cutoff_and_identity_aware():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    db.add(TeamCanonical(id=444, canonical_name="Blackpool", country="England"))
    db.add(TeamAliasCanonical(
        canonical_team_id=444, alias="Blackpool FC", provider="espn"))
    db.add_all([
        Standing(
            league="League One", season="2025-2026", team_name="Blackpool FC",
            position=9, points=60, updated_at=datetime(2026, 5, 1)),
        Standing(
            league="League One", season="2026-2027", team_name="Blackpool FC",
            position=6, points=4, updated_at=datetime(2026, 8, 24)),
        Standing(
            league="League One", season="2026-2027", team_name="Blackpool FC",
            position=1, points=99, updated_at=datetime(2026, 8, 27)),
    ])
    db.commit()
    service = PredictionService(db)

    standing = service._get_standing(
        "Blackpool", "League One", season="2026-2027",
        canonical_team_id=444, cutoff_at=datetime(2026, 8, 25),
    )

    assert standing["position"] == 6
    assert standing["points"] == 4
    assert standing["source"]["team_name"] == "Blackpool FC"
    assert service._get_standing(
        "Blackpool", "League One", season="2026-2027",
        canonical_team_id=444, historical_strict=True,
    ) is None
    db.close()


def test_history_count_does_not_cross_season_or_cutoff():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    db.add_all([
        Match(
            id=1, home_team="Blackpool", away_team="A", league="League One",
            season="2025-2026", status="finished", home_score=1, away_score=0,
            match_date=datetime(2026, 5, 1)),
        Match(
            id=2, home_team="Blackpool", away_team="B", league="League One",
            season="2026-2027", status="finished", home_score=1, away_score=0,
            match_date=datetime(2026, 8, 20)),
        Match(
            id=3, home_team="C", away_team="Blackpool", league="League One",
            season="2026-2027", status="finished", home_score=0, away_score=1,
            match_date=datetime(2026, 8, 27)),
    ])
    db.commit()

    scope = resolve_prediction_input_scope(
        _match(league="League One"), None,
        default_season="2026-2027", mode="active",
    )
    history = load_scoped_team_history(
        db,
        team_name="Blackpool",
        side_scope=scope.home,
        cutoff_at=datetime(2026, 8, 25),
        venue="home",
    )

    assert history.sample_size == 1
    assert history.stats_updates["form"] == "W"
    db.close()
