"""Tests for V1 cross-confederation bias audit (Phase 32).

All tests are shadow-only: no Prediction writes, no LLM, no calibration,
no production activation, no auto bet.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

_NOW    = datetime(2026, 6, 22, 12, 0, 0, tzinfo=timezone.utc)
_KO     = datetime(2026, 6, 21, 20, 0, 0, tzinfo=timezone.utc)

CANDIDATE_ID = "shadow_v2_pit_candidate_v1"

# ── Minimal fixture builders ──────────────────────────────────────────────────

def _mk_match(mid=1, home="Germany", away="Curacao", hs=3, as_=0, league="FIFA World Cup"):
    m = MagicMock()
    m.id          = mid
    m.home_team   = home
    m.away_team   = away
    m.home_score  = hs
    m.away_score  = as_
    m.match_date  = _KO.replace(tzinfo=None)
    m.status      = "finished"
    m.league      = league
    return m


def _mk_pit_ok(lh=2.2, la=0.6):
    return {"available": True, "lambda_home": lh, "lambda_away": la}


def _mk_h2h_odds(home=1.25, draw=5.5, away=9.0,
                 impl_home=0.77, impl_draw=0.16, impl_away=0.09):
    return {"h2h": {"home": home, "draw": draw, "away": away,
                    "implied_home": impl_home, "implied_draw": impl_draw, "implied_away": impl_away}}


# ── _poisson_probs sanity ─────────────────────────────────────────────────────

def test_poisson_probs_sums_to_1():
    from backend.tools.audit_v1_cross_confed_bias import _poisson_probs
    p = _poisson_probs(1.5, 1.0)
    total = round(p["H"] + p["D"] + p["A"], 3)
    assert abs(total - 1.0) < 0.01


def test_poisson_u25_correct():
    from backend.tools.audit_v1_cross_confed_bias import _poisson_u25
    t = 1.5 + 1.0
    expected = sum(math.exp(-t) * (t**g) / math.factorial(g) for g in range(3))
    result = _poisson_u25(1.5, 1.0)
    assert abs(result - expected) < 0.001


# ── DOG_ML_ANOMALY tag ────────────────────────────────────────────────────────

def test_dog_ml_anomaly_triggers():
    from backend.tools.audit_v1_cross_confed_bias import _tag_row
    row = {
        "model_top":    "A",
        "market_fav":   "H",
        "top_edge":     0.12,
        "top_raw_odds": 7.5,
        "home_odds":    1.3,
        "away_odds":    7.5,
        "fav_implied":  0.72,
        "cross_confed": True,
    }
    tags = _tag_row(row)
    assert "DOG_ML_ANOMALY" in tags


def test_dog_ml_anomaly_no_trigger_low_odds():
    from backend.tools.audit_v1_cross_confed_bias import _tag_row
    row = {
        "model_top":    "A",
        "market_fav":   "H",
        "top_edge":     0.12,
        "top_raw_odds": 4.0,   # < 6.0 → no DOG_ML
        "home_odds":    1.3,
        "away_odds":    4.0,
        "fav_implied":  0.72,
        "cross_confed": True,
    }
    tags = _tag_row(row)
    assert "DOG_ML_ANOMALY" not in tags


def test_dog_ml_anomaly_no_trigger_low_edge():
    from backend.tools.audit_v1_cross_confed_bias import _tag_row
    row = {
        "model_top":    "A",
        "market_fav":   "H",
        "top_edge":     0.05,   # < 0.10 → no DOG_ML
        "top_raw_odds": 8.0,
        "home_odds":    1.3,
        "away_odds":    8.0,
        "fav_implied":  0.72,
        "cross_confed": True,
    }
    tags = _tag_row(row)
    assert "DOG_ML_ANOMALY" not in tags


# ── HIGH_EDGE_ANOMALY tag ─────────────────────────────────────────────────────

def test_high_edge_anomaly_triggers():
    from backend.tools.audit_v1_cross_confed_bias import _tag_row
    row = {
        "model_top":    "H",
        "market_fav":   "H",
        "top_edge":     0.16,
        "top_raw_odds": 1.5,
        "home_odds":    1.5,
        "away_odds":    5.5,
        "fav_implied":  0.62,
        "cross_confed": False,
    }
    tags = _tag_row(row)
    assert "HIGH_EDGE_ANOMALY" in tags


def test_high_edge_anomaly_no_trigger_below_threshold():
    from backend.tools.audit_v1_cross_confed_bias import _tag_row
    row = {
        "model_top":    "H",
        "market_fav":   "H",
        "top_edge":     0.12,   # < 0.15 → no HIGH_EDGE
        "top_raw_odds": 1.5,
        "home_odds":    1.5,
        "away_odds":    5.5,
        "fav_implied":  0.62,
        "cross_confed": False,
    }
    tags = _tag_row(row)
    assert "HIGH_EDGE_ANOMALY" not in tags


# ── FAVORITE_DISAGREEMENT tag ─────────────────────────────────────────────────

def test_favorite_disagreement_triggers():
    from backend.tools.audit_v1_cross_confed_bias import _tag_row
    row = {
        "model_top":    "A",   # model picks Away
        "market_fav":   "H",   # market favors Home (implied >= 0.60)
        "top_edge":     0.08,
        "top_raw_odds": 6.5,
        "home_odds":    1.4,
        "away_odds":    6.5,
        "fav_implied":  0.68,
        "cross_confed": True,
    }
    tags = _tag_row(row)
    assert "FAVORITE_DISAGREEMENT" in tags


def test_favorite_disagreement_no_trigger_same_pick():
    from backend.tools.audit_v1_cross_confed_bias import _tag_row
    row = {
        "model_top":    "H",   # model agrees with market
        "market_fav":   "H",
        "top_edge":     0.08,
        "top_raw_odds": 1.4,
        "home_odds":    1.4,
        "away_odds":    6.5,
        "fav_implied":  0.68,
        "cross_confed": True,
    }
    tags = _tag_row(row)
    assert "FAVORITE_DISAGREEMENT" not in tags


def test_favorite_disagreement_no_trigger_low_implied():
    from backend.tools.audit_v1_cross_confed_bias import _tag_row
    row = {
        "model_top":    "A",
        "market_fav":   "H",
        "top_edge":     0.08,
        "top_raw_odds": 4.0,
        "home_odds":    2.1,
        "away_odds":    4.0,
        "fav_implied":  0.45,   # < 0.60 → no FAV_DIS
        "cross_confed": True,
    }
    tags = _tag_row(row)
    assert "FAVORITE_DISAGREEMENT" not in tags


# ── X_CONFED_DOG_ML_ANOMALY ───────────────────────────────────────────────────

def test_x_confed_dog_ml_tags_together():
    from backend.tools.audit_v1_cross_confed_bias import _tag_row
    row = {
        "model_top":    "A",
        "market_fav":   "H",
        "top_edge":     0.15,
        "top_raw_odds": 8.0,
        "home_odds":    1.25,
        "away_odds":    8.0,
        "fav_implied":  0.75,
        "cross_confed": True,
    }
    tags = _tag_row(row)
    assert "DOG_ML_ANOMALY" in tags
    assert "X_CONFED_DOG_ML_ANOMALY" in tags


def test_x_confed_dog_ml_no_trigger_same_confed():
    from backend.tools.audit_v1_cross_confed_bias import _tag_row
    row = {
        "model_top":    "A",
        "market_fav":   "H",
        "top_edge":     0.15,
        "top_raw_odds": 8.0,
        "home_odds":    1.25,
        "away_odds":    8.0,
        "fav_implied":  0.75,
        "cross_confed": False,   # same-confed → no X_CONFED
    }
    tags = _tag_row(row)
    assert "DOG_ML_ANOMALY" in tags
    assert "X_CONFED_DOG_ML_ANOMALY" not in tags


# ── Segment INSUFFICIENT_SAMPLE ──────────────────────────────────────────────

def test_segment_insufficient_sample_when_n_lt_20():
    from backend.tools.audit_v1_cross_confed_bias import _agg_segment
    rows = [{"correct": True, "brier_1x2": 0.1, "logloss_1x2": 0.5,
             "top_edge": 0.08, "model_top": "H", "market_fav": "H",
             "market_fav_correct": True, "_tags": [], "_is_candidate": False}
            for _ in range(15)]
    seg = _agg_segment(rows, "test_segment")
    assert seg["status"] == "INSUFFICIENT_SAMPLE"
    assert seg["sample_count"] == 15


def test_segment_ok_when_n_ge_20():
    from backend.tools.audit_v1_cross_confed_bias import _agg_segment
    rows = [{"correct": True, "brier_1x2": 0.1, "logloss_1x2": 0.5,
             "top_edge": 0.08, "model_top": "H", "market_fav": "H",
             "market_fav_correct": True, "_tags": [], "_is_candidate": False}
            for _ in range(20)]
    seg = _agg_segment(rows, "test_segment")
    assert seg["status"] in ("OK", "INSUFFICIENT_CANDIDATE_SAMPLE")
    assert seg["sample_count"] == 20


# ── Confederation segments exist ──────────────────────────────────────────────

def test_confederation_segments_present_in_output():
    out = _run_with_empty()
    seg_names = {s["segment"] for s in out["segments"]}
    assert "cross_confederation" in seg_names
    assert "same_confederation" in seg_names
    assert "AFC_vs_UEFA" in seg_names
    assert "CAF_vs_CONMEBOL" in seg_names


# ── Frozen candidate bias context ─────────────────────────────────────────────

def test_frozen_candidate_bias_context_exists():
    out = _run_with_empty()
    fbc = out["frozen_candidate_bias_context"]
    assert isinstance(fbc, list)
    assert len(fbc) == 4
    fixtures = {fc["fixture"] for fc in fbc}
    assert "Spain vs Saudi Arabia" in fixtures
    assert "Belgium vs IR Iran" in fixtures
    assert "Uruguay vs Cape Verde" in fixtures
    assert "New Zealand vs Egypt" in fixtures


def test_frozen_candidate_belgium_iran_tagged_dog_ml():
    out = _run_with_empty()
    fbc = {fc["fixture"]: fc for fc in out["frozen_candidate_bias_context"]}
    bel_iran = fbc["Belgium vs IR Iran"]
    assert "DOG_ML_ANOMALY" in bel_iran["tags"]
    assert "X_CONFED_DOG_ML_ANOMALY" in bel_iran["tags"]
    assert "HIGH_EDGE_ANOMALY" in bel_iran["tags"]


# ── Forward evidence reconciliation ──────────────────────────────────────────

def test_forward_evidence_reconciliation_exists():
    out = _run_with_empty()
    fwr = out["forward_evidence_reconciliation"]
    assert "evidence_rows" in fwr
    assert "current_readiness_blocker" in fwr
    assert "recommended_blocker" in fwr
    assert "consistent" in fwr


def test_forward_evidence_blocker_inconsistency():
    """4 evidence rows → current NO_FORWARD_SAMPLE is inconsistent."""
    out = _run_with_mock_evidence(4)
    fwr = out["forward_evidence_reconciliation"]
    assert fwr["evidence_rows"] == 4
    assert fwr["consistent"] is False
    assert fwr["recommended_blocker"] == "FORWARD_SAMPLE_MIN_20_NOT_MET"


def test_forward_evidence_consistent_when_zero():
    out = _run_with_mock_evidence(0)
    fwr = out["forward_evidence_reconciliation"]
    assert fwr["evidence_rows"] == 0
    assert fwr["consistent"] is True
    assert fwr["recommended_blocker"] == "NO_FORWARD_SAMPLE"


# ── Verdict ───────────────────────────────────────────────────────────────────

def test_verdict_exists_with_required_keys():
    out = _run_with_empty()
    v = out["bias_audit_verdict"]
    for key in ("x_confed_bias_detected", "dog_ml_anomaly_reliable",
                "high_edge_anomaly_reliable", "recommended_guard",
                "recommended_next_phase", "reason"):
        assert key in v, f"Missing verdict key: {key}"


def test_verdict_watch_only_when_insufficient_sample():
    out = _run_with_empty()
    v = out["bias_audit_verdict"]
    assert v["recommended_guard"] == "WATCH_ONLY"


# ── Guardrail checks ──────────────────────────────────────────────────────────

def test_no_prediction_writes():
    out = _run_with_empty()
    assert out["prediction_rows_written"] is False


def test_no_best_bet_update():
    out = _run_with_empty()
    assert out["match_best_bet_updated"] is False


def test_no_production_market_selection():
    import inspect
    import backend.tools.audit_v1_cross_confed_bias as mod
    src = inspect.getsource(mod)
    assert "_python_select_markets" not in src


def test_no_llm_call():
    out = _run_with_empty()
    assert out["llm_guardrail"]["uses_llm"] is False
    assert out["llm_guardrail"]["llm_call_count"] == 0


def test_no_calibration_fitting():
    out = _run_with_empty()
    assert out["calibration_fitted"] is False


def test_no_auto_bet():
    out = _run_with_empty()
    assert out["auto_bet"] is False


def test_output_json_serializable():
    out = _run_with_empty()
    parsed = json.loads(json.dumps(out, default=str))
    assert "bias_audit_verdict" in parsed


# ── Helpers ───────────────────────────────────────────────────────────────────

def _run_with_empty():
    return _run_with_mock_evidence(4, matches=[])


def _run_with_mock_evidence(ev_count: int, matches=None):
    import backend.tools.audit_v1_cross_confed_bias as mod

    if matches is None:
        matches = []

    ev_rows = [MagicMock(candidate_id=CANDIDATE_ID) for _ in range(ev_count)]

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = ev_rows

    with patch("backend.tools.audit_v1_cross_confed_bias._ended_nt_matches_with_odds",
               return_value=matches), \
         patch("backend.tools.audit_v1_cross_confed_bias._evidence_rows",
               return_value=ev_rows), \
         patch("backend.models.database.SessionLocal", return_value=db):
        return mod.run()
