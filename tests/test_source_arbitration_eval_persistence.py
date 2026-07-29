from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.core.eval.source_arbitration_eval import (
    ARBITRATION_MODES,
    ImmutableSnapshotConflict,
    InvalidEvaluationGroup,
    persist_paired_snapshots,
)
from backend.models.database import SourceArbitrationEvalSnapshot


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    SourceArbitrationEvalSnapshot.__table__.create(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _payloads():
    return {
        mode: {
            "canonical_input": {"home": {"xg_for_pm": 1.5}, "tier": "A"},
            "source_provenance": {
                "home": {"provider": "whoscored"},
                "source_influenced": mode == "resolved_hybrid",
            },
            "lambda_home": 1.4,
            "lambda_away": 1.0,
            "probabilities": {
                "home_win": 0.5,
                "draw": 0.3,
                "away_win": 0.2,
            },
            "tier": "A",
        }
        for mode in ARBITRATION_MODES
    }


def _persist(db, **overrides):
    kickoff = datetime(2026, 8, 1, 12, 0)
    values = {
        "evaluation_group_id": "eval-match-1",
        "match_id": 1,
        "policy_version": "team_stats_source_policy_v2",
        "snapshot_at": kickoff - timedelta(hours=24),
        "kickoff_at": kickoff,
        "mode_payloads": _payloads(),
    }
    values.update(overrides)
    return persist_paired_snapshots(db, **values)


def test_persists_complete_group_without_committing_caller_transaction(db):
    rows = _persist(db)

    assert len(rows) == len(ARBITRATION_MODES)
    assert {row.mode for row in rows} == set(ARBITRATION_MODES)
    assert all(row.id is not None for row in rows)
    assert db.query(SourceArbitrationEvalSnapshot).count() == 5


def test_identical_retry_is_idempotent(db):
    first = _persist(db)
    first_ids = [row.id for row in first]

    second = _persist(db)

    assert [row.id for row in second] == first_ids
    assert db.query(SourceArbitrationEvalSnapshot).count() == 5


def test_conflicting_retry_never_mutates_existing_group(db):
    rows = _persist(db)
    changed = _payloads()
    changed["resolved_hybrid"]["lambda_home"] = 9.9

    with pytest.raises(ImmutableSnapshotConflict):
        _persist(db, mode_payloads=changed)

    assert rows[3].lambda_home == pytest.approx(1.4)
    assert db.query(SourceArbitrationEvalSnapshot).count() == 5


def test_incomplete_group_is_rejected_before_any_insert(db):
    payloads = _payloads()
    payloads.pop("naive_both")

    with pytest.raises(InvalidEvaluationGroup, match="mode set mismatch"):
        _persist(db, mode_payloads=payloads)

    assert db.query(SourceArbitrationEvalSnapshot).count() == 0


def test_post_kickoff_snapshot_is_rejected(db):
    kickoff = datetime(2026, 8, 1, 12, 0)

    with pytest.raises(InvalidEvaluationGroup, match="after kickoff"):
        _persist(
            db,
            snapshot_at=kickoff + timedelta(seconds=1),
            kickoff_at=kickoff,
        )


def test_persisted_row_is_append_only(db):
    row = _persist(db)[0]
    row.lambda_home = 5.0

    with pytest.raises(ValueError, match="append-only"):
        db.flush()
