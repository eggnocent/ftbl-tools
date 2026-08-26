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
    Match,
    MatchCompetitionObservation,
    TeamCanonical,
)
from backend.core.competition_formats import resolve_competition_code
from backend.services.competition_state import (
    capture_competition_observation,
    resolve_competition_match_state,
)


NOW = datetime(2026, 8, 26, 12, 0)


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    session.add_all([
        TeamCanonical(id=10, canonical_name="Alpha"),
        TeamCanonical(id=20, canonical_name="Beta"),
        TeamCanonical(id=30, canonical_name="Gamma"),
    ])
    session.commit()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _match(match_id: int, home_id: int = 10, away_id: int = 20, **overrides) -> Match:
    values = {
        "id": match_id,
        "home_team": f"Team {home_id}",
        "away_team": f"Team {away_id}",
        "home_canonical_team_id": home_id,
        "away_canonical_team_id": away_id,
        "league": "Champions League",
        "league_id": "uefa.champions",
        "season": "2026-2027",
        "match_date": NOW + timedelta(days=7),
        "status": "scheduled",
    }
    values.update(overrides)
    return Match(**values)


def _capture(db, match, *, observed_at=NOW, provider="espn", **values):
    payload = {
        "provider": provider,
        "source": f"{provider}_test",
        "provider_match_id": f"{provider}-{match.id}",
        "competition_code": resolve_competition_code(match.league),
        "season_key": "2026-2027",
        "observed_at": observed_at,
        "evidence_mode": "FORWARD_PIT",
    }
    payload.update(values)
    return capture_competition_observation(db, match, payload)


def test_capture_is_idempotent_and_append_only(db):
    match = _match(1)
    db.add(match)
    db.commit()
    kwargs = {
        "stage_code": "LEAGUE_PHASE",
        "round_code": "LEAGUE_PHASE",
        "matchday_number": 1,
    }

    first = _capture(db, match, **kwargs)
    second = _capture(db, match, **kwargs)

    assert first.captured and second.captured and second.already_present
    assert first.observation_id == second.observation_id
    assert db.query(MatchCompetitionObservation).count() == 1
    row = db.query(MatchCompetitionObservation).one()
    row.round_code = "FINAL"
    with pytest.raises(ValueError, match="append-only"):
        db.flush()
    db.rollback()


def test_sparse_refresh_preserves_prior_fields_and_forward_beats_reconstruction(db):
    match = _match(2)
    db.add(match)
    db.commit()
    _capture(
        db, match, observed_at=NOW - timedelta(hours=2),
        stage_code="LEAGUE_PHASE", round_code="LEAGUE_PHASE",
    )
    _capture(
        db, match, observed_at=NOW - timedelta(hours=1), neutral_site=False,
    )
    _capture(
        db, match, provider="reconstruction", observed_at=NOW - timedelta(minutes=30),
        evidence_mode="RECONSTRUCTED", stage_code="KNOCKOUT_PHASE",
        round_code="FINAL",
    )

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state is not None
    assert state.stage_code == "LEAGUE_PHASE"
    assert state.round_code == "LEAGUE_PHASE"
    assert state.match_format == "LEAGUE_SINGLE_MATCH"
    assert state.tie_id is None and state.leg_number is None
    assert state.prediction_eligible is True


def test_cross_provider_structured_conflict_fails_closed(db):
    match = _match(3)
    db.add(match)
    db.commit()
    _capture(db, match, stage_code="LEAGUE_PHASE", round_code="LEAGUE_PHASE")
    _capture(
        db, match, provider="sofascore",
        stage_code="KNOCKOUT_PHASE", round_code="FINAL",
    )

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state is not None
    assert state.resolution_status == "CONFLICT"
    assert state.prediction_eligible is False
    assert "COMP_STATE_PROVIDER_CONFLICT" in state.reason_codes


def test_ambiguous_bare_playoffs_never_guess_stage(db):
    match = _match(4)
    db.add(match)
    db.commit()
    _capture(db, match, round_name="Play-offs")

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state is not None
    assert state.stage_code is None and state.round_code is None
    assert "COMP_STATE_AMBIGUOUS_PLAY_OFF" in state.reason_codes


def test_final_is_single_neutral_and_extra_time_eligible(db):
    match = _match(5)
    db.add(match)
    db.commit()
    _capture(db, match, stage_code="KNOCKOUT_PHASE", round_code="FINAL")

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state is not None
    assert state.match_format == "SINGLE_LEG_FINAL"
    assert state.neutral_site is True
    assert state.nominal_home_only is True
    assert state.tie_id is None and state.leg_number is None
    assert state.extra_time_eligible and state.penalties_eligible


def test_exact_tie_identity_orients_first_leg_aggregate_for_second_leg(db):
    first = _match(
        10, 10, 20, match_date=NOW - timedelta(days=7), status="finished",
        home_score=2, away_score=1,
    )
    second = _match(11, 20, 10, match_date=NOW + timedelta(days=1))
    db.add_all([first, second])
    db.commit()
    _capture(
        db, first, observed_at=NOW - timedelta(days=6),
        stage_code="KNOCKOUT_PHASE", round_code="ROUND_OF_16", leg_number=1,
        match_status="finished", regulation_home_score=2,
        regulation_away_score=1, result_period_status="REGULATION_90",
    )
    _capture(
        db, second, observed_at=NOW - timedelta(days=2),
        stage_code="KNOCKOUT_PHASE", round_code="ROUND_OF_16", leg_number=2,
        match_status="scheduled",
    )

    state = resolve_competition_match_state(db, second, as_of_utc=NOW)

    assert state is not None
    assert state.resolution_status == "READY"
    assert state.tie_id is not None and state.leg_number == 2
    assert state.first_leg_match_id == first.id
    assert state.aggregate_home_before == 1
    assert state.aggregate_away_before == 2
    assert state.away_goals_applies is False
    assert state.extra_time_eligible is True


def test_benfica_style_league_meeting_is_not_first_leg_for_knockout(db):
    league_match = _match(
        10449, match_date=datetime(2026, 1, 29), status="finished",
        home_score=4, away_score=2,
    )
    playoff = _match(10462, match_date=datetime(2026, 2, 18))
    db.add_all([league_match, playoff])
    db.commit()
    _capture(
        db, league_match, observed_at=datetime(2026, 1, 30),
        season_key="2025-2026", stage_code="LEAGUE_PHASE",
        round_code="LEAGUE_PHASE", match_status="finished",
        regulation_home_score=4, regulation_away_score=2,
    )
    _capture(
        db, playoff, observed_at=datetime(2026, 2, 10),
        season_key="2025-2026", stage_code="KNOCKOUT_PHASE",
        round_code="KNOCKOUT_PHASE_PLAY_OFFS", leg_number=1,
    )

    state = resolve_competition_match_state(
        db, playoff, as_of_utc=datetime(2026, 2, 17),
    )

    assert state is not None
    assert state.leg_number == 1
    assert state.first_leg_match_id is None
    assert state.provenance["tie_member_match_ids"] == [10462]


def test_reconstructed_evidence_can_resolve_but_is_never_prediction_eligible(db):
    match = _match(20)
    db.add(match)
    db.commit()
    _capture(
        db, match, provider="reconstruction", evidence_mode="RECONSTRUCTED",
        stage_code="LEAGUE_PHASE", round_code="LEAGUE_PHASE",
    )

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state is not None and state.resolution_status == "READY"
    assert state.evidence_mode == "RECONSTRUCTED"
    assert state.prediction_eligible is False
    assert "COMP_STATE_RECONSTRUCTED_EVIDENCE_ONLY" in state.reason_codes


def test_observation_after_as_of_cannot_change_state(db):
    match = _match(21)
    db.add(match)
    db.commit()
    _capture(
        db, match, observed_at=NOW - timedelta(hours=1),
        stage_code="LEAGUE_PHASE", round_code="LEAGUE_PHASE",
    )
    _capture(
        db, match, provider="sofascore", observed_at=NOW + timedelta(hours=1),
        stage_code="KNOCKOUT_PHASE", round_code="FINAL",
    )

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state is not None and state.stage_code == "LEAGUE_PHASE"


def test_leg_is_inferred_only_from_two_exact_tie_members(db):
    first = _match(30, 10, 20, match_date=NOW - timedelta(days=7))
    second = _match(31, 20, 10, match_date=NOW + timedelta(days=1))
    db.add_all([first, second])
    db.commit()
    for match, observed in (
        (first, NOW - timedelta(days=8)),
        (second, NOW - timedelta(days=2)),
    ):
        _capture(
            db, match, observed_at=observed,
            stage_code="KNOCKOUT_PHASE", round_code="QUARTER_FINALS",
        )

    first_state = resolve_competition_match_state(db, first, as_of_utc=NOW)
    second_state = resolve_competition_match_state(db, second, as_of_utc=NOW)

    assert first_state and first_state.leg_number == 1
    assert second_state and second_state.leg_number == 2
    assert first_state.tie_id == second_state.tie_id


def test_missing_canonical_identity_blocks_tie_creation(db):
    match = _match(32, home_id=10, away_id=20)
    match.away_canonical_team_id = None
    db.add(match)
    db.commit()
    _capture(
        db, match, stage_code="KNOCKOUT_PHASE",
        round_code="ROUND_OF_16", leg_number=1,
    )

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state and state.tie_id is None
    assert state.resolution_status == "PARTIAL"
    assert "COMP_STATE_CANONICAL_TEAM_ID_REQUIRED" in state.reason_codes


def test_more_than_two_members_for_exact_tie_fails_closed(db):
    matches = [
        _match(40, 10, 20, match_date=NOW - timedelta(days=10)),
        _match(41, 20, 10, match_date=NOW - timedelta(days=3)),
        _match(42, 10, 20, match_date=NOW + timedelta(days=1)),
    ]
    db.add_all(matches)
    db.commit()
    for index, match in enumerate(matches):
        _capture(
            db, match, observed_at=NOW - timedelta(days=11 - index),
            stage_code="KNOCKOUT_PHASE", round_code="SEMI_FINALS",
        )

    state = resolve_competition_match_state(db, matches[-1], as_of_utc=NOW)

    assert state and state.resolution_status == "CONFLICT"
    assert "COMP_STATE_TIE_MEMBERSHIP_CONFLICT" in state.reason_codes


def test_explicit_single_leg_exception_has_no_fake_tie_or_leg(db):
    match = _match(50)
    db.add(match)
    db.commit()
    _capture(
        db, match, stage_code="QUALIFYING",
        round_code="THIRD_QUALIFYING_ROUND", tie_format="SINGLE_LEG",
    )

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state and state.match_format == "SINGLE_LEG_EXCEPTION"
    assert state.tie_id is None and state.leg_number is None
    assert state.extra_time_eligible and state.penalties_eligible


def test_reconstructed_first_leg_makes_second_leg_state_ineligible(db):
    first = _match(60, 10, 20, match_date=NOW - timedelta(days=7))
    second = _match(61, 20, 10, match_date=NOW + timedelta(days=1))
    db.add_all([first, second])
    db.commit()
    _capture(
        db, first, provider="reconstruction", evidence_mode="RECONSTRUCTED",
        observed_at=NOW - timedelta(days=6), stage_code="KNOCKOUT_PHASE",
        round_code="ROUND_OF_16", leg_number=1, match_status="finished",
        regulation_home_score=1, regulation_away_score=0,
    )
    _capture(
        db, second, observed_at=NOW - timedelta(days=2),
        stage_code="KNOCKOUT_PHASE", round_code="ROUND_OF_16", leg_number=2,
    )

    state = resolve_competition_match_state(db, second, as_of_utc=NOW)

    assert state and state.resolution_status == "READY"
    assert state.evidence_mode == "MIXED"
    assert state.prediction_eligible is False
    assert "COMP_STATE_RECONSTRUCTED_EVIDENCE_ONLY" in state.reason_codes


def test_structured_field_beats_newer_text_from_same_provider(db):
    match = _match(70)
    db.add(match)
    db.commit()
    _capture(
        db, match, observed_at=NOW - timedelta(hours=2),
        stage_code="LEAGUE_PHASE", round_code="LEAGUE_PHASE",
    )
    _capture(
        db, match, observed_at=NOW - timedelta(hours=1),
        round_name="Final",
    )

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state and state.stage_code == "LEAGUE_PHASE"
    assert state.round_code == "LEAGUE_PHASE"


def test_registry_and_provider_format_disagreement_is_conflict(db):
    match = _match(71)
    db.add(match)
    db.commit()
    _capture(
        db, match, stage_code="LEAGUE_PHASE", round_code="LEAGUE_PHASE",
        tie_format="TWO_LEG",
    )

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state and state.resolution_status == "CONFLICT"
    assert "COMP_STATE_FORMAT_HINT_CONFLICT" in state.reason_codes


def test_canonical_redirects_are_resolved_before_tie_hashing(db):
    legacy = TeamCanonical(id=11, canonical_name="Legacy Alpha", merged_into_canonical_id=10)
    first = _match(80, 11, 20, match_date=NOW - timedelta(days=7))
    second = _match(81, 20, 10, match_date=NOW + timedelta(days=1))
    db.add_all([legacy, first, second])
    db.commit()
    _capture(
        db, first, observed_at=NOW - timedelta(days=6),
        stage_code="KNOCKOUT_PHASE", round_code="QUARTER_FINALS", leg_number=1,
    )
    _capture(
        db, second, observed_at=NOW - timedelta(days=2),
        stage_code="KNOCKOUT_PHASE", round_code="QUARTER_FINALS", leg_number=2,
    )

    first_state = resolve_competition_match_state(db, first, as_of_utc=NOW)
    second_state = resolve_competition_match_state(db, second, as_of_utc=NOW)

    assert first_state and second_state
    assert first_state.tie_id == second_state.tie_id
    assert sorted(second_state.provenance["tie_member_match_ids"]) == [80, 81]


def test_structured_leg_numbers_outrank_fixture_date_order(db):
    provider_leg_two = _match(90, 10, 20, match_date=NOW - timedelta(days=8))
    provider_leg_one = _match(91, 20, 10, match_date=NOW - timedelta(days=7))
    db.add_all([provider_leg_two, provider_leg_one])
    db.commit()
    _capture(
        db, provider_leg_two, observed_at=NOW - timedelta(days=9),
        stage_code="KNOCKOUT_PHASE", round_code="SEMI_FINALS", leg_number=2,
    )
    _capture(
        db, provider_leg_one, observed_at=NOW - timedelta(days=9),
        stage_code="KNOCKOUT_PHASE", round_code="SEMI_FINALS", leg_number=1,
    )

    state = resolve_competition_match_state(db, provider_leg_one, as_of_utc=NOW)

    assert state and state.leg_number == 1
    assert "COMP_STATE_TIE_MEMBERSHIP_CONFLICT" not in state.reason_codes


def test_illegal_qualifying_path_is_preserved_as_provider_conflict(db):
    match = _match(100, league="Europa League", league_id="uefa.europa")
    db.add(match)
    db.commit()
    _capture(
        db, match, stage_code="QUALIFYING",
        round_code="QUALIFYING_PLAY_OFFS", qualifying_path="MAIN",
    )

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state and state.resolution_status == "CONFLICT"
    assert "COMP_STATE_PROVIDER_CONFLICT" in state.reason_codes


def test_league_matchday_is_validated_against_competition_rules(db):
    match = _match(101, league="Conference League", league_id="uefa.europa.conf")
    db.add(match)
    db.commit()
    _capture(
        db, match, stage_code="LEAGUE_PHASE", round_code="LEAGUE_PHASE",
        matchday_number=7,
    )

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state and state.resolution_status == "CONFLICT"
    assert "COMP_STATE_MATCHDAY_INVALID" in state.reason_codes


def test_final_registry_overrides_but_flags_provider_non_neutral_claim(db):
    match = _match(102)
    db.add(match)
    db.commit()
    _capture(
        db, match, stage_code="KNOCKOUT_PHASE", round_code="FINAL",
        neutral_site=False,
    )

    state = resolve_competition_match_state(db, match, as_of_utc=NOW)

    assert state and state.neutral_site is True
    assert state.resolution_status == "CONFLICT"
    assert "COMP_STATE_NEUTRAL_SITE_CONFLICT" in state.reason_codes
