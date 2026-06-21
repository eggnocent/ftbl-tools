"""
Tests for pit_feature_contract.py (Phase 15).

Pure logic — no DB, no network. Crafted feature snapshots + kickoff times.
"""
from __future__ import annotations

import json
from datetime import datetime

from backend.core.prediction.pit_feature_contract import (
    build_pit_feature_contract, _eval_feature,
    SAFE, UNSAFE, UNKNOWN, TRACE_ONLY, SAFE_UNAVAILABLE,
)

_KICKOFF = datetime(2026, 6, 18, 18, 0, 0)
_BEFORE = "2026-06-18T01:00:00"
_AFTER = "2026-06-18T20:00:00"


def _safe_snapshot():
    return {
        "odds_snapshot_at": _BEFORE,
        "team_stats_cutoff": "2026-06-17",
        "variance_cutoff": "2026-06-17",
        "synthetic_xg_status": "SAFE",
        "dc_rho_config_version": "dc_rho.json",
        "fifa_ranking_snapshot_at": _BEFORE,
        "lineup_source": "pre_match_confirmed",
        "player_stats_source": "pre_match",
    }


# ── 1. JSON serializable ──────────────────────────────────────────────────────

def test_output_json_serializable():
    out = build_pit_feature_contract(15789, kickoff_at=_KICKOFF, feature_snapshot={})
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["contract"] == "pit_feature_contract_v1"


# ── 2. Odds before kickoff = SAFE ─────────────────────────────────────────────

def test_odds_before_kickoff_safe():
    out = build_pit_feature_contract(
        15789, kickoff_at=_KICKOFF, feature_snapshot={"odds_snapshot_at": _BEFORE})
    odds = next(f for f in out["features"] if f["feature"] == "odds_1xbet")
    assert odds["pit_status"] == SAFE
    assert odds["blocking"] is False


# ── 3. Odds after kickoff = UNSAFE ────────────────────────────────────────────

def test_odds_after_kickoff_unsafe():
    out = build_pit_feature_contract(
        15789, kickoff_at=_KICKOFF, feature_snapshot={"odds_snapshot_at": _AFTER})
    odds = next(f for f in out["features"] if f["feature"] == "odds_1xbet")
    assert odds["pit_status"] == UNSAFE
    assert odds["blocking"] is True  # odds is required
    assert "ODDS_SNAPSHOT_AT_OR_AFTER_KICKOFF" in out["blocking_reasons"]


# ── 4. Missing cutoff = UNKNOWN ───────────────────────────────────────────────

def test_missing_cutoff_unknown():
    out = build_pit_feature_contract(15789, kickoff_at=_KICKOFF, feature_snapshot={})
    ts = next(f for f in out["features"] if f["feature"] == "team_stats")
    assert ts["pit_status"] == UNKNOWN


# ── 5. Critical UNKNOWN blocks production candidate ────────────────────────────

def test_critical_unknown_blocks():
    out = build_pit_feature_contract(15789, kickoff_at=_KICKOFF, feature_snapshot={})
    assert out["overall_status"] == "BLOCKED"
    assert out["critical_features_pit_safe"] is False


# ── 6. Trace-only feature does not block ──────────────────────────────────────

def test_trace_only_does_not_block():
    out = build_pit_feature_contract(15789, kickoff_at=_KICKOFF, feature_snapshot={})
    ws = next(f for f in out["features"] if f["feature"] == "who_scored_team_stats")
    assert ws["pit_status"] == TRACE_ONLY
    assert ws["blocking"] is False


# ── 7. team_stats_variance without cutoff blocks ──────────────────────────────

def test_variance_without_cutoff_blocks():
    out = build_pit_feature_contract(15789, kickoff_at=_KICKOFF, feature_snapshot={})
    var = next(f for f in out["features"] if f["feature"] == "team_stats_variance")
    assert var["pit_status"] == UNKNOWN
    assert var["blocking"] is True
    assert "TEAM_STATS_VARIANCE_CUTOFF_UNKNOWN" in out["blocking_reasons"]


# ── 8. Post-match player stats blocks if required ─────────────────────────────

def test_post_match_player_stats_blocks_if_required():
    row = _eval_feature("player_stats", required=True, kind="postmatch_stats",
                        snap={"player_stats_source": "post_match"}, kickoff=_KICKOFF)
    assert row["pit_status"] == UNSAFE
    assert row["blocking"] is True


# ── 9. Manager trace-only does not block ──────────────────────────────────────

def test_manager_trace_only_does_not_block():
    out = build_pit_feature_contract(15789, kickoff_at=_KICKOFF, feature_snapshot={})
    mgr = next(f for f in out["features"] if f["feature"] == "manager_context")
    assert mgr["pit_status"] == TRACE_ONLY
    assert mgr["blocking"] is False


# ── 10. All-safe snapshot can flip overall to READY ───────────────────────────

def test_all_safe_snapshot_ready():
    out = build_pit_feature_contract(
        15789, kickoff_at=_KICKOFF, feature_snapshot=_safe_snapshot())
    assert out["overall_status"] == "READY"
    assert out["critical_features_pit_safe"] is True
    assert out["blocking_reasons"] == []


# ── 11-15. Guardrails (source inspection) ─────────────────────────────────────

def test_no_db_writes():
    import inspect
    import backend.core.prediction.pit_feature_contract as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src
    assert "SessionLocal" not in src  # pure logic, no DB at all


def test_no_best_bet_update():
    import inspect
    import backend.core.prediction.pit_feature_contract as mod
    src = inspect.getsource(mod)
    assert ".best_bet =" not in src


def test_no_llm_call():
    import inspect
    import backend.core.prediction.pit_feature_contract as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat"):
        assert banned not in src


def test_no_production_market_selection():
    import inspect
    import backend.core.prediction.pit_feature_contract as mod
    src = inspect.getsource(mod)
    assert "_python_select_markets(" not in src


def test_only_1xbet_referenced():
    import inspect
    import backend.core.prediction.pit_feature_contract as mod
    src = inspect.getsource(mod)
    assert "odds_1xbet" in src
    for other in ("bet365", "pinnacle", "betfair"):
        assert other not in src.lower()


# ── DC rho safe with config version ───────────────────────────────────────────

def test_dc_rho_safe_with_version():
    out = build_pit_feature_contract(
        15789, kickoff_at=_KICKOFF,
        feature_snapshot={"dc_rho_config_version": "dc_rho.json"})
    dc = next(f for f in out["features"] if f["feature"] == "dc_rho")
    assert dc["pit_status"] == SAFE


# ── thesis_grouping always SAFE (pure logic) ──────────────────────────────────

def test_thesis_grouping_safe():
    out = build_pit_feature_contract(15789, kickoff_at=_KICKOFF, feature_snapshot={})
    tg = next(f for f in out["features"] if f["feature"] == "thesis_grouping")
    assert tg["pit_status"] == SAFE


# ── Phase 16: PIT cutoffs flip team_stats / variance / lambda to SAFE ──────────

def _pit_snapshot(variance_available=True, synthetic_xg_status="SAFE"):
    return {
        "odds_snapshot_at": _BEFORE,
        "team_stats_cutoff": "2026-06-18T09:00:00",
        "variance_cutoff": "2026-06-18T09:00:00",
        "variance_available": variance_available,
        "synthetic_xg_status": synthetic_xg_status,
        "lambda_pit_safe": True,
        "dc_rho_config_version": "dc_rho.json",
    }


def test_pit_team_stats_no_longer_block():
    out = build_pit_feature_contract(15789, kickoff_at=_KICKOFF,
                                     feature_snapshot=_pit_snapshot())
    ts = next(f for f in out["features"] if f["feature"] == "team_stats")
    assert ts["pit_status"] == SAFE
    assert ts["blocking"] is False
    assert out["overall_status"] == "READY"


def test_safe_unavailable_variance_allows_fallback():
    out = build_pit_feature_contract(
        15789, kickoff_at=_KICKOFF, feature_snapshot=_pit_snapshot(variance_available=False))
    var = next(f for f in out["features"] if f["feature"] == "team_stats_variance")
    assert var["pit_status"] == SAFE_UNAVAILABLE
    assert var["blocking"] is False
    # SAFE_UNAVAILABLE must not block the overall contract
    assert out["overall_status"] == "READY"


def test_lambda_blocked_when_team_stats_cutoff_missing():
    # No lambda_pit_safe, no team_stats_cutoff → lambda UNKNOWN (blocking).
    out = build_pit_feature_contract(15789, kickoff_at=_KICKOFF, feature_snapshot={})
    lam = next(f for f in out["features"]
               if f["feature"] == "lambda_legacy_production_compatible")
    assert lam["pit_status"] == UNKNOWN
    assert lam["blocking"] is True


def test_all_critical_safe_removes_block():
    out = build_pit_feature_contract(15789, kickoff_at=_KICKOFF,
                                     feature_snapshot=_pit_snapshot())
    assert out["critical_features_pit_safe"] is True
    assert out["blocking_reasons"] == []


# ── Phase 17: synthetic_xg_pit feature ────────────────────────────────────────

def test_synthetic_xg_pit_safe_removes_cutoff_unknown():
    out = build_pit_feature_contract(15789, kickoff_at=_KICKOFF,
                                     feature_snapshot=_pit_snapshot(synthetic_xg_status="SAFE"))
    sx = next(f for f in out["features"] if f["feature"] == "synthetic_xg_pit")
    assert sx["pit_status"] == SAFE
    assert sx["blocking"] is False
    assert "SYNTHETIC_XG_CUTOFF_UNKNOWN" not in out["blocking_reasons"]


def test_synthetic_xg_pit_safe_unavailable_allows_fallback():
    out = build_pit_feature_contract(
        15789, kickoff_at=_KICKOFF,
        feature_snapshot=_pit_snapshot(synthetic_xg_status="SAFE_UNAVAILABLE"))
    sx = next(f for f in out["features"] if f["feature"] == "synthetic_xg_pit")
    assert sx["pit_status"] == SAFE_UNAVAILABLE
    assert sx["blocking"] is False
    assert out["overall_status"] == "READY"
    assert "SYNTHETIC_XG_CUTOFF_UNKNOWN" not in out["blocking_reasons"]


def test_unsafe_season_xg_still_blocks():
    out = build_pit_feature_contract(
        15789, kickoff_at=_KICKOFF,
        feature_snapshot=_pit_snapshot(synthetic_xg_status="UNSAFE"))
    sx = next(f for f in out["features"] if f["feature"] == "synthetic_xg_pit")
    assert sx["pit_status"] == UNSAFE
    assert sx["blocking"] is True
    assert out["overall_status"] == "BLOCKED"
