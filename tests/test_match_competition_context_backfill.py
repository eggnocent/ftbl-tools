from __future__ import annotations

from datetime import datetime
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.models.database import Base, Match, MatchCompetitionContext, TeamStats
from backend.tools.backfill_match_competition_context import (
    BackfillFilters,
    backfill_match_competition_contexts,
)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)()


def _seed(db):
    db.add(Match(
        id=49185, home_team="Blackpool", away_team="Lincoln City",
        home_canonical_team_id=444, away_canonical_team_id=917,
        league="Carabao Cup", season="2026-2027",
        match_date=datetime(2026, 8, 26), status="scheduled",
    ))
    db.add_all([
        TeamStats(id=1, team_name="Blackpool", canonical_team_id=444,
                  league="League One", season="2026-2027", matches_played=1),
        TeamStats(id=2, team_name="Lincoln City", canonical_team_id=917,
                  league="Championship", season="2026-2027", matches_played=1),
    ])
    db.commit()


def test_dry_run_writes_nothing():
    db = _session()
    _seed(db)

    result = backfill_match_competition_contexts(db, apply=False)

    assert result["mode"] == "dry-run"
    assert result["processed"] == 1
    assert result["persisted"] == 0
    assert db.query(MatchCompetitionContext).count() == 0


def test_dry_run_does_not_rollback_callers_unrelated_pending_work():
    db = _session()
    _seed(db)
    pending = Match(
        id=60000, home_team="Arsenal", away_team="Chelsea",
        league="Premier League", season="2026-2027", status="scheduled",
    )
    db.add(pending)

    backfill_match_competition_contexts(db, apply=False)
    db.commit()

    assert db.query(Match).filter(Match.id == 60000).one().home_team == "Arsenal"


def test_apply_is_idempotent_without_duplicate_rows():
    db = _session()
    _seed(db)

    first = backfill_match_competition_contexts(db, apply=True, batch_size=1)
    second = backfill_match_competition_contexts(db, apply=True, batch_size=1)

    assert first["persisted"] == 1
    assert second["persisted"] == 1
    assert db.query(MatchCompetitionContext).count() == 1


def test_registry_backfill_is_explicitly_reconstructed():
    db = _session()
    _seed(db)
    db.add(MatchCompetitionContext(
        match_id=49185,
        competition_key="Carabao Cup",
        season_key="2026-2027",
        country_code="ENG",
        home_parent_competition_key="League One",
        home_pyramid_level=3,
        away_parent_competition_key="Championship",
        away_pyramid_level=2,
        division_gap=1,
        higher_division_side="AWAY",
        round_name="Second Round",
        round_number=2,
        tie_format="SINGLE_LEG",
        venue_mode="HOME",
        resolution_status="READY",
        reason_codes_json=[],
        provenance_json={"match_metadata_evidence_mode": "RECONSTRUCTED"},
        resolver_version="domestic_cup_context_v2",
        observed_at=datetime(2026, 8, 26),
    ))
    db.commit()

    backfill_match_competition_contexts(db, apply=True, batch_size=1)

    row = db.query(MatchCompetitionContext).one()
    assert row.format_rule_version == "domestic_cup_formats_v1"
    assert row.format_rule_checksum
    assert row.provenance_json["match_metadata_evidence_mode"] == "RECONSTRUCTED"
    assert "CUP_MATCH_METADATA_RECONSTRUCTED" in row.reason_codes_json


def test_checkpoint_resumes_after_committed_cursor(tmp_path):
    db = _session()
    _seed(db)
    db.add(Match(
        id=49186, home_team="Blackpool", away_team="Lincoln City",
        home_canonical_team_id=444, away_canonical_team_id=917,
        league="Carabao Cup", season="2026-2027",
        match_date=datetime(2026, 8, 27), status="scheduled",
    ))
    db.commit()
    checkpoint = tmp_path / "checkpoint.json"

    first = backfill_match_competition_contexts(
        db, apply=True, filters=BackfillFilters(limit=1),
        batch_size=1, checkpoint_path=checkpoint,
    )
    second = backfill_match_competition_contexts(
        db, apply=True, batch_size=1, checkpoint_path=checkpoint,
    )

    assert first["processed"] == 1
    assert second["processed"] == 1
    assert second["resume_cursor"] == 49186
    assert db.query(MatchCompetitionContext).count() == 2


def test_filters_limit_scope():
    db = _session()
    _seed(db)

    result = backfill_match_competition_contexts(
        db, apply=False,
        filters=BackfillFilters(competitions=("FA Cup",)),
    )

    assert result["matched"] == 0
