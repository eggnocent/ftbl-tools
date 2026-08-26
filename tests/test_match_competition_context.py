from __future__ import annotations

from datetime import datetime, timedelta
import os
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.models.database import (
    Base,
    DomesticCupMatchStateObservation,
    Match,
    MatchCompetitionContext as MatchCompetitionContextRow,
    Standing,
    TeamCanonical,
    TeamStats,
)
from backend.services.match_competition_context import (
    build_prediction_cup_context,
    persist_match_competition_context,
    resolve_match_competition_context,
)
from backend.services.domestic_cup_match_state import persist_match_state_observation


NOW = datetime(2026, 8, 25, 12, 0, 0)


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    session.add_all([
        TeamCanonical(id=444, canonical_name="Blackpool", country="England"),
        TeamCanonical(id=917, canonical_name="Lincoln City", country="England"),
    ])
    session.commit()
    try:
        yield session
    finally:
        session.close()


def _cup_match(**overrides):
    values = {
        "id": 49185,
        "home_team": "Blackpool",
        "away_team": "Lincoln City",
        "home_canonical_team_id": 444,
        "away_canonical_team_id": 917,
        "league": "Carabao Cup",
        "league_id": "eng.league_cup",
        "season": "2026-2027",
        "match_date": NOW + timedelta(days=1),
        "status": "scheduled",
    }
    values.update(overrides)
    return Match(**values)


def _stat(team, canonical_id, league, season, mp, row_id):
    return TeamStats(
        id=row_id, team_name=team, canonical_team_id=canonical_id,
        league=league, season=season, matches_played=mp,
        xg_per_match=1.2, xga_per_match=1.1, updated_at=NOW - timedelta(hours=1),
    )


def test_match_49185_resolves_cross_division_single_leg_context(db):
    match = _cup_match()
    db.add(match)
    db.add_all([
        _stat("Blackpool", 444, "Carabao Cup", "2025-2026", 1, 1),
        _stat("Blackpool", 444, "League One", "2026-2027", 1, 2),
        _stat("Lincoln City", 917, "Championship", "2026-2027", 1, 3),
        Standing(league="League One", season="2026-2027", team_name="Blackpool",
                 position=6, matches_played=2, updated_at=NOW - timedelta(hours=1)),
        Standing(league="Championship", season="2026-2027", team_name="Lincoln City",
                 position=20, matches_played=2, updated_at=NOW - timedelta(hours=1)),
    ])
    db.commit()

    context = resolve_match_competition_context(
        db, match, as_of=NOW,
        provider_observation={"round_name": "Round 2", "neutral_site": False, "source": "espn"},
    )

    assert context is not None
    assert context.home.parent_competition_key == "League One"
    assert context.away.parent_competition_key == "Championship"
    assert context.home.pyramid_level == 3
    assert context.away.pyramid_level == 2
    assert context.division_gap == 1
    assert context.higher_division_side == "AWAY"
    assert context.round_number == 2
    assert context.tie_format == "SINGLE_LEG"
    assert context.venue_mode == "HOME"
    assert context.resolution_status == "READY"
    assert db.query(MatchCompetitionContextRow).count() == 0, "resolver must stay read-only"


def test_current_membership_beats_prior_division_and_match_count(db):
    match = _cup_match()
    db.add(match)
    db.add_all([
        _stat("Lincoln City", 917, "League One", "2025-2026", 46, 10),
        _stat("Lincoln City", 917, "Championship", "2026-2027", 1, 11),
        _stat("Blackpool", 444, "League One", "2026-2027", 1, 12),
    ])
    db.commit()

    context = resolve_match_competition_context(db, match, as_of=NOW)

    assert context.away.parent_competition_key == "Championship"
    assert context.away.team_stats_row_id == 11


def test_equal_sample_cup_row_never_defines_parent_membership(db):
    match = _cup_match()
    db.add(match)
    db.add_all([
        _stat("Blackpool", 444, "Carabao Cup", "2026-2027", 1, 20),
        _stat("Blackpool", 444, "League One", "2026-2027", 1, 21),
        _stat("Lincoln City", 917, "Championship", "2026-2027", 1, 22),
    ])
    db.commit()

    context = resolve_match_competition_context(db, match, as_of=NOW)

    assert context.home.parent_competition_key == "League One"
    assert context.home.team_stats_row_id == 21


def test_same_rank_conflict_is_ambiguous_instead_of_using_matches_played(db):
    match = _cup_match()
    db.add(match)
    db.add_all([
        _stat("Blackpool", 444, "League One", "2026-2027", 20, 30),
        _stat("Blackpool", 444, "Championship", "2026-2027", 1, 31),
        _stat("Lincoln City", 917, "Championship", "2026-2027", 1, 32),
    ])
    db.commit()

    context = resolve_match_competition_context(db, match, as_of=NOW)

    assert context.home.parent_competition_key is None
    assert context.home.ambiguous_candidates == ("Championship", "League One")
    assert "CUP_HOME_PARENT_COMPETITION_AMBIGUOUS" in context.reason_codes
    assert context.resolution_status == "UNRESOLVED"


def test_prior_season_fallback_is_explicitly_stale(db):
    match = _cup_match()
    db.add(match)
    db.add_all([
        _stat("Blackpool", 444, "League One", "2025-2026", 46, 40),
        _stat("Lincoln City", 917, "League One", "2025-2026", 46, 41),
    ])
    db.commit()

    context = resolve_match_competition_context(db, match, as_of=NOW)

    assert context.home.parent_competition_key == "League One"
    assert context.home.stale is True
    assert "CUP_HOME_PARENT_EVIDENCE_STALE" in context.reason_codes
    assert context.resolution_status == "PARTIAL"


def test_persistence_is_idempotent_and_updates_one_current_row(db):
    match = _cup_match()
    db.add(match)
    db.add_all([
        _stat("Blackpool", 444, "League One", "2026-2027", 1, 50),
        _stat("Lincoln City", 917, "Championship", "2026-2027", 1, 51),
    ])
    db.commit()

    first = persist_match_competition_context(
        db, match, as_of=NOW,
        provider_observation={"round_name": "Round 2", "neutral_site": False, "source": "espn"},
    )
    db.flush()
    second = persist_match_competition_context(db, match, as_of=NOW)
    db.commit()

    assert first is not None and second is not None
    assert db.query(MatchCompetitionContextRow).count() == 1
    row = db.query(MatchCompetitionContextRow).one()
    assert row.tie_format == "SINGLE_LEG"
    assert row.home_parent_competition_key == "League One"


def test_sparse_provider_refresh_preserves_richer_persisted_metadata(db):
    match = _cup_match()
    db.add(match)
    db.add_all([
        _stat("Blackpool", 444, "League One", "2026-2027", 1, 55),
        _stat("Lincoln City", 917, "Championship", "2026-2027", 1, 56),
    ])
    db.commit()
    persist_match_competition_context(
        db, match, as_of=NOW - timedelta(minutes=5),
        provider_observation={
            "round_name": "Second Round",
            "tie_format": "SINGLE_LEG",
            "neutral_site": False,
            "source": "espn_scoreboard",
        },
    )
    db.commit()

    refreshed = resolve_match_competition_context(
        db, match, as_of=NOW,
        provider_observation={
            "neutral_site": False,
            "source": "sofascore_fixture",
        },
    )

    assert refreshed.round_name == "Second Round"
    assert refreshed.round_number == 2
    assert refreshed.tie_format == "SINGLE_LEG"
    assert refreshed.venue_mode == "HOME"
    assert refreshed.observed_at == NOW
    assert refreshed.provenance["match_metadata_sources"] == [
        "sofascore_fixture", "espn_scoreboard",
    ]


def test_regular_league_is_not_applicable(db):
    match = _cup_match(id=60000, league="Premier League")
    db.add(match)
    db.commit()

    assert resolve_match_competition_context(db, match, as_of=NOW) is None


def test_provider_and_official_format_conflict_fails_closed(db):
    match = _cup_match(id=60001)
    db.add(match)
    db.add_all([
        _stat("Blackpool", 444, "League One", "2026-2027", 1, 60),
        _stat("Lincoln City", 917, "Championship", "2026-2027", 1, 61),
    ])
    db.commit()

    context = resolve_match_competition_context(
        db,
        match,
        as_of=NOW,
        provider_observation={
            "source": "provider_fixture",
            "round_name": "Semi-finals - 1st Leg",
            "tie_format": "SINGLE_LEG",
            "neutral_site": False,
        },
    )

    assert context is not None
    assert context.tie_format == "SINGLE_LEG", "provider evidence is retained for audit"
    assert context.format_resolution_status == "CONFLICT"
    assert context.resolution_status == "PARTIAL"
    assert "CUP_TIE_FORMAT_RULE_CONFLICT" in context.reason_codes


def test_single_leg_context_never_searches_or_labels_a_first_leg(db):
    match = _cup_match()
    db.add(match)
    db.add_all([
        _stat("Blackpool", 444, "League One", "2026-2027", 1, 70),
        _stat("Lincoln City", 917, "Championship", "2026-2027", 1, 71),
        Match(id=49100, home_team="Lincoln City", away_team="Blackpool",
              home_canonical_team_id=917, away_canonical_team_id=444,
              league="Carabao Cup", season="2026-2027", status="finished",
              match_date=match.match_date - timedelta(days=7), home_score=1, away_score=0),
    ])
    db.commit()
    context = resolve_match_competition_context(
        db, match, as_of=NOW,
        provider_observation={"round_name": "Round 2", "neutral_site": False},
    )

    legacy = build_prediction_cup_context(db, match, context)

    assert legacy["single_match"] is True
    assert legacy["first_leg"] is None
    assert legacy["aggregate"] is None


def test_two_leg_context_uses_same_season_canonical_pair_and_round(db):
    first = Match(
        id=70000, home_team="Blackpool", away_team="Lincoln City",
        home_canonical_team_id=444, away_canonical_team_id=917,
        league="Copa do Brasil", season="2026", status="finished",
        match_date=NOW - timedelta(days=7), home_score=1, away_score=0,
    )
    second = Match(
        id=70001, home_team="Lincoln City", away_team="Blackpool",
        home_canonical_team_id=917, away_canonical_team_id=444,
        league="Copa do Brasil", season="2026", status="scheduled",
        match_date=NOW + timedelta(days=1),
    )
    db.add_all([
        first, second,
        _stat("Blackpool", 444, "Brasileirão Série A", "2026", 10, 80),
        _stat("Lincoln City", 917, "Brasileirão Série A", "2026", 10, 81),
    ])
    db.commit()
    first_context = resolve_match_competition_context(
        db, first, as_of=NOW,
        provider_observation={
            "round_name": "Semi-finals - 1st Leg", "tie_format": "TWO_LEG",
            "neutral_site": False, "source": "espn",
        },
    )
    persist_match_competition_context(db, first, context=first_context)
    db.commit()
    second_context = resolve_match_competition_context(
        db, second, as_of=NOW,
        provider_observation={
            "round_name": "Semi-finals - 2nd Leg - Tied on aggregate", "tie_format": "TWO_LEG",
            "neutral_site": False, "source": "espn",
        },
    )

    legacy = build_prediction_cup_context(db, second, second_context)

    assert second_context.leg_number == 2
    assert legacy["single_match"] is False
    assert legacy["first_leg"]["home_team"] == "Blackpool"
    assert legacy["aggregate"] == {
        "home_agg_leg1": 0,
        "away_agg_leg1": 1,
        "leader": "away",
    }


def test_as_of_excludes_membership_observed_after_decision(db):
    match = _cup_match()
    db.add(match)
    late = _stat("Blackpool", 444, "League One", "2026-2027", 1, 60)
    late.updated_at = NOW + timedelta(hours=1)
    db.add_all([late, _stat("Lincoln City", 917, "Championship", "2026-2027", 1, 61)])
    db.commit()

    context = resolve_match_competition_context(db, match, as_of=NOW)

    assert context.home.parent_competition_key is None
    assert "CUP_HOME_PARENT_UNRESOLVED" in context.reason_codes


def test_calendar_cup_normalizes_legacy_split_season_for_parent_membership(db):
    match = Match(
        id=71000, home_team="Blackpool", away_team="Lincoln City",
        home_canonical_team_id=444, away_canonical_team_id=917,
        league="Copa do Brasil", season="2026-2027", status="scheduled",
        match_date=NOW + timedelta(days=1),
    )
    db.add_all([
        match,
        _stat("Blackpool", 444, "Brasileirão Série A", "2026", 10, 90),
        _stat("Lincoln City", 917, "Brasileirão Série A", "2026", 10, 91),
    ])
    db.commit()

    context = resolve_match_competition_context(db, match, as_of=NOW)

    assert context.season_key == "2026"
    assert context.home.parent_competition_key == "Brasileirão Série A"
    assert context.away.parent_competition_key == "Brasileirão Série A"


def test_resolver_reads_append_only_round_observation_before_as_of(db):
    match = _cup_match()
    db.add(match)
    db.add_all([
        _stat("Blackpool", 444, "League One", "2026-2027", 1, 100),
        _stat("Lincoln City", 917, "Championship", "2026-2027", 1, 101),
    ])
    db.commit()
    persist_match_state_observation(
        db, match,
        {
            "source": "espn_scoreboard",
            "provider_match_id": "401908122",
            "round_name": "Second Round",
            "neutral_site": False,
        },
        provider="espn",
        observed_at=NOW - timedelta(minutes=5),
    )
    db.commit()

    context = resolve_match_competition_context(db, match, as_of=NOW)

    assert context.round_name == "Second Round"
    assert context.round_number == 2
    assert context.tie_format == "SINGLE_LEG"
    assert context.venue_mode == "HOME"
    assert context.provenance["match_metadata_evidence_mode"] == "FORWARD_PIT"


def test_historical_replay_uses_late_static_metadata_only_as_reconstructed(db):
    match = _cup_match()
    db.add(match)
    db.add_all([
        _stat("Blackpool", 444, "League One", "2026-2027", 1, 110),
        _stat("Lincoln City", 917, "Championship", "2026-2027", 1, 111),
    ])
    db.commit()
    learned_after_cutoff = NOW + timedelta(minutes=5)
    persist_match_competition_context(
        db, match, as_of=learned_after_cutoff,
        provider_observation={
            "round_name": "Second Round",
            "neutral_site": False,
            "source": "espn_scoreboard",
        },
    )
    db.commit()

    context = resolve_match_competition_context(db, match, as_of=NOW)

    assert context.round_name == "Second Round"
    assert context.round_number == 2
    assert context.tie_format == "SINGLE_LEG"
    assert context.provenance["match_metadata_evidence_mode"] == "RECONSTRUCTED"
    assert "CUP_MATCH_METADATA_RECONSTRUCTED" in context.reason_codes
    assert context.resolution_status == "PARTIAL"
