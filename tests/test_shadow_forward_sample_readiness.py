from __future__ import annotations

import json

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


def _add_snapshot(TestSession, dbmod, **overrides):
    from backend.models.database import GraphShadowWatchlistSnapshot

    base = {
        "snapshot_id": overrides.pop("snapshot_id", "run1"),
        "match_id": overrides.pop("match_id", 1000),
        "fixture": "A vs B",
        "bookmaker": "1xBet",
        "odds_snapshot_at": "2026-06-18T01:01:32+00:00",
        "market": "UNDER_2_5",
        "raw_odds": 1.9,
        "snapshot_mode": "FORWARD",
        "is_retrospective_debug": False,
        "excluded_from_metrics": False,
        "decision_contract": "llm_free_shadow_v1",
        "uses_llm": False,
        "use_pit_lambda": True,
        "pit_lambda_status": "READY",
        "pit_feature_contract_status": "READY",
        "production_candidate_allowed": False,
        "forward_sample_eligible": True,
        "used_for_final_prediction": False,
        "production_allowed": False,
        "result_status": "pending",
    }
    base.update(overrides)
    s = TestSession()
    s.add(GraphShadowWatchlistSnapshot(**base))
    s.commit()
    s.close()


def test_only_pit_safe_llm_free_forward_snapshots_count(mem_db):
    TestSession, dbmod = mem_db
    _add_snapshot(TestSession, dbmod, match_id=1)
    _add_snapshot(TestSession, dbmod, match_id=2, use_pit_lambda=False)
    _add_snapshot(TestSession, dbmod, match_id=3, uses_llm=True)
    _add_snapshot(TestSession, dbmod, match_id=4, snapshot_mode="RETROSPECTIVE_DEBUG",
                  is_retrospective_debug=True, excluded_from_metrics=True,
                  exclusion_reason="POST_KICKOFF_DEBUG_FREEZE")
    _add_snapshot(TestSession, dbmod, match_id=5, forward_sample_eligible=False)

    from backend.tools.audit_shadow_forward_sample_readiness import run

    out = run()
    assert out["forward_snapshots"] == 4
    assert out["pit_safe_llm_free_forward_snapshots"] == 1
    assert out["retrospective_debug_snapshots"] == 1
    assert out["eligible_for_monitoring"] is False
    assert out["eligible_for_calibration"] is False
    assert out["calibration_gate"] == {
        "eligible": False,
        "reason": "INSUFFICIENT_PIT_SAFE_FORWARD_SAMPLE",
        "current_forward_sample": 1,
        "required_forward_sample": 100,
    }
    assert out["capture_blockers"] == {
        "NO_1XBET_ODDS": 0,
        "ODDS_NOT_PRE_KICKOFF": 0,
        "ODDS_STALE": 0,
        "NO_EDGE_UNDER_PIT_LAMBDA": 0,
    }
    assert out["next_action"] == "REFRESH_ODDS_OR_WAIT_FOR_MATCHES_IN_FREEZE_WINDOW"


def test_debug_snapshots_excluded(mem_db):
    TestSession, dbmod = mem_db
    _add_snapshot(TestSession, dbmod, match_id=1, snapshot_mode="RETROSPECTIVE_DEBUG",
                  is_retrospective_debug=True, excluded_from_metrics=True,
                  exclusion_reason="POST_KICKOFF_DEBUG_FREEZE")

    from backend.tools.audit_shadow_forward_sample_readiness import run

    out = run()
    assert out["pit_safe_llm_free_forward_snapshots"] == 0
    assert out["retrospective_debug_snapshots"] == 1


def test_non_pit_and_llm_used_snapshots_excluded(mem_db):
    TestSession, dbmod = mem_db
    _add_snapshot(TestSession, dbmod, match_id=1, use_pit_lambda=False)
    _add_snapshot(TestSession, dbmod, match_id=2, uses_llm=True)

    from backend.tools.audit_shadow_forward_sample_readiness import run

    out = run()
    assert out["forward_snapshots"] == 2
    assert out["pit_safe_llm_free_forward_snapshots"] == 0


def test_capture_blockers_from_freeze_json(mem_db, tmp_path):
    TestSession, dbmod = mem_db
    freeze_json = tmp_path / "freeze.json"
    freeze_json.write_text(json.dumps({
        "summary": {
            "skipped_reasons": {
                "NO_1XBET_ODDS": 2,
                "ODDS_NOT_PRE_KICKOFF": 3,
                "ODDS_STALE": 1,
                "NO_EDGE_UNDER_PIT_LAMBDA": 4,
            }
        }
    }))

    from backend.tools.audit_shadow_forward_sample_readiness import run

    out = run(freeze_json=str(freeze_json))
    assert out["capture_blockers"] == {
        "NO_1XBET_ODDS": 2,
        "ODDS_NOT_PRE_KICKOFF": 3,
        "ODDS_STALE": 1,
        "NO_EDGE_UNDER_PIT_LAMBDA": 4,
    }
