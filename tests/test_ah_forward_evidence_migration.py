from datetime import datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.models.database import AhForwardEvaluation, Base, Match


def test_init_db_adds_direction_policy_version_to_existing_ah_ledger(monkeypatch):
    import backend.models.database as dbmod

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE ah_forward_evaluations (id INTEGER PRIMARY KEY)"))
    monkeypatch.setattr(dbmod, "engine", engine)

    dbmod.init_db()
    dbmod.init_db()

    with engine.connect() as conn:
        columns = [row[1] for row in conn.execute(text("PRAGMA table_info(ah_forward_evaluations)"))]
    assert columns.count("direction_policy_version") == 1


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Match(id=1, home_team="Home", away_team="Away", league="Test", match_date=datetime(2026, 8, 8, 12, 0)))
    db.commit()
    return db


def _valid_entry(**overrides):
    values = {
        "match_id": 1,
        "selector_arm": "exact_shadow",
        "side": "Home",
        "line": -0.25,
        "home_perspective_line": -0.25,
        "entry_status": "VALID",
    }
    values.update(overrides)
    return AhForwardEvaluation(**values)


def test_migration_refuses_to_apply_when_valid_match_arm_is_duplicated():
    from backend.tools.migrate_ah_forward_evidence_integrity import run

    db = _session()
    db.add_all([_valid_entry(), _valid_entry()])
    db.commit()

    report = run(db, apply=True)

    assert report["status"] == "preflight_failed"
    assert report["duplicate_valid_match_arms"] == [
        {"match_id": 1, "selector_arm": "exact_shadow", "count": 2}
    ]


def test_migration_creates_unique_valid_entry_guard_once():
    from backend.tools.migrate_ah_forward_evidence_integrity import run

    db = _session()

    assert run(db, apply=False)["status"] == "planned"
    assert run(db, apply=True)["status"] == "applied"
    assert run(db, apply=True)["status"] == "already_applied"

    db.add_all([_valid_entry(), _valid_entry()])
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
