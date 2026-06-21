"""Tests for audit_candidate_contract_drift.py (Phase 24)."""
from __future__ import annotations

import inspect
import json
from unittest.mock import patch


def _run(**kwargs):
    from backend.tools import audit_candidate_contract_drift as mod
    return mod.run(**kwargs)


# ── 1. Drift audit JSON serializable ─────────────────────────────────────────

def test_json_serializable():
    out = _run()
    parsed = json.loads(json.dumps(out, default=str))
    assert "candidate_id" in parsed
    assert "drift_detected" in parsed


# ── 2. No drift for valid config ─────────────────────────────────────────────

def test_no_drift_for_valid_config():
    out = _run()
    # drift_items are hard errors; warnings are advisory
    assert out["drift_items"] == [], f"unexpected drift: {out['drift_items']}"
    assert out["drift_detected"] is False


# ── 3. Drift audit detects probability engine drift ──────────────────────────

def test_detects_probability_engine_drift():
    """If a tool uses NB instead of poisson_independent, drift is flagged."""
    from backend.tools.audit_candidate_contract_drift import _check_source
    from backend.core.prediction.shadow_candidate_contract import SHADOW_V2_PIT_CANDIDATE_V1

    # Simulate a tool source that references NB but not canonical lambda
    bad_source = "nb_model.predict()  # some tool using NB\n"
    # No reference to canonical lambda → LAMBDA_MODE_DRIFT
    drifts = _check_source(bad_source, "fake_tool", SHADOW_V2_PIT_CANDIDATE_V1)
    codes = [d["code"] for d in drifts]
    assert "LAMBDA_MODE_DRIFT" in codes


# ── 4. Drift audit detects LLM usage drift ───────────────────────────────────

def test_detects_llm_usage_drift():
    from backend.tools.audit_candidate_contract_drift import _check_source
    from backend.core.prediction.shadow_candidate_contract import SHADOW_V2_PIT_CANDIDATE_V1

    llm_source = (
        "compute_production_compatible_lambda_pit(db, match_id)\n"
        "response = chat_completion('gpt-4o-mini', prompt)\n"
    )
    drifts = _check_source(llm_source, "fake_tool", SHADOW_V2_PIT_CANDIDATE_V1)
    codes = [d["code"] for d in drifts]
    assert "LLM_USAGE_DRIFT" in codes


# ── 5. Drift audit detects production flag drift ──────────────────────────────

def test_detects_production_flag_drift():
    from backend.tools.audit_candidate_contract_drift import _check_source
    from backend.core.prediction.shadow_candidate_contract import SHADOW_V2_PIT_CANDIDATE_V1

    prod_source = (
        "compute_production_compatible_lambda_pit(db, match_id)\n"
        "db.add(pred_row)\n"
        "db.commit()\n"
    )
    drifts = _check_source(prod_source, "fake_tool", SHADOW_V2_PIT_CANDIDATE_V1)
    codes = [d["code"] for d in drifts]
    assert "PRODUCTION_FLAG_DRIFT" in codes


# ── 6. Drift audit detects calibration drift ─────────────────────────────────

def test_detects_calibration_drift():
    from backend.tools.audit_candidate_contract_drift import _check_source
    from backend.core.prediction.shadow_candidate_contract import SHADOW_V2_PIT_CANDIDATE_V1

    cal_source = (
        "compute_production_compatible_lambda_pit(db, match_id)\n"
        "calibration.fit(X, y)\n"
    )
    drifts = _check_source(cal_source, "fake_tool", SHADOW_V2_PIT_CANDIDATE_V1)
    codes = [d["code"] for d in drifts]
    assert "CALIBRATION_DRIFT" in codes


# ── 7. Drift audit detects market selector drift ─────────────────────────────

def test_detects_market_selector_drift():
    from backend.tools.audit_candidate_contract_drift import _check_source
    from backend.core.prediction.shadow_candidate_contract import SHADOW_V2_PIT_CANDIDATE_V1

    mkt_source = (
        "compute_production_compatible_lambda_pit(db, match_id)\n"
        "_python_select_markets(match, odds, probs)\n"
    )
    drifts = _check_source(mkt_source, "fake_tool", SHADOW_V2_PIT_CANDIDATE_V1)
    codes = [d["code"] for d in drifts]
    assert "MARKET_SELECTOR_DRIFT" in codes


# ── 8. Tools audited list contains expected tools ─────────────────────────────

def test_tools_audited_list():
    out = _run()
    audited = out.get("tools_audited", [])
    expected = {"replay_pit_safe_model_core", "replay_pit_probability_engine_ablation",
                "report_shadow_candidate_v1", "report_model_production_readiness"}
    assert expected.issubset(set(audited))


# ── 9. Candidate_id in drift output ──────────────────────────────────────────

def test_candidate_id_in_output():
    out = _run()
    assert out["candidate_id"] == "shadow_v2_pit_candidate_v1"


# ── 10. Contract snapshot in output ──────────────────────────────────────────

def test_contract_snapshot_in_output():
    out = _run()
    snap = out.get("contract_snapshot", {})
    assert snap.get("probability_engine") == "poisson_independent"
    assert snap.get("uses_llm") is False
    assert snap.get("production_allowed") is False
    assert snap.get("bookmaker") == "1xBet"


# ── 11. No production writes in drift audit tool ─────────────────────────────

def test_no_production_writes():
    import backend.tools.audit_candidate_contract_drift as mod
    src = inspect.getsource(mod)
    # The drift audit tool checks for these strings as PATTERNS in other tools' source,
    # so it naturally contains them as string literals. Verify there are no actual *calls*.
    assert "db.add(pred" not in src, "actual db.add call found"
    assert "db.commit()" not in src, "actual db.commit call found"
    assert "match.best_bet =" not in src, "actual best_bet write found"
    assert "production_write" in src  # must declare production_write=False
    assert "used_for_final_prediction" in src


# ── 12. No LLM call in audit ─────────────────────────────────────────────────

def test_no_llm_call():
    import backend.tools.audit_candidate_contract_drift as mod
    src = inspect.getsource(mod)
    # Drift audit contains LLM call strings as detection patterns, not actual calls.
    # Verify no actual LLM API usage: response variables, client instantiation.
    assert "openai.OpenAI()" not in src
    assert "ollama.chat(" not in src
    assert "response = chat_completion" not in src
    assert "production_write" in src  # audit must declare it's read-only


# ── 13. No ML frameworks ─────────────────────────────────────────────────────

def test_no_ml_frameworks():
    import backend.tools.audit_candidate_contract_drift as mod
    src = inspect.getsource(mod)
    for banned in ("LightGBM", "XGBoost", "CatBoost"):
        assert banned not in src, f"banned: {banned}"


# ── 14. Unknown candidate_id raises ──────────────────────────────────────────

def test_unknown_candidate_id_raises():
    import pytest
    with pytest.raises(KeyError):
        _run(candidate_contract="nonexistent_xyz")


# ── 15. Readiness report updated (shadow_candidate block) ────────────────────

def test_readiness_report_has_shadow_candidate():
    from backend.tools.report_model_production_readiness import run
    out = run()
    assert "shadow_candidate" in out
    sc = out["shadow_candidate"]
    assert sc["candidate_id"] == "shadow_v2_pit_candidate_v1"
    assert sc["production_allowed"] is False
    assert sc["uses_llm"] is False
    assert sc["calibration"] == "none"
    assert sc["probability_engine"] == "poisson_independent"


# ── 16. Readiness passed includes Phase 24 milestones ────────────────────────

def test_readiness_includes_phase24_milestones():
    from backend.tools.report_model_production_readiness import run
    out = run()
    assert "SHADOW_CANDIDATE_CONTRACT_FROZEN" in out["passed"]
    assert "PROBABILITY_ENGINE_ABLATION_VALIDATED" in out["passed"]


# ── 17. Replay accepts --candidate-contract (wiring check) ───────────────────

def test_replay_accepts_candidate_contract_arg():
    from datetime import datetime
    from unittest.mock import MagicMock, patch

    kickoff = datetime(2026, 6, 1, 18, 0, 0)

    def mk_m(mid):
        m = MagicMock()
        m.id = mid; m.home_team = f"H{mid}"; m.away_team = f"A{mid}"
        m.home_score = 1; m.away_score = 0; m.match_date = kickoff
        m.league = "FIFA World Cup"
        return m

    pit = {
        "available": True, "blocked": False,
        "lambda_home": 0.9, "lambda_away": 1.5,
        "lambda_source": "compute_production_compatible_lambda_pit",
        "dc_applied": True, "opponent_adjustment_applied": True,
        "warnings": [], "trace": [],
    }

    with patch("backend.models.database.SessionLocal", return_value=MagicMock()), \
         patch("backend.tools.replay_pit_safe_model_core._ended_matches",
               return_value=[mk_m(i) for i in range(5)]), \
         patch("backend.tools.replay_pit_safe_model_core._production_pit_lambda",
               return_value=pit), \
         patch("backend.tools.replay_pit_safe_model_core._synthetic_xg_asof",
               return_value={"xg_available": False}), \
         patch("backend.tools.replay_pit_safe_model_core._team_stats_asof",
               return_value={}), \
         patch("backend.tools.replay_pit_safe_model_core._aware",
               side_effect=lambda v: v):
        from backend.tools.replay_pit_safe_model_core import run as replay_run
        out = replay_run(min_ended_matches=5,
                         candidate_contract="shadow_v2_pit_candidate_v1")
    assert out.get("candidate_contract") is not None
    assert out["candidate_contract"]["candidate_id"] == "shadow_v2_pit_candidate_v1"


# ── 18. Engine ablation accepts --candidate-contract ─────────────────────────

def test_engine_ablation_accepts_candidate_contract():
    from datetime import datetime
    from unittest.mock import MagicMock, patch

    kickoff = datetime(2026, 6, 1, 18, 0, 0)

    def mk_m(mid):
        m = MagicMock()
        m.id = mid; m.home_team = f"H{mid}"; m.away_team = f"A{mid}"
        m.home_score = 1; m.away_score = 2; m.match_date = kickoff
        m.league = "FIFA World Cup"
        return m

    pit = {
        "available": True, "blocked": False,
        "lambda_home": 0.835, "lambda_away": 1.703,
        "lambda_source": "compute_production_compatible_lambda_pit",
        "dc_applied": True, "opponent_adjustment_applied": True,
        "warnings": [], "trace": [],
    }

    var = {"variance_available": True, "goals_for_var": 0.8, "n_matches": 12}

    with patch("backend.models.database.SessionLocal", return_value=MagicMock()), \
         patch("backend.tools.replay_pit_safe_model_core._ended_matches",
               return_value=[mk_m(i) for i in range(5)]), \
         patch("backend.tools.replay_pit_safe_model_core._production_pit_lambda",
               return_value=pit), \
         patch("backend.tools.replay_pit_safe_model_core._team_variance_asof",
               return_value=var), \
         patch("backend.tools.replay_pit_safe_model_core._aware",
               side_effect=lambda v: v), \
         patch("backend.services.odds_service.get_odds_summary", return_value={}):
        from backend.tools.replay_pit_probability_engine_ablation import run as ablation_run
        out = ablation_run(min_ended_matches=5,
                           candidate_contract="shadow_v2_pit_candidate_v1")
    assert out.get("candidate_contract") is not None
    cc = out["candidate_contract"]
    assert cc["candidate_id"] == "shadow_v2_pit_candidate_v1"
    assert cc["probability_engine"] == "poisson_independent"
