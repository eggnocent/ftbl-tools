from datetime import datetime
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, OuForwardEvaluation


def test_migration_quarantines_legacy_rows_and_enforces_one_eligible_entry():
    from backend.tools.migrate_ou_forward_evidence_integrity import run

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    legacy = OuForwardEvaluation(match_id=1, direction="Under", line=3.5, entry_status="VALID")
    db.add(legacy)
    db.commit()

    report = run(db, apply=True)
    db.refresh(legacy)

    assert report["status"] == "applied"
    assert legacy.evidence_status == "QUARANTINED_PRE_INTEGRITY_FIX"
    assert legacy.selector_arm == "legacy_production"

    db.add(OuForwardEvaluation(
        match_id=1, selector_arm="production_exact_v1", evidence_status="ELIGIBLE",
        direction="Under", line=3.5, entry_status="VALID",
    ))
    db.commit()
    db.add(OuForwardEvaluation(
        match_id=1, selector_arm="production_exact_v1", evidence_status="ELIGIBLE",
        direction="Over", line=2.5, entry_status="VALID",
    ))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.close()


def test_forward_report_excludes_quarantined_evidence(monkeypatch):
    from backend.tools import evaluate_ou_exact_line_performance as report

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Match(id=1, home_team="H", away_team="A", league="Demo", status="finished", home_score=1, away_score=0, match_date=datetime(2026, 9, 5, 19)))
    db.add_all([
        OuForwardEvaluation(
            match_id=1, direction="Under", line=3.5, entry_status="VALID", closing_status="VALID",
            settlement_status="SETTLED", profit_units=0.9, evidence_status="QUARANTINED_PRE_INTEGRITY_FIX",
        ),
        OuForwardEvaluation(
            match_id=1, selector_arm="production_exact_v1", direction="Under", line=3.5,
            entry_status="VALID", closing_status="VALID", settlement_status="SETTLED",
            profit_units=0.9, evidence_status="ELIGIBLE",
            entry_snapshot_at=datetime(2026, 9, 5, 11), entry_debug_json={"captured_at": "2026-09-05T11:00:00"},
        ),
    ])
    db.commit()
    monkeypatch.setattr(report, "SessionLocal", lambda: db)

    result = report.run()

    assert result["eligible_settled"] == 1
