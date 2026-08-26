from __future__ import annotations

from datetime import datetime
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.models.database import (
    Base,
    DomesticCupMatchStateObservation,
    Match,
    MatchCompetitionContext,
)
from backend.tools.backfill_domestic_cup_match_state import (
    BackfillFilters,
    backfill_domestic_cup_match_states,
)


NOW = datetime(2026, 8, 26, 12, 0)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)()


def _seed(db, match_id=49185):
    db.add(Match(
        id=match_id,
        home_team="Blackpool",
        away_team="Lincoln City",
        home_canonical_team_id=444,
        away_canonical_team_id=917,
        league="Carabao Cup",
        season="2026-2027",
        match_date=NOW,
        status="finished",
        home_score=4,
        away_score=3,
    ))
    db.add(MatchCompetitionContext(
        match_id=match_id,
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
        provenance_json={},
        resolver_version="domestic_cup_context_v1",
        observed_at=NOW,
    ))
    db.commit()


def test_dry_run_writes_nothing_and_never_fabricates_regulation_score():
    db = _session()
    _seed(db)

    report = backfill_domestic_cup_match_states(db, apply=False)

    assert report["mode"] == "dry-run"
    assert report["regulation_results_fabricated"] == 0
    assert db.query(DomesticCupMatchStateObservation).count() == 0
    db.close()


def test_apply_is_idempotent_and_labels_reconstructed_evidence(monkeypatch):
    monkeypatch.setenv("DOMESTIC_CUP_MATCH_STATE_SHADOW_MODE", "capture")
    db = _session()
    _seed(db)

    first = backfill_domestic_cup_match_states(db, apply=True, batch_size=1)
    second = backfill_domestic_cup_match_states(db, apply=True, batch_size=1)

    assert first["failures"] == 0
    assert second["failures"] == 0
    assert db.query(DomesticCupMatchStateObservation).count() == 1
    row = db.query(DomesticCupMatchStateObservation).one()
    assert row.evidence_mode == "RECONSTRUCTED"
    assert row.result_period_status == "UNKNOWN"
    assert row.regulation_home_score is None
    db.close()


def test_filter_and_checkpoint_resume(monkeypatch, tmp_path):
    monkeypatch.setenv("DOMESTIC_CUP_MATCH_STATE_SHADOW_MODE", "capture")
    db = _session()
    _seed(db, 49185)
    _seed(db, 49186)
    checkpoint = tmp_path / "checkpoint.json"

    first = backfill_domestic_cup_match_states(
        db,
        apply=True,
        filters=BackfillFilters(limit=1),
        batch_size=1,
        checkpoint_path=checkpoint,
    )
    second = backfill_domestic_cup_match_states(
        db,
        apply=True,
        batch_size=1,
        checkpoint_path=checkpoint,
    )

    assert first["resume_cursor"] == 49185
    assert second["resume_cursor"] == 49186
    assert db.query(DomesticCupMatchStateObservation).count() == 2
    db.close()
