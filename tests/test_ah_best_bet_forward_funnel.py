"""Post-fix AH publication funnel uses frozen decisions, not mutable Prediction."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.tools.evaluate_ah_best_bet_forward_funnel import build_report


def _match(match_id):
    return SimpleNamespace(id=match_id, status="finished", home_score=1, away_score=1)


def _ah_row(match_id, *, side, line, profit, outcome, gated):
    return SimpleNamespace(
        id=match_id, match_id=match_id, selector_arm="target_matched_exact_v2",
        entry_status="VALID", entry_odds=2.0 if side == "Home" else 2.1,
        is_gated=gated, settlement_status="SETTLED", settlement_result=outcome,
        profit_units=profit, side=side, line=line,
        entry_debug_json={"model_edge_capture_version": "explicit_units_v1"},
    )


def _decision(match_id, *, side, line, odds, final_market):
    stamp = datetime(2026, 9, 30, 10)
    key = f"asian_handicap:{side}:{line}"
    candidate = {
        "market": "asian_handicap", "selection": f"{side} {line:+g}",
        "side": side, "line": line, "contract_key": key, "odds": odds,
        "entry_odds": odds, "quote_source": "exact_ladder",
        "eligible": True, "economics_status": "AVAILABLE",
    }
    return SimpleNamespace(
        id=match_id, match_id=match_id, policy_version="displayed_markets_net_ev_v3",
        selector_arm="deepseek", computed_at=stamp,
        selection_status="PRODUCTION_PICK", active_market=final_market,
        active_contract_key=key if final_market == "asian_handicap" else "over_under:Over:2.5",
        active_selection=candidate["selection"] if final_market == "asian_handicap" else "Over 2.5",
        active_line=line if final_market == "asian_handicap" else 2.5,
        active_odds=odds if final_market == "asian_handicap" else 1.9,
        candidate_payload={
            "ah_candidate_contract_version": "side_line_v1",
            "coverage": {"input_eligible": True},
            "candidates": [candidate],
        },
    )


def test_new_forward_funnel_separates_all_ungated_candidate_and_final():
    ah_rows = [
        _ah_row(1, side="Home", line=-.25, profit=-.5, outcome="half_loss", gated=False),
        _ah_row(2, side="Away", line=.25, profit=.55, outcome="half_win", gated=True),
    ]
    decisions = [
        _decision(1, side="Home", line=-.25, odds=2.0, final_market="asian_handicap"),
        _decision(2, side="Away", line=.25, odds=2.1, final_market="over_under"),
    ]
    # Old decisions, even with an AH pick, are not post-fix evidence.
    old = _decision(3, side="Home", line=-.25, odds=2.0, final_market="asian_handicap")
    old.candidate_payload.pop("ah_candidate_contract_version")
    old_ah = _ah_row(3, side="Home", line=-.25, profit=1.0, outcome="win", gated=False)
    old_ah.entry_debug_json = {}

    report = build_report(ah_rows + [old_ah], decisions + [old], [_match(1), _match(2), _match(3)])

    assert report["funnel"] == {
        "decision_fixtures": 2,
        "input_eligible_fixtures": 2,
        "ah_candidate_fixtures": 2,
        "ah_eligible_candidate_fixtures": 2,
        "final_published_ah_fixtures": 1,
        "final_other_market_fixtures": 1,
        "no_bet_fixtures": 0,
    }
    assert report["all_ah"]["settled"] == 2
    assert report["all_ah"]["roi"] == pytest.approx(.025)
    assert report["all_ah"]["effective_rate"] == pytest.approx(.5)
    assert report["ungated_executable_ah"]["settled"] == 1
    assert report["ungated_executable_ah"]["roi"] == -.5
    assert report["eligible_ah_candidates"]["roi"] == pytest.approx(.025)
    assert report["final_published_ah"]["roi"] == -.5
    assert report["final_published_ah"]["outcomes"]["half_loss"] == 1


def test_first_post_fix_decision_per_fixture_prevents_retry_cherry_picking():
    first = _decision(1, side="Home", line=-.25, odds=2.0, final_market="over_under")
    first.candidate_payload["candidates"] = []
    retry = _decision(1, side="Home", line=-.25, odds=2.0, final_market="asian_handicap")
    retry.id = 20
    retry.computed_at = first.computed_at + timedelta(minutes=5)

    report = build_report([], [retry, first], [_match(1)])

    assert report["funnel"]["decision_fixtures"] == 1
    assert report["funnel"]["ah_candidate_fixtures"] == 0
    assert report["funnel"]["final_published_ah_fixtures"] == 0
    assert report["integrity"]["later_post_fix_decisions_ignored"] == 1


def test_mismatched_final_contract_is_not_counted_as_published_ah():
    decision = _decision(1, side="Home", line=-.25, odds=2.0, final_market="asian_handicap")
    decision.active_selection = "Away +0.25"

    report = build_report([], [decision], [_match(1)])

    assert report["funnel"]["ah_candidate_fixtures"] == 1
    assert report["funnel"]["final_published_ah_fixtures"] == 0
    assert report["integrity"]["mismatched_final_ah_contracts"] == 1


def test_real_candidate_snapshot_freezes_post_fix_contract_version():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from backend.models.database import Base, Match
    from backend.services.best_bet_aggressive_service import build_candidates
    from backend.services.best_bet_economics_service import capture_economic_shadow
    from backend.services.deepseek_best_bet_service import select_validated_candidate

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    result = {
        "poisson_probs": {"margin_distribution": {"1": .55, "0": .25, "-1": .20}},
        "asian_handicap": {"side": "Home", "line": -.25, "gated": False},
        "_best_bet_context": {
            "kickoff_wib": "2026-09-30T19:00:00", "captured_at": "2026-09-30T10:00:00",
            "input_eligible": True, "analysis_only": False,
        },
    }
    odds = {"exact_best_bet_quotes": [{
        "market": "spreads", "line": -.25, "home": 2.0, "away": 1.9,
        "bookmaker": "1xBet", "observed_at": "2026-09-30T09:58:00",
    }]}
    with Session(engine) as db:
        match = Match(id=42, home_team="H", away_team="A", league="Test",
                      match_date=datetime(2026, 9, 30, 19))
        db.add(match)
        db.commit()
        diagnostic = build_candidates(result, odds, result["_best_bet_context"])
        assert diagnostic["best"]["market"] == "asian_handicap"
        candidate = diagnostic["best"]
        select_validated_candidate(result, diagnostic, chooser=lambda _: {
            "selected_candidate_id": candidate["market_candidate_id"],
        })
        snapshot = capture_economic_shadow(db, match=match, result=result, market_odds=odds)
        assert snapshot.candidate_payload["ah_candidate_contract_version"] == "side_line_v1"
        assert snapshot.active_market == "asian_handicap"
