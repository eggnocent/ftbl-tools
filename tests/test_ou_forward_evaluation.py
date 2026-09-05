from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, MatchOdds, OuForwardEvaluation, Prediction
from backend.services.odds_service import get_odds_summary
from backend.services.ou_forward_evaluation_service import (
    capture_closing_snapshots,
    capture_entry_snapshot,
    settle_finished_evaluations,
)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _odds(when: datetime, *, over: float = 1.9, under: float = 1.95):
    return {
        "fetched_at": when.isoformat(),
        "totals_lines": [
            {"line": 2.5, "over": 1.82, "under": 2.02, "implied_over": 0.526, "implied_under": 0.474, "fetched_at": when.isoformat()},
            {"line": 3.5, "over": over, "under": under, "implied_over": 0.506, "implied_under": 0.494, "fetched_at": when.isoformat()},
        ],
    }


def _result():
    return {
        "over_under": {"prediction": "Under", "line": "3.5", "confidence": 0.62, "edge": 0.08},
        "poisson_probs": {"total_distribution": {"0": 0.1, "1": 0.1, "2": 0.2, "3": 0.3, "4": 0.3}},
    }


def test_entry_and_matching_close_are_frozen_at_exact_selected_line():
    db = _session()
    kickoff = datetime(2026, 8, 3, 12, 0)
    match = Match(id=1, home_team="A", away_team="B", league="Demo", match_date=kickoff + timedelta(hours=7), status="scheduled")
    db.add_all([match, Prediction(match_id=1, prediction_type="over_under", prediction_value="Under 3.5")])
    db.commit()

    entry = capture_entry_snapshot(
        db,
        match=match,
        result=_result(),
        market_odds=_odds(kickoff - timedelta(hours=2)),
        captured_at=kickoff - timedelta(hours=2),
    )
    assert entry.entry_status == "VALID"
    assert entry.entry_odds == 1.95
    assert entry.model_probability == 0.7

    captured = capture_closing_snapshots(db, match=match, closing_odds=_odds(kickoff - timedelta(minutes=3), under=1.8), captured_at=kickoff - timedelta(minutes=3))
    assert captured["valid"] == 1
    saved = db.get(OuForwardEvaluation, entry.id)
    assert saved.closing_status == "VALID"
    assert saved.closing_odds == 1.8
    db.close()


def test_entry_rejects_post_kickoff_and_close_rejects_wrong_line_or_window():
    db = _session()
    kickoff = datetime(2026, 8, 3, 12, 0)
    match = Match(id=2, home_team="A", away_team="B", league="Demo", match_date=kickoff + timedelta(hours=7), status="scheduled")
    db.add(match)
    db.commit()

    post = capture_entry_snapshot(
        db, match=match, result=_result(), market_odds=_odds(kickoff + timedelta(minutes=1)),
        captured_at=kickoff - timedelta(hours=1),
    )
    assert post.entry_status == "EXCLUDED_NOT_PRE_KICKOFF"

    valid = capture_entry_snapshot(
        db, match=match, result=_result(), market_odds=_odds(kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(hours=1),
    )
    close = capture_closing_snapshots(
        db, match=match, closing_odds={"fetched_at": (kickoff + timedelta(minutes=6)).isoformat(), "totals_lines": []},
        captured_at=kickoff + timedelta(minutes=6),
    )
    assert close["missing_exact_quote"] == 1
    assert db.get(OuForwardEvaluation, valid.id).closing_status == "MISSING_EXACT_QUOTE"
    db.close()


def test_entry_rejects_stale_pre_kickoff_quote_captured_after_kickoff():
    """A pre-kickoff quote cannot make a post-kickoff decision eligible."""
    db = _session()
    kickoff = datetime(2026, 8, 3, 12, 0)
    match = Match(id=4, home_team="A", away_team="B", league="Demo", match_date=kickoff + timedelta(hours=7), status="scheduled")
    db.add(match)
    db.commit()

    row = capture_entry_snapshot(
        db,
        match=match,
        result=_result(),
        market_odds=_odds(kickoff - timedelta(hours=1)),
        captured_at=kickoff + timedelta(minutes=1),
    )

    assert row.entry_status == "EXCLUDED_NOT_PRE_KICKOFF"
    assert row.entry_odds is None
    db.close()


def test_entry_freezes_first_valid_selection_per_match():
    """Refreshing an unchanged executable O/U pick must not add a second sample."""
    db = _session()
    kickoff = datetime(2026, 8, 3, 12, 0)
    match = Match(id=5, home_team="A", away_team="B", league="Demo", match_date=kickoff + timedelta(hours=7), status="scheduled")
    db.add(match)
    db.commit()

    first = capture_entry_snapshot(
        db, match=match, result=_result(), market_odds=_odds(kickoff - timedelta(hours=2)),
        captured_at=kickoff - timedelta(hours=2),
    )
    refreshed = capture_entry_snapshot(
        db, match=match, result=_result(), market_odds=_odds(kickoff - timedelta(minutes=30), under=1.8),
        captured_at=kickoff - timedelta(minutes=30),
    )

    assert refreshed.id == first.id
    assert db.query(OuForwardEvaluation).filter(OuForwardEvaluation.match_id == match.id).count() == 1
    assert first.entry_odds == 1.95
    db.close()


def test_closing_validates_freshness_of_the_selected_totals_line():
    db = _session()
    kickoff = datetime(2026, 8, 3, 12, 0)
    match = Match(id=6, home_team="A", away_team="B", league="Demo", match_date=kickoff + timedelta(hours=7), status="scheduled")
    db.add_all([
        match,
        OuForwardEvaluation(match_id=6, direction="Under", line=3.5, entry_status="VALID", closing_status="PENDING"),
        MatchOdds(
            match_id=6, source="test", bookmaker="Book", market="totals",
            home_odds=1.90, away_odds=1.90, over_under_line=2.5,
            fetched_at=kickoff - timedelta(minutes=3),
        ),
        MatchOdds(
            match_id=6, source="test", bookmaker="Book", market="totals",
            home_odds=1.90, away_odds=1.90, over_under_line=3.5,
            fetched_at=kickoff - timedelta(hours=2),
        ),
    ])
    db.commit()

    captured = capture_closing_snapshots(
        db,
        match=match,
        closing_odds=get_odds_summary(match.id, db),
        captured_at=kickoff - timedelta(minutes=2),
    )

    assert captured["retry_pending"] == 1
    assert db.query(OuForwardEvaluation).filter_by(match_id=match.id).one().closing_status == "PENDING"
    db.close()


def test_closing_retries_missing_exact_line_until_close_deadline():
    db = _session()
    kickoff = datetime(2026, 8, 3, 12, 0)
    match = Match(id=7, home_team="A", away_team="B", league="Demo", match_date=kickoff + timedelta(hours=7), status="scheduled")
    row = OuForwardEvaluation(match_id=7, direction="Under", line=3.5, entry_status="VALID", closing_status="PENDING")
    db.add_all([match, row])
    db.commit()

    first = capture_closing_snapshots(
        db,
        match=match,
        closing_odds={"fetched_at": (kickoff - timedelta(minutes=10)).isoformat(), "totals_lines": []},
        captured_at=kickoff - timedelta(minutes=10),
    )
    second = capture_closing_snapshots(
        db,
        match=match,
        closing_odds=_odds(kickoff - timedelta(minutes=3), under=1.8),
        captured_at=kickoff - timedelta(minutes=3),
    )

    db.refresh(row)
    assert first["retry_pending"] == 1
    assert second["valid"] == 1
    assert row.closing_status == "VALID"
    assert row.closing_odds == 1.8
    db.close()


def test_settlement_uses_entry_odds_and_asian_total_rules():
    db = _session()
    match = Match(id=3, home_team="A", away_team="B", league="Demo", status="finished", home_score=1, away_score=2)
    db.add_all([
        match,
        OuForwardEvaluation(match_id=3, direction="Under", line=3.5, entry_odds=2.0, entry_status="VALID", closing_status="VALID"),
        OuForwardEvaluation(match_id=3, direction="Over", line=2.75, entry_odds=2.0, entry_status="VALID", closing_status="VALID"),
    ])
    db.commit()
    assert settle_finished_evaluations(db)["settled"] == 2
    rows = db.query(OuForwardEvaluation).order_by(OuForwardEvaluation.id).all()
    assert (rows[0].settlement_result, rows[0].profit_units) == ("WIN", 1.0)
    assert (rows[1].settlement_result, rows[1].profit_units) == ("HALF_WIN", 0.5)
    db.close()
