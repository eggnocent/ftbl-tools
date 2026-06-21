from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest


@pytest.fixture
def mem_db(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import backend.models.database as dbmod

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    dbmod.Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine)
    monkeypatch.setattr(dbmod, "SessionLocal", TestSession)
    monkeypatch.setattr(dbmod, "init_db", lambda: None)
    return TestSession, dbmod


def _seed_match(dbmod, TestSession, match_id=15789, kickoff_offset_hours=6):
    from backend.models.database import Match

    s = TestSession()
    ko = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=kickoff_offset_hours)
    s.add(Match(id=match_id, home_team="Uzbekistan", away_team="Colombia",
                league="FIFA World Cup", match_date=ko, status="scheduled"))
    s.commit()
    s.close()


def _seed_1xbet_odds(TestSession, match_id=15789, fetched_at=None):
    from backend.models.database import MatchOdds

    fetched_at = fetched_at or (
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    )
    s = TestSession()
    s.add(MatchOdds(match_id=match_id, source="test", bookmaker="1xBet",
                    market="totals", home_odds=1.976, draw_odds=None,
                    away_odds=None, over_under_line=2.5, fetched_at=fetched_at))
    s.commit()
    s.close()


def _candidate(**overrides):
    base = {
        "match_id": 15789,
        "fixture": "Uzbekistan vs Colombia",
        "league": "FIFA World Cup",
        "market": "UNDER_2_5",
        "market_type": "TOTALS",
        "side": "under",
        "line": 2.5,
        "bookmaker": "1xBet",
        "raw_odds": 1.976,
        "quote_bound": True,
        "raw_implied_prob": 0.5061,
        "devig_implied_prob": 0.4879,
        "model_prob": 0.604,
        "edge": 0.1161,
        "score": 0.066618,
        "tier": "ROBUST_WATCHLIST",
        "trace_version": "v2",
        "prob_engine": "shadow_probability_engine_v2",
        "selector_version": "shadow_market_selector_v2",
        "odds_snapshot_at": (
            datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
        ).isoformat(),
        "warning_banner": ["SHADOW_ONLY", "UNCALIBRATED", "NOT_PRODUCTION"],
        "robustness": {"available": True, "classification": "ROBUST", "pass_rate": 1.0,
                       "min_edge": 0.0941, "median_edge": 0.1161, "warnings": []},
        "warnings": [],
        "thesis_id": "LOW_TOTALS_THESIS",
        "thesis_role": "primary",
        "decision_contract": "llm_free_shadow_v1",
        "uses_llm": False,
        "production_candidate_allowed": False,
        "production_allowed": False,
        "used_for_final_prediction": False,
    }
    base.update(overrides)
    return base


def _watchlist(candidates=None, headline="ROBUST_WATCHLIST"):
    return {
        "candidates": candidates if candidates is not None else [_candidate()],
        "per_match": [{"match_id": 15789, "fixture": "Uzbekistan vs Colombia",
                       "headline_tier": headline, "eligible_count": 1}],
        "summary": {},
    }


def _contract():
    return {
        "decision_contract": "llm_free_shadow_v1",
        "match_id": 15789,
        "uses_llm": False,
        "best_shadow_bet": {
            "market": "UNDER_2_5",
            "side": "under",
            "line": 2.5,
            "raw_odds": 1.976,
            "model_prob": 0.61,
            "edge": 0.1221,
            "tier": "ROBUST_WATCHLIST",
            "quote_bound": True,
        },
        "pit_feature_contract": {
            "overall_status": "READY",
            "critical_features_pit_safe": True,
            "blocking_reasons": [],
        },
        "model_core_status": {
            "model_core_status": "ROBUST_WITHIN_PRODUCTION_COMPATIBLE_LAMBDA",
            "production_candidate_allowed": False,
        },
        "promotion_gate": {"eligible": False, "reason": "NO_FORWARD_SAMPLE_YET"},
    }


def _run(dry_run=False):
    from backend.tools import freeze_shadow_watchlist_snapshots as fz

    return fz.run(
        match_ids=[15789],
        prob_engine="shadow_v2",
        selector="shadow_v2",
        use_pit_lambda=True,
        decision_contract="llm_free_shadow_v1",
        freeze_window_min_hours=1,
        freeze_window_max_hours=24,
        dry_run=dry_run,
    )


def test_dry_run_accounting_balances(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    _seed_1xbet_odds(TestSession)
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist()), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=_contract()):
        out = _run(dry_run=True)
    assert out["summary"]["would_freeze"] == 1
    assert out["summary"]["skipped_total"] == 0
    assert out["summary"]["accounting"] == {"balanced": True, "unaccounted": 0}


def test_actual_freeze_accounting_balances(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    _seed_1xbet_odds(TestSession)
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist()), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=_contract()):
        out = _run()
    assert out["summary"]["frozen_forward"] == 1
    assert out["summary"]["accounting"]["balanced"] is True


def test_every_scanned_match_has_final_reason(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    with patch("backend.tools.build_shadow_watchlist.run",
               return_value=_watchlist(candidates=[], headline="NOT_EXECUTABLE")):
        out = _run()
    assert out["summary"]["matches_scanned"] == 1
    assert all(t["final_reason"] for t in out["eligibility_traces"])


def test_unaccounted_match_triggers_warning():
    from backend.tools.freeze_shadow_watchlist_snapshots import (
        FREEZE_ACCOUNTING_MISMATCH,
        _build_accounting_summary,
    )

    s = _build_accounting_summary(dry_run=True, matches_scanned=2,
                                  skipped_reasons={"NO_1XBET_ODDS": 1})
    assert s["accounting"] == {"balanced": False, "unaccounted": 1}
    assert FREEZE_ACCOUNTING_MISMATCH in s["warnings"]


def test_stage_trace_contains_required_stages(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    _seed_1xbet_odds(TestSession)
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist()), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=_contract()):
        out = _run(dry_run=True)
    stages = out["eligibility_traces"][0]["stages"]
    for key in ("kickoff_window", "odds_1xbet", "odds", "pit_lambda", "selector", "freeze"):
        assert key in stages


def test_upstream_block_marks_downstream_not_reached(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    with patch("backend.tools.build_shadow_watchlist.run",
               return_value=_watchlist(candidates=[], headline="ROBUST_WATCHLIST")):
        out = _run()
    trace = out["eligibility_traces"][0]
    assert trace["final_reason"] == "NO_1XBET_ODDS"
    assert trace["stages"]["pit_lambda"] == {"passed": None, "reason": "NOT_REACHED"}
    assert trace["stages"]["freeze"] == {"passed": False, "reason": "UPSTREAM_BLOCKED"}


def test_internal_exception_becomes_internal_error(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    with patch("backend.tools.build_shadow_watchlist.run", side_effect=RuntimeError("boom\nsecret")):
        out = _run()
    trace = out["eligibility_traces"][0]
    assert trace["final_reason"] == "INTERNAL_ERROR"
    assert trace["error_message"] == "boom secret"
    assert out["summary"]["skipped_reasons"]["INTERNAL_ERROR"] == 1


def test_output_json_serializable(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    with patch("backend.tools.build_shadow_watchlist.run",
               return_value=_watchlist(candidates=[], headline="NO_EDGE")):
        out = _run()
    json.loads(json.dumps(out, default=str))
