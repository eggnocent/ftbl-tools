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
    odds_snapshot_at = (
        datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    ).isoformat()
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
        "odds_snapshot_at": odds_snapshot_at,
        "warning_banner": ["SHADOW_ONLY", "UNCALIBRATED", "NOT_PRODUCTION"],
        "robustness": {"available": True, "classification": "ROBUST", "pass_rate": 1.0,
                       "min_edge": 0.0941, "median_edge": 0.1161, "warnings": []},
        "warnings": [],
        "thesis_id": "LOW_TOTALS_THESIS",
        "thesis_role": "primary",
        "correlated_with": ["UNDER_3_5"],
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


def _contract(**overrides):
    base = {
        "decision_contract": "llm_free_shadow_v1",
        "match_id": 15789,
        "used_for_final_prediction": False,
        "production_allowed": False,
        "uses_llm": False,
        "lambda_source": "production_compatible_pit",
        "bookmaker": "1xBet",
        "best_shadow_bet": {
            "market": "UNDER_2_5",
            "side": "under",
            "line": 2.5,
            "raw_odds": 1.976,
            "model_prob": 0.61,
            "edge": 0.1221,
            "tier": "ROBUST_WATCHLIST",
            "quote_bound": True,
            "decision_contract": "llm_free_shadow_v1",
            "uses_llm": False,
            "production_allowed": False,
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
    base.update(overrides)
    return base


def _run_freeze():
    from backend.tools import freeze_shadow_watchlist_snapshots as fz

    return fz.run(
        match_ids=[15789],
        prob_engine="shadow_v2",
        selector="shadow_v2",
        use_pit_lambda=True,
        decision_contract="llm_free_shadow_v1",
        include_robustness=True,
        group_correlated_markets=True,
        freeze_window_min_hours=1,
        freeze_window_max_hours=24,
    )


def test_dry_run_writes_no_snapshot(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    _seed_1xbet_odds(TestSession)
    from backend.models.database import GraphShadowWatchlistSnapshot
    from backend.tools import freeze_shadow_watchlist_snapshots as fz

    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist()), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=_contract()):
        out = fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2",
                     use_pit_lambda=True, decision_contract="llm_free_shadow_v1",
                     dry_run=True, freeze_window_min_hours=1, freeze_window_max_hours=24)

    s = TestSession()
    assert s.query(GraphShadowWatchlistSnapshot).count() == 0
    s.close()
    assert out["summary"]["dry_run"] is True
    assert out["summary"]["would_freeze"] == 1
    json.loads(json.dumps(out, default=str))


def test_normal_forward_freeze_writes_only_forward(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    _seed_1xbet_odds(TestSession)
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist()), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=_contract()):
        out = _run_freeze()
    assert out["summary"]["frozen_forward"] == 1
    assert all(r["snapshot_mode"] == "FORWARD" for r in out["frozen_snapshots"])


def test_post_kickoff_blocked(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession, kickoff_offset_hours=-2)
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist()), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=_contract()):
        out = _run_freeze()
    assert out["summary"]["frozen_forward"] == 0
    assert out["summary"]["skipped_post_kickoff"] == 1


def test_candidate_using_non_pit_lambda_is_skipped(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    _seed_1xbet_odds(TestSession)
    c = _contract(best_shadow_bet={**_contract()["best_shadow_bet"], "market": "BTTS_NO"})
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist()), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=c):
        out = _run_freeze()
    assert out["summary"]["skipped_edge_fails_under_pit_lambda"] == 1
    assert out["summary"]["skipped_reasons"]["NO_EDGE_UNDER_PIT_LAMBDA"] == 1


def test_pit_lambda_blocked_candidate_is_skipped(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    _seed_1xbet_odds(TestSession)
    blocked = _contract(
        best_shadow_bet={"status": "NOT_EXECUTABLE", "reason": "PIT_LAMBDA_BLOCKED"},
        promotion_gate={"eligible": False, "reason": "PIT_LAMBDA_BLOCKED"},
    )
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist()), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=blocked):
        out = _run_freeze()
    assert out["summary"]["skipped_pit_lambda_blocked"] == 1
    assert out["summary"]["skipped_reasons"]["PIT_LAMBDA_BLOCKED"] == 1


def test_candidate_failing_under_pit_lambda_is_skipped(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    _seed_1xbet_odds(TestSession)
    fail = _contract(best_shadow_bet={"status": "NO_EDGE", "reason": "NO_ELIGIBLE_SHADOW_CANDIDATE"})
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist()), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=fail):
        out = _run_freeze()
    assert out["summary"]["skipped_edge_fails_under_pit_lambda"] == 1
    assert out["summary"]["skipped_reasons"]["NO_EDGE_UNDER_PIT_LAMBDA"] == 1


def test_only_primary_thesis_candidate_frozen(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    _seed_1xbet_odds(TestSession)
    secondary = _candidate(market="UNDER_3_5", line=3.5, raw_odds=1.32,
                           thesis_role="correlated_secondary")
    with patch("backend.tools.build_shadow_watchlist.run",
               return_value=_watchlist([_candidate(), secondary])), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=_contract()):
        out = _run_freeze()
    assert out["summary"]["frozen_forward"] == 1
    assert [r["market"] for r in out["frozen_snapshots"]] == ["UNDER_2_5"]


def test_frozen_snapshot_phase18_fields_and_raw_quote(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    _seed_1xbet_odds(TestSession)
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist()), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=_contract()):
        out = _run_freeze()
    r = out["frozen_snapshots"][0]
    assert r["uses_llm"] is False
    assert r["use_pit_lambda"] is True
    assert r["decision_contract"] == "llm_free_shadow_v1"
    assert r["raw_odds"] == 1.976
    assert r["pit_feature_contract_status"] == "READY"
    assert r["forward_sample_eligible"] is True


def test_no_prediction_best_bet_market_selection_or_llm_call(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    _seed_1xbet_odds(TestSession)
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist()), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=_contract()) as contract_call:
        _run_freeze()
    from backend.models.database import Match, Prediction

    s = TestSession()
    assert s.query(Prediction).count() == 0
    assert s.query(Match).filter_by(id=15789).first().best_bet is None
    s.close()
    assert contract_call.call_count == 1

    import inspect
    import backend.tools.freeze_shadow_watchlist_snapshots as fz

    src = inspect.getsource(fz)
    for banned in ("openai", "ollama", "llm_service", "chat_completion",
                   "_python_select_markets", "market_service", ".best_bet ="):
        assert banned not in src


def test_skipped_reason_count_sums_to_matches_scanned(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    with patch("backend.tools.build_shadow_watchlist.run",
               return_value=_watchlist(candidates=[], headline="NO_EDGE")):
        out = _run_freeze()
    assert sum(out["summary"]["skipped_reasons"].values()) == out["summary"]["matches_scanned"]
    assert out["summary"]["accounting"]["balanced"] is True


def test_odds_not_pre_kickoff_when_odds_after_kickoff(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession, kickoff_offset_hours=6)
    future_odds = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=8)
    _seed_1xbet_odds(TestSession, fetched_at=future_odds)
    with patch("backend.tools.build_shadow_watchlist.run",
               return_value=_watchlist()), \
         patch("backend.core.prediction.shadow_decision_contract.build_llm_free_shadow_decision",
               return_value=_contract()):
        out = _run_freeze()
    assert out["summary"]["skipped_reasons"]["ODDS_NOT_PRE_KICKOFF"] == 1
    assert out["eligibility_traces"][0]["final_reason"] == "ODDS_NOT_PRE_KICKOFF"


def test_freshness_and_freeze_use_same_odds_status(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    from backend.tools.audit_forward_odds_freshness import run as freshness_run
    from backend.tools import freeze_shadow_watchlist_snapshots as fz

    with patch("backend.tools.build_shadow_watchlist.run",
               return_value=_watchlist(candidates=[], headline="NO_EDGE")):
        freeze = fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2",
                        use_pit_lambda=True, decision_contract="llm_free_shadow_v1",
                        freeze_window_min_hours=1, freeze_window_max_hours=24)
    freshness = freshness_run(match_ids=[15789])
    assert freshness["matches"][0]["status"] == freeze["eligibility_traces"][0]["final_reason"]


def test_no_silent_skip(mem_db):
    TestSession, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    with patch("backend.tools.build_shadow_watchlist.run",
               return_value=_watchlist(candidates=[], headline="NOT_EXECUTABLE")):
        out = _run_freeze()
    assert out["eligibility_traces"]
    assert all(t["final_reason"] for t in out["eligibility_traces"])
