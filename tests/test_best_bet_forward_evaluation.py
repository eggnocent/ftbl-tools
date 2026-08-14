from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, BestBetDecisionSnapshot, Match
from backend.services.best_bet_forward_evaluation_service import (
    capture_closing_snapshots,
    settle_finished_best_bet_snapshots,
)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _snapshot(*, match_id: int, market: str, selection: str, odds: float = 2.0):
    return BestBetDecisionSnapshot(
        match_id=match_id,
        decision_id=f"decision-{match_id}-{market}",
        selector_arm="robust_ev_shadow",
        selection_status="SHADOW_PICK",
        active_market=market,
        active_selection=selection,
        active_odds=odds,
    )


def test_settlement_keeps_ah_half_loss_economics():
    db = _session()
    match = Match(id=1, home_team="Home", away_team="Away", league="Demo", status="finished", home_score=1, away_score=1)
    row = _snapshot(match_id=1, market="asian_handicap", selection="Home -0.25")
    db.add_all([match, row]); db.commit()
    assert settle_finished_best_bet_snapshots(db) == {"settled": 1, "unsettleable": 0}
    db.refresh(row)
    assert (row.settlement_status, row.profit_units) == ("SETTLED", -0.5)


def test_settlement_handles_eu_and_asian_total_contracts():
    db = _session()
    match_eu = Match(id=2, home_team="Home", away_team="Away", league="Demo", status="finished", home_score=1, away_score=0)
    match_ou = Match(id=3, home_team="Home", away_team="Away", league="Demo", status="finished", home_score=1, away_score=1)
    eu = _snapshot(match_id=2, market="eu_handicap", selection="Home -1")
    ou = _snapshot(match_id=3, market="over_under", selection="Over 2.25")
    db.add_all([match_eu, match_ou, eu, ou]); db.commit()
    assert settle_finished_best_bet_snapshots(db) == {"settled": 2, "unsettleable": 0}
    db.refresh(eu); db.refresh(ou)
    assert eu.profit_units == -1.0  # EU -1 needs win by two or more
    assert ou.profit_units == -0.5  # total two = half-loss on Over 2.25


def test_closing_capture_uses_same_ah_contract():
    db = _session()
    match = Match(id=4, home_team="Home", away_team="Away", league="Demo", status="scheduled")
    row = _snapshot(match_id=4, market="asian_handicap", selection="Home -0.25", odds=2.0)
    db.add_all([match, row]); db.commit()
    stats = capture_closing_snapshots(db, match=match, closing_odds={
        "spreads_lines": [{"line": -0.25, "home": 1.80, "away": 2.05,
                           "implied_home": 0.532, "implied_away": 0.468}],
    })
    assert stats == {"updated": 1, "missing_exact_quote": 0}
    db.refresh(row)
    assert row.closing_odds == 1.80
    assert row.clv > 0  # close moved toward the selected Home contract


def test_analysis_only_legacy_snapshot_is_excluded_from_forward_settlement():
    db = _session()
    match = Match(id=5, home_team="Home", away_team="Away", league="Demo", status="finished", home_score=1, away_score=0)
    row = _snapshot(match_id=5, market="over_under", selection="Over 2.5")
    row.active_odds = None
    db.add_all([match, row]); db.commit()

    assert settle_finished_best_bet_snapshots(db) == {"settled": 0, "unsettleable": 0}
    db.refresh(row)
    assert row.settlement_status == "PENDING"
