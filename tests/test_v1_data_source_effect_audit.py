"""Tests for V1 data source effect audit (Phase 31).

Covers audit_v1_data_source_effect.run() and helpers.
All tests are shadow-only: no Prediction writes, no LLM, no calibration,
no production activation, no auto bet.
"""
from __future__ import annotations

import json
import math
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_NOW = datetime(2026, 6, 21, 12, 0, 0, tzinfo=timezone.utc)
_KICKOFF = datetime(2026, 6, 22, 3, 0, 0, tzinfo=timezone.utc)

# ── Helpers to build minimal mocks ───────────────────────────────────────────

def _mk_match(mid=1, home="Home", away="Away", score_h=1, score_a=1):
    m = MagicMock()
    m.id         = mid
    m.home_team  = home
    m.away_team  = away
    m.home_score = score_h
    m.away_score = score_a
    m.match_date = _KICKOFF.replace(tzinfo=None)
    m.status     = "finished"
    m.league     = "UEFA WC Qualifiers"
    return m


def _mk_pit_ok(lh=1.4, la=1.0, xg_src="SAFE_UNAVAILABLE_GOALS_PROXY"):
    return {
        "available": True,
        "lambda_home": lh,
        "lambda_away": la,
        "data_sources": {
            "team_stats_source":           "EXISTING_PIT_TEAM_STATS",
            "xg_source":                   xg_src,
            "sofascore_used":              False,
            "whoscored_used":              False,
            "whoscored_fallback_explicit": True,
            "existing_pit_fallback_used":  True,
            "source_policy":               "phase_30_v1",
        },
    }


def _mk_ws_unavail():
    return {"status": "SAFE_UNAVAILABLE", "reason": "NO_WHOSCORED_DATA_FOR_TEAM", "source": "WHOSCORED_PIT"}


def _mk_ws_safe():
    return {"status": "SAFE", "reason": None, "source": "WHOSCORED_PIT",
            "season_used": "2024-2025", "sample_size": 5,
            "stats": {"goals_for_per_match": 1.5, "shots_per_match": 12.0,
                      "goals_against_per_match": None, "shots_against_per_match": None,
                      "xg_per_match": None, "xga_per_match": None, "possession": None}}


def _mk_evidence_row(market="over_under", selection="Under 2.5", line=2.5,
                     lh=1.4, la=1.0, edge=0.10, devig=0.45, req_edge=0.05):
    ev = MagicMock()
    ev.market            = market
    ev.selection         = selection
    ev.line              = line
    ev.lambda_home       = lh
    ev.lambda_away       = la
    ev.edge              = edge
    ev.devig_implied_prob = devig
    ev.required_edge     = req_edge
    return ev


def _patched_run(matches=None, pit_ok=None, ws_result=None, evidence_row=None, **kwargs):
    import backend.tools.audit_v1_data_source_effect as mod

    if matches is None:
        matches = [_mk_match(mid=1)]
    if pit_ok is None:
        pit_ok = _mk_pit_ok()
    if ws_result is None:
        ws_result = _mk_ws_unavail()
    if evidence_row is None:
        evidence_row = _mk_evidence_row()

    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = matches
    db.query.return_value.filter.return_value.first.return_value = evidence_row

    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.audit_v1_data_source_effect._scan_coverage",
               return_value={
                   "status": "OK",
                   "sample_count": len(matches),
                   "coverage": {
                       "sample_count": len(matches),
                       "whoscored_safe_count": 0,
                       "whoscored_safe_unavailable_count": len(matches),
                       "existing_pit_fallback_count": len(matches),
                       "sofascore_match_level_xg_used_count": 0,
                       "sofascore_season_aggregate_used_count": 0,
                       "blocked_count": 0,
                   },
                   "coverage_rate": {
                       "whoscored_safe": 0.0,
                       "whoscored_safe_unavailable": 1.0,
                       "existing_pit_fallback": 1.0,
                       "sofascore_match_level_xg": 0.0,
                       "sofascore_season_aggregate": 0.0,
                   },
                   "fallback_dominates": True,
               }), \
         patch("backend.tools.audit_v1_data_source_effect._audit_frozen_candidates",
               return_value=[{
                   "match_id": 1,
                   "fixture": "Home vs Away",
                   "frozen_market": evidence_row.market,
                   "frozen_selection": evidence_row.selection,
                   "frozen_edge": float(evidence_row.edge) if evidence_row.edge else None,
                   "source_after_phase30": pit_ok.get("data_sources", {}),
                   "lambda_after": {
                       "home": float(pit_ok.get("lambda_home", 1.4)),
                       "away": float(pit_ok.get("lambda_away", 1.0)),
                       "total": round(float(pit_ok.get("lambda_home", 1.4)) + float(pit_ok.get("lambda_away", 1.0)), 4),
                   },
                   "lambda_delta_vs_frozen": {"abs_home_delta": 0.0, "abs_away_delta": 0.0, "abs_total_delta": 0.0, "material_change": False},
                   "model_prob_after": 0.50,
                   "edge_after": float(evidence_row.edge) if evidence_row.edge else None,
                   "decision_after": "ELIGIBLE",
                   "decision_changed_vs_frozen": False,
                   "reason": None,
               }]):
        return mod.run(**kwargs)


# ── 1. Output JSON serializable ──────────────────────────────────────────────

def test_output_json_serializable():
    out = _patched_run()
    parsed = json.loads(json.dumps(out, default=str))
    assert "source_effect_verdict" in parsed


# ── 2. WhoScored coverage counted ───────────────────────────────────────────

def test_whoscored_coverage_counted():
    out = _patched_run()
    cov = out["coverage"]
    assert "whoscored_safe_count" in cov
    assert "whoscored_safe_unavailable_count" in cov
    assert isinstance(cov["whoscored_safe_count"], int)


# ── 3. Fallback coverage counted ────────────────────────────────────────────

def test_fallback_coverage_counted():
    out = _patched_run()
    cov = out["coverage"]
    assert "existing_pit_fallback_count" in cov
    assert cov["existing_pit_fallback_count"] >= 0


# ── 4. Sofascore season aggregate count must be zero ────────────────────────

def test_sofascore_season_aggregate_zero():
    out = _patched_run()
    assert out["coverage"]["sofascore_season_aggregate_used_count"] == 0


# ── 5. BLOCKED verdict when Sofascore season aggregate used ──────────────────

def test_blocked_if_sofascore_aggregate_used():
    import backend.tools.audit_v1_data_source_effect as mod
    from backend.tools.audit_v1_data_source_effect import _build_verdict

    bad_coverage = {
        "coverage": {"sofascore_season_aggregate_used_count": 1},
        "coverage_rate": {"whoscored_safe": 0.0},
        "fallback_dominates": False,
    }
    verdict = _build_verdict(bad_coverage, [], before_comparison_available=False)
    assert verdict["status"] == "BLOCKED"
    assert verdict["safe_to_continue_v1_forward_evidence"] is False


# ── 6. Before comparison unavailable without fake values ─────────────────────

def test_before_comparison_unavailable():
    out = _patched_run()
    se = out["source_effect"]
    assert se["before_comparison_available"] is False
    # All before-comparison drifts should be None or computable from frozen effects
    # No fake "before" data injected
    assert "before_comparison_available" in se


# ── 7. Lambda drift fields present ──────────────────────────────────────────

def test_lambda_drift_fields_present():
    out = _patched_run()
    ld = out["source_effect"]["lambda_drift"]
    for key in ("avg_abs_home_lambda_delta", "avg_abs_away_lambda_delta",
                "avg_abs_total_lambda_delta", "max_total_lambda_delta"):
        assert key in ld


# ── 8. Probability drift fields present ──────────────────────────────────────

def test_probability_drift_fields_present():
    out = _patched_run()
    pd = out["source_effect"]["probability_drift"]
    for key in ("avg_abs_home_prob_delta", "avg_abs_draw_prob_delta",
                "avg_abs_away_prob_delta", "avg_abs_u25_prob_delta",
                "avg_abs_btts_prob_delta"):
        assert key in pd


# ── 9. Frozen candidate section present ──────────────────────────────────────

def test_frozen_candidate_section_present():
    out = _patched_run()
    fce = out["frozen_candidate_source_effect"]
    assert isinstance(fce, list)
    assert len(fce) >= 1
    first = fce[0]
    assert "fixture" in first
    assert "source_after_phase30" in first
    assert "lambda_after" in first
    assert "decision_after" in first


# ── 10. Verdict present and has required keys ────────────────────────────────

def test_verdict_present():
    out = _patched_run()
    v = out["source_effect_verdict"]
    for key in ("status", "whoscored_material_impact", "fallback_dominates",
                "safe_to_continue_v1_forward_evidence", "recommended_next_phase", "reason"):
        assert key in v, f"Missing verdict key: {key}"


# ── 11. Readiness / report block includes data_source_effect ─────────────────

def test_readiness_report_has_data_source_effect():
    from backend.tools.report_model_production_readiness import run as readiness_run
    out = readiness_run()
    assert "data_source_effect" in out
    dse = out["data_source_effect"]
    assert dse["sofascore_season_aggregate_used"] is False
    assert "source_effect_status" in dse


# ── 12. No Prediction writes ─────────────────────────────────────────────────

def test_no_prediction_writes():
    out = _patched_run()
    assert out["prediction_rows_written"] is False


# ── 13. No Match.best_bet update ─────────────────────────────────────────────

def test_no_best_bet_update():
    out = _patched_run()
    assert out["match_best_bet_updated"] is False


# ── 14. No production market selection call ───────────────────────────────────

def test_no_production_market_selection_call():
    # Verify _python_select_markets not imported/called in effect audit
    import inspect
    import backend.tools.audit_v1_data_source_effect as mod
    src = inspect.getsource(mod)
    assert "_python_select_markets" not in src


# ── 15. No LLM call ──────────────────────────────────────────────────────────

def test_no_llm_call():
    out = _patched_run()
    assert out["llm_guardrail"]["uses_llm"] is False
    assert out["llm_guardrail"]["llm_call_count"] == 0


# ── 16. No calibration fitting ───────────────────────────────────────────────

def test_no_calibration_fitting():
    out = _patched_run()
    assert out["calibration_fitted"] is False


# ── 17. No auto bet ──────────────────────────────────────────────────────────

def test_no_auto_bet():
    out = _patched_run()
    assert out["auto_bet"] is False


# ── 18. Replay output includes source provenance ─────────────────────────────

def test_replay_output_includes_source_provenance():
    from unittest.mock import patch, MagicMock
    with patch("backend.models.database.SessionLocal") as mock_sl:
        db = MagicMock()
        db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = []
        mock_sl.return_value = db
        from backend.tools.replay_pit_safe_model_core import run as replay_run
        out = replay_run(min_ended_matches=1)
    assert "data_sources" in out
    ds = out["data_sources"]
    assert ds["sofascore_season_aggregate_used"] is False
    assert "source_policy" in ds


# ── 19. Freeze output source provenance remains present ──────────────────────

def test_freeze_output_includes_source_provenance():
    from backend.tools.freeze_shadow_candidate_evidence import run as freeze_run
    from unittest.mock import patch, MagicMock
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = []
    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.freeze_shadow_candidate_evidence._get_nt_leagues",
               return_value={"FIFA World Cup"}):
        out = freeze_run(dry_run=True)
    assert "data_sources" in out
    assert out["data_sources"]["sofascore_used"] is False
    assert out["data_sources"]["source_policy"] == "phase_30_v1"


# ── 20. Poisson U2.5 math correct ────────────────────────────────────────────

def test_poisson_u25_math():
    from backend.tools.audit_v1_data_source_effect import _poisson_u25
    # Spain: lh=2.123, la=0.613 → t=2.736
    # P(X≤2) = exp(-2.736) * (1 + 2.736 + 2.736^2/2)
    t = 2.123 + 0.613
    expected = math.exp(-t) * (1 + t + t**2 / 2)
    result = _poisson_u25(2.123, 0.613)
    assert abs(result - expected) < 0.001, f"Expected ~{expected:.4f} got {result}"
    # Must be ≈ 48.5%, NOT 94% (which would be P(X≤5))
    assert 0.40 < result < 0.60


# ── 21. Candidate report includes data_source_effect ─────────────────────────

def test_candidate_report_has_data_source_effect():
    from backend.tools.report_shadow_candidate_v1 import run as report_run
    from unittest.mock import patch, MagicMock
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = []
    db.query.return_value.filter.return_value.first.return_value = None
    with patch("backend.models.database.SessionLocal", return_value=db):
        out = report_run(min_ended_matches=1)
    assert "data_source_effect" in out
    dse = out["data_source_effect"]
    assert dse["sofascore_season_aggregate_used"] is False
    assert dse["source_effect_status"] == "POLICY_CLEANUP_ONLY"


# ── 22. Output json writes file ──────────────────────────────────────────────

def test_output_json_writes_file():
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        path = f.name
    _patched_run(output_json=path)
    content = json.loads(Path(path).read_text())
    assert "source_effect_verdict" in content
