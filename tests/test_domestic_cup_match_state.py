from __future__ import annotations

from datetime import datetime, timedelta
import os
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.models.database import Base, DomesticCupMatchStateObservation, Match
from backend.services.domestic_cup_match_state import (
    persist_match_state_observation,
    resolve_domestic_cup_match_state,
)
from backend.services.match_competition_context import (
    MatchCompetitionContext,
    TeamCompetitionContext,
    persist_match_competition_context,
)


NOW = datetime(2026, 8, 26, 12, 0)


@pytest.fixture()
def db(monkeypatch):
    monkeypatch.setenv("DOMESTIC_CUP_MATCH_STATE_SHADOW_MODE", "capture")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def _match(match_id: int = 100, **overrides) -> Match:
    values = {
        "id": match_id,
        "home_team": "Home FC",
        "away_team": "Away FC",
        "home_canonical_team_id": 10,
        "away_canonical_team_id": 20,
        "league": "Copa do Brasil",
        "season": "2026",
        "match_date": NOW + timedelta(days=1),
        "status": "scheduled",
    }
    values.update(overrides)
    return Match(**values)


def _context(match: Match, *, leg: int | None, tie: str = "TWO_LEG", venue="HOME"):
    return MatchCompetitionContext(
        match_id=match.id,
        competition_key=match.league,
        season_key=match.season,
        country_code="BRA",
        home=TeamCompetitionContext(
            match.home_canonical_team_id, "Brasileirão", 1, "test", match.season,
        ),
        away=TeamCompetitionContext(
            match.away_canonical_team_id, "Brasileirão", 1, "test", match.season,
        ),
        division_gap=0,
        higher_division_side="SAME",
        round_name=f"Semi-finals - {leg}nd Leg" if leg == 2 else "Semi-finals - 1st Leg",
        round_number=None,
        tie_format=tie,
        leg_number=leg,
        venue_mode=venue,
        resolution_status="READY",
        stage_code="KNOCKOUT",
        round_code="SEMI_FINALS",
        tie_id="dcup_test_tie",
        format_family="test",
        format_resolution_status="READY",
        parent_resolution_status="READY",
        observed_at=NOW,
    )


def test_observation_persistence_is_idempotent(db):
    match = _match()
    db.add(match)
    db.commit()
    evidence = {
        "source": "espn_scoreboard",
        "round_name": "Semi-finals - 2nd Leg",
        "leg_number": 2,
        "tie_format": "TWO_LEG",
        "neutral_site": False,
    }

    first = persist_match_state_observation(
        db, match, evidence, provider="espn", observed_at=NOW,
    )
    second = persist_match_state_observation(
        db, match, evidence, provider="espn", observed_at=NOW,
    )

    assert first is not None and second is not None
    assert first.id == second.id
    assert db.query(DomesticCupMatchStateObservation).count() == 1
    assert first.venue_mode == "HOME"
    assert first.evidence_mode == "FORWARD_PIT"


def test_round_number_only_is_canonicalized_and_gets_versioned_cup_format(db):
    match = _match(109, league="Carabao Cup", season="2026-2027")
    db.add(match)
    db.commit()

    row = persist_match_state_observation(
        db,
        match,
        {
            "source": "sofascore_fixture",
            "round_number": 2,
            "neutral_site": False,
        },
        provider="sofascore",
        observed_at=NOW,
    )

    assert row is not None
    assert row.round_name == "Round 2"
    assert row.round_number == 2
    assert row.tie_format == "SINGLE_LEG"
    assert row.venue_mode == "HOME"
    assert row.provenance_json["format_rule_source"] == "domestic_cup_formats_v1"
    assert row.format_resolution_status == "READY"
    assert row.format_rule_checksum


def test_single_leg_and_neutral_state_come_from_canonical_context(db):
    match = _match(101, league="Carabao Cup", season="2026-2027")
    context = _context(match, leg=None, tie="SINGLE_LEG", venue="NEUTRAL")
    db.add(match)
    db.commit()

    state = resolve_domestic_cup_match_state(db, match, context, as_of=NOW)

    assert state is not None
    assert state.tie_state == "SINGLE_LEG"
    assert state.venue_mode == "NEUTRAL"
    assert state.resolution_status == "READY"
    assert state.provenance["production_effect"] == "NONE"


def test_provider_conflict_fails_closed_instead_of_using_context(db):
    match = _match(102)
    context = _context(match, leg=2)
    db.add(match)
    db.commit()
    persist_match_state_observation(
        db, match,
        {"source": "espn", "tie_format": "TWO_LEG", "leg_number": 2,
         "venue_mode": "HOME", "round_name": "Semi-finals - 2nd Leg"},
        provider="espn", observed_at=NOW - timedelta(minutes=2),
    )
    persist_match_state_observation(
        db, match,
        {"source": "sofascore", "tie_format": "SINGLE_LEG",
         "venue_mode": "HOME", "round_name": "Semi-finals"},
        provider="sofascore", observed_at=NOW - timedelta(minutes=1),
    )
    db.commit()

    state = resolve_domestic_cup_match_state(db, match, context, as_of=NOW)

    assert state is not None
    assert state.tie_state == "UNKNOWN"
    assert state.tie_format == "UNKNOWN"
    assert "CUP_MATCH_STATE_PROVIDER_TIE_FORMAT_CONFLICT" in state.reason_codes


def test_equivalent_provider_round_labels_do_not_create_false_conflict(db):
    match = _match(107)
    context = _context(match, leg=2)
    db.add(match)
    db.commit()
    for provider, round_name in (
        ("espn", "Semi-finals - 2nd Leg"),
        ("sofascore", "Semi finals"),
    ):
        persist_match_state_observation(
            db,
            match,
            {
                "source": provider,
                "tie_format": "TWO_LEG",
                "leg_number": 2,
                "venue_mode": "HOME",
                "round_name": round_name,
            },
            provider=provider,
            observed_at=NOW - timedelta(minutes=1),
        )
    db.commit()

    state = resolve_domestic_cup_match_state(db, match, context, as_of=NOW)

    assert state is not None
    assert "CUP_MATCH_STATE_PROVIDER_ROUND_CONFLICT" not in state.reason_codes
    assert state.tie_state == "TWO_LEG_SECOND_AGGREGATE_UNAVAILABLE"


def test_sparse_provider_refresh_retains_latest_known_field_value(db):
    match = _match(108)
    context = _context(match, leg=1)
    db.add(match)
    db.commit()
    persist_match_state_observation(
        db,
        match,
        {
            "source": "espn",
            "tie_format": "TWO_LEG",
            "leg_number": 1,
            "venue_mode": "HOME",
            "round_name": "Semi-finals - 1st Leg",
        },
        provider="espn",
        observed_at=NOW - timedelta(minutes=2),
    )
    persist_match_state_observation(
        db,
        match,
        {"source": "espn", "venue_mode": "HOME"},
        provider="espn",
        observed_at=NOW - timedelta(minutes=1),
    )
    db.commit()

    state = resolve_domestic_cup_match_state(db, match, context, as_of=NOW)

    assert state is not None
    assert state.tie_format == "TWO_LEG"
    assert state.leg_number == 1
    assert state.tie_state == "TWO_LEG_FIRST"


def test_sparse_forward_refresh_cannot_upgrade_reconstructed_fields_to_pit(db):
    match = _match(110)
    context = _context(match, leg=1)
    db.add(match)
    db.commit()
    persist_match_state_observation(
        db,
        match,
        {
            "source": "espn",
            "tie_format": "TWO_LEG",
            "leg_number": 1,
            "venue_mode": "HOME",
            "round_name": "Semi-finals - 1st Leg",
        },
        provider="espn",
        evidence_mode="RECONSTRUCTED",
        observed_at=NOW - timedelta(minutes=2),
    )
    persist_match_state_observation(
        db,
        match,
        {"source": "espn", "venue_mode": "HOME"},
        provider="espn",
        evidence_mode="FORWARD_PIT",
        observed_at=NOW - timedelta(minutes=1),
    )
    db.commit()

    state = resolve_domestic_cup_match_state(db, match, context, as_of=NOW)

    assert state is not None
    assert state.tie_state == "TWO_LEG_FIRST"
    assert state.evidence_mode == "RECONSTRUCTED"


def test_second_leg_aggregate_requires_exact_canonical_first_leg(db):
    first = _match(
        103,
        home_team="Away FC",
        away_team="Home FC",
        home_canonical_team_id=20,
        away_canonical_team_id=10,
        match_date=NOW - timedelta(days=7),
        status="finished",
        home_score=2,
        away_score=0,
    )
    second = _match(104)
    first_context = _context(first, leg=1)
    second_context = _context(second, leg=2)
    db.add_all([first, second])
    db.commit()
    persist_match_competition_context(db, first, context=first_context)
    db.commit()

    state = resolve_domestic_cup_match_state(db, second, second_context, as_of=NOW)

    assert state is not None
    assert state.tie_state == "TWO_LEG_SECOND_AWAY_LEADS"
    assert state.first_leg_match_id == first.id
    assert state.aggregate_home == 0
    assert state.aggregate_away == 2


def test_second_leg_never_pairs_by_team_name_fallback(db):
    first = _match(
        105,
        home_team="Away FC",
        away_team="Home FC",
        home_canonical_team_id=None,
        away_canonical_team_id=None,
        match_date=NOW - timedelta(days=7),
        status="finished",
        home_score=1,
        away_score=0,
    )
    second = _match(
        106, home_canonical_team_id=None, away_canonical_team_id=None,
    )
    first_context = _context(first, leg=1)
    second_context = _context(second, leg=2)
    db.add_all([first, second])
    db.commit()
    persist_match_competition_context(db, first, context=first_context)
    db.commit()

    state = resolve_domestic_cup_match_state(db, second, second_context, as_of=NOW)

    assert state is not None
    assert state.tie_state == "TWO_LEG_SECOND_AGGREGATE_UNAVAILABLE"
    assert state.resolution_status == "PARTIAL"
    assert state.is_known is False
    assert "CUP_MATCH_STATE_CANONICAL_PAIR_REQUIRED" in state.reason_codes
