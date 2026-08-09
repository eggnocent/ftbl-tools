from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, BttsForwardEvaluation, Match, Prediction
from backend.services.btts_forward_evaluation_service import (
    capture_closing_snapshots,
    capture_entry_snapshot,
    settle_finished_evaluations,
)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _odds(when: datetime, *, yes: float = 1.95, no: float = 1.90):
    return {
        "fetched_at": when.isoformat(),
        "btts": {
            "home_odds": yes,
            "away_odds": no,
            "implied_yes": 0.49,
            "implied_no": 0.51,
        },
    }


def _result(*, direction: str = "Yes", gated: bool = False):
    return {
        "btts": {
            "prediction": direction,
            "model_pct": 62.0 if direction == "Yes" else 58.0,
            "edge": 7.0,
            "confidence": 0.66,
            "gated": gated,
            "gate_reason": "xga_low" if gated else None,
            "gate_reasons": ["xga_low"] if gated else [],
        }
    }


def test_entry_close_and_settlement_freeze_same_direction_quote():
    db = _session()
    kickoff = datetime(2026, 8, 10, 12, 0)
    match = Match(id=1, home_team="Home", away_team="Away", league="Demo", match_date=kickoff, status="scheduled")
    db.add_all([match, Prediction(match_id=1, prediction_type="btts", prediction_value="Yes")])
    db.commit()

    entry = capture_entry_snapshot(
        db, match=match, result=_result(), market_odds=_odds(kickoff - timedelta(hours=2)),
        captured_at=kickoff - timedelta(hours=2),
    )
    assert entry.entry_status == "VALID"
    assert entry.direction == "Yes"
    assert entry.entry_odds == 1.95
    assert entry.model_probability == 0.62

    close = capture_closing_snapshots(
        db, match=match, closing_odds=_odds(kickoff - timedelta(minutes=3), yes=1.80),
        captured_at=kickoff - timedelta(minutes=3),
    )
    assert close["valid"] == 1
    db.refresh(entry)
    assert entry.closing_odds == 1.80
    assert entry.clv == 0.0

    match.status = "finished"
    match.home_score = 1
    match.away_score = 1
    db.commit()
    assert settle_finished_evaluations(db) == {"settled": 1}
    db.refresh(entry)
    assert (entry.settlement_result, entry.profit_units) == ("WIN", 0.95)
    db.close()


def test_invalid_entry_is_retained_but_excluded_and_valid_entry_is_idempotent():
    db = _session()
    kickoff = datetime(2026, 8, 10, 12, 0)
    match = Match(id=2, home_team="Home", away_team="Away", league="Demo", match_date=kickoff, status="scheduled")
    db.add(match)
    db.commit()

    invalid = capture_entry_snapshot(
        db, match=match, result=_result(), market_odds=_odds(kickoff + timedelta(minutes=1)),
        captured_at=kickoff - timedelta(hours=1),
    )
    assert invalid.entry_status == "EXCLUDED_NOT_PRE_KICKOFF"
    assert invalid.evidence_status == "INELIGIBLE"

    first = capture_entry_snapshot(
        db, match=match, result=_result(direction="No", gated=True),
        market_odds=_odds(kickoff - timedelta(hours=1)), captured_at=kickoff - timedelta(minutes=50),
    )
    repeated = capture_entry_snapshot(
        db, match=match, result=_result(direction="Yes"),
        market_odds=_odds(kickoff - timedelta(minutes=30)), captured_at=kickoff - timedelta(minutes=29),
    )
    assert first.entry_status == "VALID"
    assert first.is_gated is True
    assert first.gate_reason == "xga_low"
    assert repeated.id == first.id
    assert db.query(BttsForwardEvaluation).filter(BttsForwardEvaluation.match_id == 2).count() == 2
    db.close()


def test_close_retries_until_deadline_when_the_selected_direction_quote_is_missing():
    db = _session()
    kickoff = datetime(2026, 8, 10, 12, 0)
    match = Match(id=3, home_team="Home", away_team="Away", league="Demo", match_date=kickoff, status="scheduled")
    db.add(match)
    db.commit()
    row = capture_entry_snapshot(
        db, match=match, result=_result(), market_odds=_odds(kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(hours=1),
    )

    retry = capture_closing_snapshots(
        db, match=match, closing_odds={"fetched_at": (kickoff - timedelta(minutes=10)).isoformat(), "btts": {}},
        captured_at=kickoff - timedelta(minutes=10),
    )
    assert retry["retry_pending"] == 1
    db.refresh(row)
    assert row.closing_status == "PENDING"
    db.close()
