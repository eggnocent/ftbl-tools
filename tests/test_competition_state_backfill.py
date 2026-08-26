from __future__ import annotations

from datetime import datetime
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.timeframes import availability_cutoff_utc
from backend.models.database import Base, Match, MatchCompetitionObservation
from backend.services.competition_state import resolve_competition_match_state
from backend.tools.backfill_match_competition_observations import (
    BackfillFilters,
    backfill_match_competition_observations,
)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(bind=engine)()


def _seed(db, match_id=1, league="Champions League"):
    db.add(Match(
        id=match_id,
        home_team="Alpha",
        away_team="Beta",
        league=league,
        season="2025-2026",
        match_date=datetime(2026, 1, 20, 20, 0),
        status="finished",
        home_score=2,
        away_score=1,
    ))
    db.commit()


def test_dry_run_is_offline_and_writes_nothing():
    engine, db = _session()
    try:
        _seed(db)
        report = backfill_match_competition_observations(db, apply=False)

        assert report["mode"] == "dry-run"
        assert report["network_requests"] == 0
        assert report["matched"] == 1
        assert db.query(MatchCompetitionObservation).count() == 0
    finally:
        db.close()
        engine.dispose()


def test_apply_is_idempotent_and_reconstruction_never_becomes_prediction_evidence():
    engine, db = _session()
    try:
        _seed(db)
        first = backfill_match_competition_observations(db, apply=True, batch_size=1)
        second = backfill_match_competition_observations(db, apply=True, batch_size=1)

        assert first["failures"] == second["failures"] == 0
        assert first["persisted"] == 1
        assert second["persisted"] == 0
        assert second["already_present"] == 1
        assert db.query(MatchCompetitionObservation).count() == 1
        row = db.query(MatchCompetitionObservation).one()
        assert row.evidence_mode == "RECONSTRUCTED"
        assert row.observed_at == datetime(2026, 1, 20, 12, 59, 59)
        assert row.regulation_home_score is None
        assert row.regulation_away_score is None
        assert first["prediction_eligible_rows_created"] == 0
        state = resolve_competition_match_state(
            db,
            db.get(Match, 1),
            as_of_utc=availability_cutoff_utc(db.get(Match, 1).match_date),
        )
        assert state is not None
        assert state.evidence_mode == "RECONSTRUCTED"
        assert state.prediction_eligible is False
    finally:
        db.close()
        engine.dispose()


def test_filters_and_checkpoint_resume(tmp_path):
    engine, db = _session()
    try:
        _seed(db, 1)
        _seed(db, 2, "Europa League")
        checkpoint = tmp_path / "checkpoint.json"

        first = backfill_match_competition_observations(
            db,
            apply=True,
            filters=BackfillFilters(limit=1),
            batch_size=1,
            checkpoint_path=checkpoint,
        )
        second = backfill_match_competition_observations(
            db,
            apply=True,
            batch_size=1,
            checkpoint_path=checkpoint,
        )

        assert first["matched"] == second["matched"] == 1
        assert db.query(MatchCompetitionObservation).count() == 2
        assert second["resume_cursor"] == 2
    finally:
        db.close()
        engine.dispose()


def test_canonical_competition_and_season_filters_include_date_inferred_rows():
    engine, db = _session()
    try:
        _seed(db, 1)
        _seed(db, 2, "Europa League")
        db.get(Match, 2).season = None
        db.commit()

        report = backfill_match_competition_observations(
            db,
            apply=False,
            filters=BackfillFilters(
                competitions=("UEL",),
                seasons=("2025/26",),
            ),
        )

        assert report["matched"] == 1
        assert report["competition_counts"] == {"UEL": 1}
        assert report["reason_counts"]["COMP_STATE_SEASON_DATE_INFERRED"] == 1
    finally:
        db.close()
        engine.dispose()
