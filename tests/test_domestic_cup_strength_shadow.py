from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core.prediction.domestic_cup_strength_shadow import build_strength_shadow
from backend.models.database import (
    Base,
    DomesticCupStrengthShadowResult,
    DomesticCupStrengthShadowSnapshot,
    Match,
)
from backend.services.domestic_cup_input_scope import resolve_prediction_input_scope
from backend.services.domestic_cup_strength_shadow_service import (
    persist_strength_shadow,
    settle_strength_shadow_snapshots,
)
from backend.services.match_competition_context import (
    MatchCompetitionContext,
    TeamCompetitionContext,
)


NOW = datetime(2026, 8, 25, 12, 0)
ARTIFACT = {
    "coefficient_version": "test_beta_v1",
    "status": "RESEARCH_ONLY",
    "beta_per_level": 0.1,
}


def _match(status="scheduled"):
    return Match(
        id=49185, home_team="Blackpool", away_team="Lincoln City",
        home_canonical_team_id=444, away_canonical_team_id=917,
        league="Carabao Cup", season="2026-2027",
        match_date=NOW + timedelta(days=1), status=status,
    )


def _context(home_level=3, away_level=2):
    return MatchCompetitionContext(
        match_id=49185, competition_key="Carabao Cup",
        season_key="2026-2027", country_code="ENG",
        home=TeamCompetitionContext(
            444, "League One", home_level, "team_stats_current_season", "2026-2027"),
        away=TeamCompetitionContext(
            917, "Championship", away_level, "team_stats_current_season", "2026-2027"),
        division_gap=abs(home_level - away_level),
        higher_division_side="AWAY" if away_level < home_level else "SAME",
        round_name="Second Round", round_number=2,
        tie_format="SINGLE_LEG", leg_number=None, venue_mode="HOME",
        resolution_status="READY", observed_at=NOW,
    )


def _shadow(match=None, context=None, poisson=None):
    match = match or _match()
    context = context or _context()
    scope = resolve_prediction_input_scope(
        match, context, default_season="2026-2027", mode="active")
    return build_strength_shadow(
        input_scope=scope,
        competition_context=context.to_dict(),
        production_poisson=poisson or {
            "lambda_home": 1.4, "lambda_away": 1.1,
            "p1x2": {"home": 43.0, "draw": 28.0, "away": 29.0},
        },
        kickoff_at=match.match_date,
        captured_at=NOW,
        artifact=ARTIFACT,
    )


def test_shadow_changes_only_detached_counterfactual():
    poisson = {
        "lambda_home": 1.4, "lambda_away": 1.1,
        "p1x2": {"home": 43.0, "draw": 28.0, "away": 29.0},
    }
    before = deepcopy(poisson)

    shadow = _shadow(poisson=poisson)

    assert poisson == before
    assert shadow["eligible"] is True
    assert shadow["production_effect"] == "NONE"
    assert shadow["candidate_lambda"]["home"] < 1.4
    assert shadow["candidate_lambda"]["away"] > 1.1
    assert shadow["features"]["signed_gap_home"] == -1
    assert shadow["features"]["signed_gap_away"] == 1


def test_same_division_and_post_kickoff_fail_closed():
    match = _match()
    context = _context(home_level=2, away_level=2)
    scope = resolve_prediction_input_scope(
        match, context, default_season="2026-2027", mode="active")

    shadow = build_strength_shadow(
        input_scope=scope,
        competition_context=context.to_dict(),
        production_poisson={"lambda_home": 1.4, "lambda_away": 1.1},
        kickoff_at=match.match_date,
        captured_at=match.match_date + timedelta(seconds=1),
        artifact=ARTIFACT,
    )

    assert shadow["eligible"] is False
    assert "CROSS_DIVISION_GAP_REQUIRED" in shadow["reason_codes"]
    assert "PRE_KICKOFF_CAPTURE_REQUIRED" in shadow["reason_codes"]
    assert shadow["candidate_lambda"] is None


def test_shadow_candidate_uses_the_selected_format_family_profile():
    context = _context()
    context = MatchCompetitionContext(
        **{
            **context.__dict__,
            "format_family": "ENGLAND_LEAGUE_CUP",
        }
    )
    artifact = {
        "coefficient_version": "profile-test-v1",
        "status": "SHADOW",
        "profile_schema_version": 1,
        "beta_per_level": 0.05,
        "profiles": {
            "competitions": {},
            "format_families": {
                "ENGLAND_LEAGUE_CUP": {
                    "profile_key": "ENGLAND_LEAGUE_CUP",
                    "status": "SHADOW",
                    "eligible": True,
                    "beta_per_level": 0.4,
                    "effects": {},
                },
            },
            "global": {
                "profile_key": "GLOBAL",
                "status": "SHADOW",
                "eligible": True,
                "beta_per_level": 0.05,
                "effects": {},
            },
        },
    }
    match = _match()
    scope = resolve_prediction_input_scope(
        match, context, default_season="2026-2027", mode="active",
    )

    shadow = build_strength_shadow(
        input_scope=scope,
        competition_context=context.to_dict(),
        production_poisson={"lambda_home": 1.4, "lambda_away": 1.1},
        kickoff_at=match.match_date,
        captured_at=NOW,
        artifact=artifact,
    )

    assert shadow["profile_selection"]["level"] == "FORMAT_FAMILY"
    assert shadow["candidate_lambda"] == {"home": 0.938, "away": 1.641}


def test_snapshot_is_idempotent_and_settlement_is_separate():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    match = _match()
    db.add(match)
    db.commit()
    shadow = _shadow(match=match)

    first = persist_strength_shadow(
        db, prediction_id="prediction-1", match=match, shadow=shadow,
        context_resolver_version="domestic_cup_context_v1",
    )
    second = persist_strength_shadow(
        db, prediction_id="prediction-1", match=match, shadow=shadow,
        context_resolver_version="domestic_cup_context_v1",
    )
    frozen = deepcopy(first.feature_snapshot_json)

    assert first.id == second.id
    assert db.query(DomesticCupStrengthShadowSnapshot).count() == 1
    match.status = "finished"
    match.home_score = 0
    match.away_score = 2
    db.commit()

    result = settle_strength_shadow_snapshots(db, match_id=match.id)

    db.refresh(first)
    assert result == {"settled": 1, "skipped": 0}
    assert first.feature_snapshot_json == frozen
    settled = db.query(DomesticCupStrengthShadowResult).one()
    assert settled.result_1x2 == "AWAY"
    assert settled.baseline_poisson_nll is not None
    assert settled.candidate_brier is not None
    assert settle_strength_shadow_snapshots(db, match_id=match.id) == {
        "settled": 0, "skipped": 0,
    }
    db.close()
