from __future__ import annotations

import inspect
import json
from datetime import datetime, timedelta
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


def _add_match(s, dbmod, mid, home, away, date, hs, aw, xg=None,
               league="FIFA World Cup"):
    s.add(dbmod.Match(id=mid, home_team=home, away_team=away,
                      league=league, match_date=date,
                      status="finished", home_score=hs, away_score=aw))
    if xg is not None:
        s.add(dbmod.MatchStatistics(match_id=mid, home_xg=xg[0], away_xg=xg[1]))


def _seed_replay_sample(TestSession, dbmod, with_xg=True):
    cutoff = datetime(2026, 6, 18, 9, 0, 0)
    s = TestSession()
    for i in range(6):
        dt = cutoff - timedelta(days=80 - i)
        _add_match(s, dbmod, 100 + i, "A", f"AOpp{i}", dt, 2, 1,
                   xg=(1.6, 0.8) if with_xg else None,
                   league="Historical Friendly")
        _add_match(s, dbmod, 200 + i, "B", f"BOpp{i}", dt, 1, 1,
                   xg=(1.1, 1.2) if with_xg else None,
                   league="Historical Friendly")
    # Wild target xG must not leak into as-of stats.
    _add_match(s, dbmod, 15789, "A", "B", cutoff, 1, 0, xg=(9.0, 9.0))
    s.commit()
    s.close()


def _run(**kwargs):
    from backend.tools.replay_pit_safe_model_core import run

    return run(min_ended_matches=1, **kwargs)


def test_output_json_serializable(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod)
    out = _run()
    json.loads(json.dumps(out, default=str))


def test_all_required_pit_lambda_modes_appear(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod)
    out = _run()
    for mode in (
        "goals_only_pit",
        "synthetic_xg_pit_or_goals_fallback",
        "production_compatible_pit",
        "shadow_v2_pit",
        "legacy_non_pit_reference",
    ):
        assert mode in out["lambda_modes"]
        assert mode in out["metrics_by_mode"]


def test_target_match_excluded_from_asof_stats(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod)
    out = _run()
    row = next(r for r in out["matches"] if r["match_id"] == 15789)
    assert row["pit_check"]["target_match_excluded"] is True
    assert row["mode_sources"]["production_compatible_pit"]["feature_cutoffs"]["team_stats"].startswith("2026-06-18")


def test_unsafe_season_aggregate_is_rejected(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod)
    unsafe = {
        "pit_safe": False,
        "xg_available": False,
        "source": "SEASON_AGGREGATE_REJECTED_NO_CUTOFF",
        "n_matches": 6,
    }
    with patch("backend.tools.replay_pit_safe_model_core._synthetic_xg_asof",
               return_value=unsafe):
        out = _run()
    assert out["summary"]["skipped_reasons"]["XG_UNSAFE_SEASON_AGGREGATE"] == 1


def test_safe_unavailable_xg_falls_back_to_goals(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod, with_xg=False)
    out = _run()
    row = next(r for r in out["matches"] if r["match_id"] == 15789)
    mode = row["lambda_modes"]["synthetic_xg_pit_or_goals_fallback"]
    assert mode["available"] is True
    assert mode["pit_status"] == "SAFE_UNAVAILABLE_GOALS_FALLBACK"


def test_pit_blocked_match_is_skipped_with_reason(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod)
    blocked = {"available": False, "blocked": True, "reason": "INSUFFICIENT_PRIOR_MATCHES"}
    with patch("backend.tools.replay_pit_safe_model_core._production_pit_lambda",
               return_value=blocked):
        out = _run()
    assert out["summary"]["skipped_reasons"]["PIT_LAMBDA_BLOCKED"] == 1


def test_metrics_include_brier_logloss_mae_rmse(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod)
    out = _run()
    metrics = out["metrics_by_mode"]["production_compatible_pit"]
    for key in (
        "brier_1x2",
        "logloss_1x2",
        "top_pick_accuracy",
        "brier_under_2_5",
        "logloss_under_2_5",
        "total_goals_mae",
        "total_goals_rmse",
        "home_goals_mae",
        "away_goals_mae",
    ):
        assert key in metrics


def test_legacy_non_pit_reference_is_not_production_candidate(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod)
    out = _run()
    meta = out["mode_metadata"]["legacy_non_pit_reference"]
    assert meta["pit_safe"] is False
    assert meta["production_candidate_mode"] is False


def test_model_core_verdict_exists_and_blocks_production(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod)
    out = _run()
    verdict = out["model_core_verdict"]
    assert verdict["best_pit_mode"]
    assert verdict["production_candidate"] is False
    assert verdict["reason"] == "NO_FORWARD_SAMPLE_AND_NO_CALIBRATION"


def test_case_study_15789_detects_decision_flip_if_applicable(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod)
    legacy = {"available": True, "lambda_home": 0.7, "lambda_away": 0.7}
    pit = {"available": True, "blocked": False, "lambda_home": 1.8, "lambda_away": 1.6}
    with patch("backend.tools.replay_pit_safe_model_core._under25_implied",
               return_value=0.55), \
         patch("backend.tools.replay_pit_safe_model_core._legacy_non_pit_lambda",
               return_value=legacy), \
         patch("backend.tools.replay_pit_safe_model_core._production_pit_lambda",
               return_value=pit):
        out = _run(include_case_study=15789)
    cs = out["case_study"]
    assert cs["decision_flip"] is True
    assert cs["diagnosis"] == "NON_PIT_EDGE_REMOVED_BY_PIT_LAMBDA"


def test_no_prediction_writes_or_best_bet_update(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod)
    _run()
    s = TestSession()
    assert s.query(dbmod.Prediction).count() == 0
    assert s.query(dbmod.Match).filter_by(id=15789).first().best_bet is None
    s.close()


def test_no_production_selection_llm_or_calibration_fitting():
    import backend.tools.replay_pit_safe_model_core as mod

    src = inspect.getsource(mod)
    for banned in (
        "market_service",
        "_python_select_markets",
        "openai",
        "ollama",
        "llm_service",
        "chat_completion",
        "LogisticRegression",
        "IsotonicRegression",
        ".fit(",
        ".best_bet =",
        "db.add(",
        "db.commit(",
    ):
        assert banned not in src


def test_1xbet_only_when_odds_are_used(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod)
    with pytest.raises(ValueError, match="1xBet"):
        _run(odds_bookmaker="Bet365")


# ── Phase 21: canonical PIT lambda adapter alignment ──────────────────────────

def test_production_pit_lambda_calls_canonical_adapter():
    from backend.tools import replay_pit_safe_model_core as mod
    from datetime import datetime
    sentinel = {"available": True, "blocked": False, "lambda_home": 0.835,
                "lambda_away": 1.703, "total_lambda": 2.538, "dc_applied": True,
                "synthetic_xg_status": "SAFE_UNAVAILABLE", "feature_cutoffs": {},
                "trace": [], "warnings": []}
    with patch("backend.core.prediction.pit_lambda_adapter."
               "compute_production_compatible_lambda_pit", return_value=sentinel) as m:
        out = mod._production_pit_lambda(object(), 15789, datetime(2026, 6, 18),
                                         use_pit_synthetic_xg=True)
    assert m.called
    assert out["lambda_source"] == "compute_production_compatible_lambda_pit"
    assert out["lambda_home"] == 0.835 and out["lambda_away"] == 1.703


def test_production_pit_provenance_fields():
    from backend.tools import replay_pit_safe_model_core as mod
    from datetime import datetime
    res = {"available": True, "blocked": False, "lambda_home": 0.84, "lambda_away": 1.7,
           "total_lambda": 2.54, "dc_applied": True, "synthetic_xg_status": "SAFE",
           "feature_cutoffs": {}, "trace": [], "warnings": []}
    with patch("backend.core.prediction.pit_lambda_adapter."
               "compute_production_compatible_lambda_pit", return_value=res):
        out = mod._production_pit_lambda(object(), 1, datetime(2026, 1, 1))
    assert out["dc_applied"] is True
    assert out["opponent_adjustment_applied"] is True
    assert out["fallback_used"] is False
    assert out["effective_mode"] == "production_compatible_pit"


def test_dc_unavailable_explicit_fallback_label():
    from backend.tools import replay_pit_safe_model_core as mod
    from datetime import datetime
    res = {"available": True, "blocked": False, "lambda_home": 1.5, "lambda_away": 1.6,
           "total_lambda": 3.1, "dc_applied": False, "synthetic_xg_status": "SAFE_UNAVAILABLE",
           "feature_cutoffs": {}, "trace": [], "warnings": []}
    with patch("backend.core.prediction.pit_lambda_adapter."
               "compute_production_compatible_lambda_pit", return_value=res):
        out = mod._production_pit_lambda(object(), 1, datetime(2026, 1, 1))
    # No silent fallback: explicit flags + reason + warning
    assert out["fallback_used"] is True
    assert out["fallback_reason"] == "PIT_DC_INPUT_UNAVAILABLE"
    assert out["effective_mode"] == "production_compatible_pit_fallback_goals_only"
    assert "PIT_DC_INPUT_UNAVAILABLE" in out["warnings"]


def test_case_study_exposes_lambda_provenance(mem_db):
    TestSession, dbmod = mem_db
    _seed_replay_sample(TestSession, dbmod)
    res = {"available": True, "blocked": False, "lambda_home": 0.835, "lambda_away": 1.703,
           "total_lambda": 2.538, "dc_applied": True, "synthetic_xg_status": "SAFE",
           "feature_cutoffs": {}, "trace": [], "warnings": []}
    with patch("backend.tools.replay_pit_safe_model_core._under25_implied", return_value=0.4879), \
         patch("backend.core.prediction.pit_lambda_adapter."
               "compute_production_compatible_lambda_pit", return_value=res):
        out = _run(include_case_study=15789)
    cs = out["case_study"]
    assert cs["lambda_source"] == "compute_production_compatible_lambda_pit"
    assert cs["dc_applied"] is True
    assert cs["opponent_adjustment_applied"] is True
    assert "canonical_pit_edge" in cs
