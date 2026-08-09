from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, BttsForwardEvaluation, Match, SchemaMigration
from backend.tools.migrate_btts_forward_evidence_integrity import run


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _row(match_id, arm="production_directional_v2"):
    return BttsForwardEvaluation(
        match_id=match_id, selector_arm=arm, direction="Yes", evidence_status="ELIGIBLE",
        entry_status="VALID", entry_snapshot_at=datetime(2026, 8, 10, 10, 0),
    )


def test_integrity_migration_refuses_existing_duplicate_evidence():
    db = _session()
    db.add(Match(id=1, home_team="A", away_team="B", league="Demo", match_date=datetime(2026, 8, 10), status="scheduled"))
    db.add_all([_row(1), _row(1)])
    db.commit()

    report = run(db, apply=False)
    assert report["status"] == "preflight_failed"
    assert report["duplicate_valid_match_arms"] == [
        {"match_id": 1, "selector_arm": "production_directional_v2", "count": 2}
    ]
    db.close()


def test_integrity_migration_enforces_one_valid_entry_per_match_arm():
    db = _session()
    db.add(Match(id=1, home_team="A", away_team="B", league="Demo", match_date=datetime(2026, 8, 10), status="scheduled"))
    db.commit()
    assert run(db, apply=True)["status"] == "applied"
    assert db.get(SchemaMigration, "20260809_002_btts_forward_evidence_integrity") is not None

    db.add(_row(1))
    db.commit()
    db.add(_row(1))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.close()
