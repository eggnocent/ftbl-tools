"""
PIT-safe model core historical replay.

Diagnostics/shadow-only replay for validating leak-free lambda inputs. This tool
does not write Prediction rows, does not update Match.best_bet, does not fit
calibration, and does not activate any production path.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import statistics
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

BOOKMAKER = "1xBet"
LAMBDA_MODES = (
    "goals_only_pit",
    "synthetic_xg_pit_or_goals_fallback",
    "production_compatible_pit",
    "shadow_v2_pit",
    "legacy_non_pit_reference",
)
PIT_MODES = tuple(m for m in LAMBDA_MODES if m != "legacy_non_pit_reference")


def _aware(v) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, str):
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _mean(values: list[float]) -> float | None:
    return round(statistics.mean(values), 6) if values else None


def _safe_prob(p: float | None) -> float | None:
    if p is None:
        return None
    return max(0.0001, min(0.9999, float(p)))


def _logloss(p: float | None, actual: int) -> float | None:
    p = _safe_prob(p)
    if p is None:
        return None
    return -(actual * math.log(p) + (1 - actual) * math.log(1 - p))


def _logloss_multiclass(probs: dict, actual_key: str) -> float | None:
    return None if actual_key not in probs else -math.log(_safe_prob(probs.get(actual_key)) or 0.0001)


def _brier_1x2(probs: dict, actual_key: str) -> float | None:
    keys = ("home", "draw", "away")
    if any(probs.get(k) is None for k in keys) or actual_key not in keys:
        return None
    return sum((float(probs[k]) - (1.0 if k == actual_key else 0.0)) ** 2 for k in keys)


def _actual_1x2(match) -> str | None:
    if match.home_score is None or match.away_score is None:
        return None
    if match.home_score > match.away_score:
        return "home"
    if match.away_score > match.home_score:
        return "away"
    return "draw"


def _team_stats_asof(db, team: str, cutoff_at: datetime, match_id: int,
                     min_matches: int = 5) -> dict:
    from backend.core.prediction.pit_team_stats import build_team_stats_asof

    return build_team_stats_asof(db, team, cutoff_at, match_id, min_matches=min_matches)


def _team_variance_asof(db, team: str, cutoff_at: datetime, match_id: int) -> dict:
    from backend.core.prediction.pit_team_stats import build_team_variance_asof

    return build_team_variance_asof(db, team, cutoff_at, match_id)


def _synthetic_xg_asof(db, team: str, cutoff_at: datetime, match_id: int,
                       min_matches: int = 5) -> dict:
    from backend.core.prediction.pit_xg_adapter import build_synthetic_xg_asof

    return build_synthetic_xg_asof(db, team, cutoff_at, match_id, min_matches=min_matches)


def _production_pit_lambda(db, match_id: int, cutoff_at: datetime,
                           use_pit_synthetic_xg: bool = True,
                           match=None,
                           asof_h: dict | None = None,
                           asof_a: dict | None = None,
                           xg_h: dict | None = None,
                           xg_a: dict | None = None) -> dict:
    """Canonical PIT lambda (Phase 21 fix).

    Delegates to compute_production_compatible_lambda_pit so the replay's
    production_compatible_pit lambda is IDENTICAL to the Phase 16 canonical
    adapter — including the leak-free DC opponent-adjustment. No more goals-only
    re-implementation. (asof_*/xg_* args are accepted for back-compat but the
    canonical adapter recomputes them leak-free internally.)
    """
    from backend.core.prediction.pit_lambda_adapter import (
        compute_production_compatible_lambda_pit)

    res = compute_production_compatible_lambda_pit(
        db, int(match_id), cutoff_at=cutoff_at, include_trace=True,
        use_pit_synthetic_xg=use_pit_synthetic_xg)
    if res.get("blocked") or not res.get("available"):
        return {
            "available": False, "blocked": True,
            "reason": res.get("reason", "PIT_LAMBDA_BLOCKED"),
            "lambda_source": "compute_production_compatible_lambda_pit",
            "warnings": res.get("warnings", []),
        }

    dc_applied = bool(res.get("dc_applied"))
    fallback_used = not dc_applied
    warnings = list(res.get("warnings", []))
    if fallback_used and "PIT_DC_INPUT_UNAVAILABLE" not in warnings:
        warnings.append("PIT_DC_INPUT_UNAVAILABLE")
    return {
        "available": True,
        "blocked": False,
        "lambda_home": res["lambda_home"],
        "lambda_away": res["lambda_away"],
        "total_lambda": res["total_lambda"],
        "synthetic_xg_status": res.get("synthetic_xg_status"),
        "feature_cutoffs": res.get("feature_cutoffs", {}),
        "trace": res.get("trace", []),
        "warnings": sorted(set(warnings)),
        "pit_safe": True,
        # Phase 21 provenance
        "lambda_source": "compute_production_compatible_lambda_pit",
        "dc_applied": dc_applied,
        "opponent_adjustment_applied": dc_applied,
        "fallback_used": fallback_used,
        "fallback_reason": "PIT_DC_INPUT_UNAVAILABLE" if fallback_used else None,
        "effective_mode": ("production_compatible_pit_fallback_goals_only"
                           if fallback_used else "production_compatible_pit"),
    }


def _legacy_non_pit_lambda(db, match) -> dict:
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    from backend.models.database import Match

    def _full_sample_side(team: str) -> dict:
        rows = db.query(Match).filter(
            (Match.home_team == team) | (Match.away_team == team),
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
        ).all()
        gf = []
        ga = []
        for row in rows:
            if row.home_team == team:
                gf.append(float(row.home_score)); ga.append(float(row.away_score))
            else:
                gf.append(float(row.away_score)); ga.append(float(row.home_score))
        if not gf:
            return {}
        return {
            "stats_source": "full_sample_goals_non_pit_reference",
            "league": match.league,
            "xg_per_match": round(statistics.mean(gf), 4),
            "xg_home_pm": round(statistics.mean(gf), 4),
            "xg_away_pm": round(statistics.mean(gf), 4),
            "xga_per_match": round(statistics.mean(ga), 4),
            "xga_home_pm": round(statistics.mean(ga), 4),
            "xga_away_pm": round(statistics.mean(ga), 4),
            "avg_goals_for": round(statistics.mean(gf), 4),
            "avg_goals_against": round(statistics.mean(ga), 4),
        }

    home_stats = _full_sample_side(match.home_team)
    away_stats = _full_sample_side(match.away_team)
    if not home_stats or not away_stats:
        return {"available": False, "reason": "NON_PIT_REFERENCE_UNAVAILABLE", "pit_safe": False}
    lh, la, meta = compute_legacy_lambda(home_stats, away_stats, match.league, market_odds=None)
    return {
        "available": True,
        "lambda_home": round(lh, 4),
        "lambda_away": round(la, 4),
        "warnings": meta.get("warnings", []),
        "pit_safe": False,
    }


def _pit_feature_snapshot(asof_h: dict, asof_a: dict, xg_h: dict, xg_a: dict) -> dict:
    def _side(asof: dict, xg: dict) -> dict:
        gf = asof.get("goals_for_mean")
        ga = asof.get("goals_against_mean")
        xgf = xg.get("xg_for_mean") if xg.get("xg_available") else gf
        xga = xg.get("xg_against_mean") if xg.get("xg_available") else ga
        return {
            "matches_played": asof.get("n_matches"),
            "home_matches_played": asof.get("n_matches"),
            "away_matches_played": asof.get("n_matches"),
            "avg_goals_for": gf,
            "avg_goals_against": ga,
            "xg_per_match": xgf,
            "xga_per_match": xga,
            "xg_home_pm": xgf,
            "xg_away_pm": xgf,
            "xga_home_pm": xga,
            "xga_away_pm": xga,
        }

    return {"home_stats": _side(asof_h, xg_h), "away_stats": _side(asof_a, xg_a)}


def _shadow_v2_pit_lambda(match, base_lh: float, base_la: float,
                          feature_snapshot: dict) -> dict:
    from backend.core.prediction.lambda_trace_v2 import build_lambda_trace_v2

    trace = build_lambda_trace_v2(
        match=match,
        legacy_lambda={"home": base_lh, "away": base_la},
        feature_snapshot=feature_snapshot,
        graph_data={},
        odds_data=None,
        include_trace=True,
    )
    sl = trace.get("shadow_lambda") or {}
    return {
        "available": sl.get("home") is not None and sl.get("away") is not None,
        "lambda_home": sl.get("home"),
        "lambda_away": sl.get("away"),
        "trace": trace,
        "warnings": trace.get("warnings", []),
        "pit_safe": True,
    }


def _variance_context(var_h: dict, var_a: dict) -> dict:
    n_h = var_h.get("n_matches")
    n_a = var_a.get("n_matches")
    n = min(n_h, n_a) if n_h is not None and n_a is not None else (n_h or n_a)
    return {
        "var_home": var_h.get("goals_for_var") if var_h.get("variance_available") else None,
        "var_away": var_a.get("goals_for_var") if var_a.get("variance_available") else None,
        "n_matches": n,
    }


def _probabilities(lam_h: float, lam_a: float, match_context: dict,
                   variance_context: dict) -> dict:
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2

    return build_shadow_probabilities_v2(
        lambda_home=float(lam_h),
        lambda_away=float(lam_a),
        match_context=match_context,
        variance_context=variance_context,
    )


def _evaluate_mode(match, mode: str, lam_h: float | None, lam_a: float | None,
                   match_context: dict, variance_context: dict) -> dict:
    if lam_h is None or lam_a is None:
        return {"mode": mode, "available": False, "reason": "LAMBDA_NOT_AVAILABLE"}

    actual_key = _actual_1x2(match)
    total_goals = int(match.home_score + match.away_score)
    under_actual = 1 if total_goals <= 2 else 0
    probs_out = _probabilities(lam_h, lam_a, match_context, variance_context)
    markets = probs_out.get("markets") or {}
    p1x2 = markets.get("1x2") or {}
    totals = markets.get("totals") or {}
    under_p = totals.get("under_2_5")
    top_pick = max(p1x2, key=lambda k: p1x2.get(k, 0), default=None)

    return {
        "mode": mode,
        "available": True,
        "lambda_home": round(float(lam_h), 4),
        "lambda_away": round(float(lam_a), 4),
        "probabilities": {
            "1x2": p1x2,
            "under_2_5": under_p,
        },
        "metrics": {
            "brier_1x2": _brier_1x2(p1x2, actual_key),
            "logloss_1x2": _logloss_multiclass(p1x2, actual_key),
            "top_pick_correct": 1 if top_pick == actual_key else 0,
            "brier_under_2_5": ((float(under_p) - under_actual) ** 2
                                if under_p is not None else None),
            "logloss_under_2_5": _logloss(under_p, under_actual),
            "total_goals_abs_error": abs((float(lam_h) + float(lam_a)) - total_goals),
            "total_goals_sq_error": ((float(lam_h) + float(lam_a)) - total_goals) ** 2,
            "home_goals_abs_error": abs(float(lam_h) - int(match.home_score)),
            "away_goals_abs_error": abs(float(lam_a) - int(match.away_score)),
        },
        "warnings": probs_out.get("warnings", []),
    }


def _empty_metrics() -> dict:
    return {
        "n": 0,
        "brier_1x2": None,
        "logloss_1x2": None,
        "top_pick_accuracy": None,
        "brier_under_2_5": None,
        "logloss_under_2_5": None,
        "total_goals_mae": None,
        "total_goals_rmse": None,
        "home_goals_mae": None,
        "away_goals_mae": None,
    }


def _aggregate_metrics(rows: list[dict]) -> dict:
    available = [r for r in rows if r.get("available")]
    if not available:
        return _empty_metrics()
    metrics = [r["metrics"] for r in available]
    sq = [m["total_goals_sq_error"] for m in metrics if m.get("total_goals_sq_error") is not None]
    return {
        "n": len(available),
        "brier_1x2": _mean([m["brier_1x2"] for m in metrics if m.get("brier_1x2") is not None]),
        "logloss_1x2": _mean([m["logloss_1x2"] for m in metrics if m.get("logloss_1x2") is not None]),
        "top_pick_accuracy": _mean([m["top_pick_correct"] for m in metrics if m.get("top_pick_correct") is not None]),
        "brier_under_2_5": _mean([m["brier_under_2_5"] for m in metrics if m.get("brier_under_2_5") is not None]),
        "logloss_under_2_5": _mean([m["logloss_under_2_5"] for m in metrics if m.get("logloss_under_2_5") is not None]),
        "total_goals_mae": _mean([m["total_goals_abs_error"] for m in metrics if m.get("total_goals_abs_error") is not None]),
        "total_goals_rmse": round(math.sqrt(statistics.mean(sq)), 6) if sq else None,
        "home_goals_mae": _mean([m["home_goals_abs_error"] for m in metrics if m.get("home_goals_abs_error") is not None]),
        "away_goals_mae": _mean([m["away_goals_abs_error"] for m in metrics if m.get("away_goals_abs_error") is not None]),
    }


def _blocked_match(match, reason: str, pit_check: dict | None = None,
                   details: dict | None = None) -> dict:
    return {
        "match_id": int(match.id),
        "fixture": f"{match.home_team} vs {match.away_team}",
        "kickoff_at": _aware(match.match_date).isoformat() if _aware(match.match_date) else None,
        "skipped": True,
        "skip_reason": reason,
        "pit_check": pit_check or {},
        "details": details or {},
    }


def _target_match_excluded(*rows: dict) -> bool:
    return not any(r.get("target_match_excluded") is False for r in rows if isinstance(r, dict))


def _replay_match(db, match) -> dict:
    kickoff = _aware(match.match_date)
    if kickoff is None:
        return _blocked_match(match, "CUTOFF_AT_MISSING")

    asof_h = _team_stats_asof(db, match.home_team, kickoff, int(match.id))
    asof_a = _team_stats_asof(db, match.away_team, kickoff, int(match.id))
    var_h = _team_variance_asof(db, match.home_team, kickoff, int(match.id))
    var_a = _team_variance_asof(db, match.away_team, kickoff, int(match.id))
    xg_h = _synthetic_xg_asof(db, match.home_team, kickoff, int(match.id))
    xg_a = _synthetic_xg_asof(db, match.away_team, kickoff, int(match.id))

    target_excluded = _target_match_excluded(asof_h, asof_a, var_h, var_a, xg_h, xg_a)
    xg_sources = {xg_h.get("source"), xg_a.get("source")}
    xg_unsafe = any(s == "SEASON_AGGREGATE_REJECTED_NO_CUTOFF" for s in xg_sources)
    xg_pit_status = "SAFE" if xg_h.get("xg_available") and xg_a.get("xg_available") else "SAFE_UNAVAILABLE"
    pit_check = {
        "cutoff_at": kickoff.isoformat(),
        "target_match_excluded": target_excluded,
        "team_stats_pit_safe": bool(asof_h.get("pit_safe") and asof_a.get("pit_safe")),
        "xg_pit_status": xg_pit_status,
        "lambda_pit_safe": True,
    }

    if not target_excluded:
        return _blocked_match(match, "TARGET_MATCH_NOT_EXCLUDED", pit_check)
    if xg_unsafe or xg_h.get("pit_safe") is False or xg_a.get("pit_safe") is False:
        return _blocked_match(match, "XG_UNSAFE_SEASON_AGGREGATE", pit_check)
    if not (asof_h.get("available") and asof_a.get("available")):
        return _blocked_match(match, "PIT_TEAM_STATS_BLOCKED", pit_check,
                              {"home_asof": asof_h, "away_asof": asof_a})

    prod = _production_pit_lambda(
        db,
        int(match.id),
        kickoff,
        use_pit_synthetic_xg=True,
        match=match,
        asof_h=asof_h,
        asof_a=asof_a,
        xg_h=xg_h,
        xg_a=xg_a,
    )
    if prod.get("blocked") or not prod.get("available"):
        pit_check["lambda_pit_safe"] = False
        return _blocked_match(match, "PIT_LAMBDA_BLOCKED", pit_check, prod)

    goals_lh = asof_h.get("goals_for_mean")
    goals_la = asof_a.get("goals_for_mean")
    if xg_h.get("xg_available") and xg_a.get("xg_available"):
        syn_lh = xg_h.get("xg_for_mean")
        syn_la = xg_a.get("xg_for_mean")
        synthetic_mode_status = "SAFE"
    else:
        syn_lh = goals_lh
        syn_la = goals_la
        synthetic_mode_status = "SAFE_UNAVAILABLE_GOALS_FALLBACK"

    feature_snapshot = _pit_feature_snapshot(asof_h, asof_a, xg_h, xg_a)
    shadow = _shadow_v2_pit_lambda(
        match,
        float(prod["lambda_home"]),
        float(prod["lambda_away"]),
        feature_snapshot,
    )
    legacy = _legacy_non_pit_lambda(db, match)

    match_context = {
        "is_nt": True,
        "is_cup": False,
        "league": match.league,
    }
    variance = _variance_context(var_h, var_a)
    modes = {
        "goals_only_pit": _evaluate_mode(match, "goals_only_pit", goals_lh, goals_la, match_context, variance),
        "synthetic_xg_pit_or_goals_fallback": _evaluate_mode(match, "synthetic_xg_pit_or_goals_fallback", syn_lh, syn_la, match_context, variance),
        "production_compatible_pit": _evaluate_mode(match, "production_compatible_pit", prod.get("lambda_home"), prod.get("lambda_away"), match_context, variance),
        "shadow_v2_pit": _evaluate_mode(match, "shadow_v2_pit", shadow.get("lambda_home"), shadow.get("lambda_away"), match_context, variance),
        "legacy_non_pit_reference": _evaluate_mode(match, "legacy_non_pit_reference", legacy.get("lambda_home"), legacy.get("lambda_away"), match_context, variance),
    }
    modes["synthetic_xg_pit_or_goals_fallback"]["pit_status"] = synthetic_mode_status
    modes["legacy_non_pit_reference"]["production_candidate"] = False
    modes["legacy_non_pit_reference"]["pit_safe"] = False

    return {
        "match_id": int(match.id),
        "fixture": f"{match.home_team} vs {match.away_team}",
        "kickoff_at": kickoff.isoformat(),
        "actual": {
            "home_score": match.home_score,
            "away_score": match.away_score,
            "total_goals": match.home_score + match.away_score,
            "result_1x2": _actual_1x2(match),
        },
        "skipped": False,
        "pit_check": pit_check,
        "lambda_modes": modes,
        "mode_sources": {
            "synthetic_xg_status": synthetic_mode_status,
            "production_compatible_pit": {
                "lambda_source": prod.get("lambda_source"),
                "dc_applied": prod.get("dc_applied"),
                "opponent_adjustment_applied": prod.get("opponent_adjustment_applied"),
                "fallback_used": prod.get("fallback_used"),
                "fallback_reason": prod.get("fallback_reason"),
                "effective_mode": prod.get("effective_mode"),
                "synthetic_xg_status": prod.get("synthetic_xg_status"),
                "feature_cutoffs": prod.get("feature_cutoffs"),
                "warnings": prod.get("warnings", []),
            },
        },
    }


def _mode_score(metrics: dict) -> float | None:
    return metrics.get("logloss_1x2") if metrics.get("logloss_1x2") is not None else metrics.get("brier_1x2")


def _verdict(metrics_by_mode: dict) -> dict:
    scored = [
        (mode, _mode_score(metrics_by_mode.get(mode) or {}))
        for mode in PIT_MODES
        if (metrics_by_mode.get(mode) or {}).get("n", 0) > 0
    ]
    scored = [(m, s) for m, s in scored if s is not None]
    best_pit_mode = min(scored, key=lambda x: x[1])[0] if scored else "production_compatible_pit"
    best_score = _mode_score(metrics_by_mode.get(best_pit_mode) or {})
    goals_score = _mode_score(metrics_by_mode.get("goals_only_pit") or {})
    legacy_score = _mode_score(metrics_by_mode.get("legacy_non_pit_reference") or {})
    return {
        "best_pit_mode": best_pit_mode,
        "beats_goals_only_baseline": bool(best_score is not None and goals_score is not None and best_score < goals_score),
        "beats_non_pit_reference": bool(best_score is not None and legacy_score is not None and best_score < legacy_score),
        "production_candidate": False,
        "reason": "NO_FORWARD_SAMPLE_AND_NO_CALIBRATION",
    }


def _under25_implied(match_id: int, db) -> float | None:
    from backend.services.odds_service import get_odds_summary

    odds = get_odds_summary(match_id, db) or {}
    for row in odds.get("totals_lines") or []:
        if row.get("line") == 2.5 and row.get("implied_under") is not None:
            return row.get("implied_under")
    totals = odds.get("totals") or {}
    return totals.get("implied_under")


def _under25_prob(lam_h: float | None, lam_a: float | None) -> float | None:
    if lam_h is None or lam_a is None:
        return None
    total = float(lam_h) + float(lam_a)
    return math.exp(-total) * (1 + total + (total ** 2) / 2)


def _case_study(db, match_id: int) -> dict:
    from backend.models.database import Match

    match = db.query(Match).filter(Match.id == int(match_id)).first()
    if match is None:
        return {"match_id": int(match_id), "available": False, "reason": "MATCH_NOT_FOUND"}
    kickoff = _aware(match.match_date)
    if kickoff is None:
        return {"match_id": int(match_id), "available": False, "reason": "CUTOFF_AT_MISSING"}

    from backend.core.prediction.edge_calculation import calculate_market_edge

    implied = _under25_implied(int(match_id), db)
    legacy = _legacy_non_pit_lambda(db, match)
    pit = _production_pit_lambda(db, int(match_id), kickoff, use_pit_synthetic_xg=True, match=match)
    legacy_prob = _under25_prob(legacy.get("lambda_home"), legacy.get("lambda_away"))
    pit_prob = _under25_prob(pit.get("lambda_home"), pit.get("lambda_away"))
    # Canonical edge (shared helper) — single formula across all tools.
    legacy_e = calculate_market_edge(legacy_prob, implied)
    pit_e = calculate_market_edge(pit_prob, implied)
    legacy_edge = legacy_e["edge"]
    pit_edge = pit_e["edge"]
    decision_flip = (
        legacy_edge is not None and pit_edge is not None
        and (legacy_edge > 0) != (pit_edge > 0)
    )
    diagnosis = (
        "NON_PIT_EDGE_REMOVED_BY_PIT_LAMBDA"
        if legacy_edge is not None and pit_edge is not None and legacy_edge > 0 and pit_edge <= 0
        else "NO_DECISION_FLIP"
    )
    return {
        "match_id": int(match_id),
        "fixture": f"{match.home_team} vs {match.away_team}",
        "legacy_non_pit_edge": legacy_edge,
        "pit_edge": pit_edge,
        "canonical_pit_edge": pit_edge,  # replay PIT now == canonical adapter (Phase 21)
        "decision_flip": bool(decision_flip),
        "diagnosis": diagnosis,
        "implied_under_2_5": implied,
        "legacy_under_2_5_prob": round(legacy_prob, 4) if legacy_prob is not None else None,
        "pit_under_2_5_prob": round(pit_prob, 4) if pit_prob is not None else None,
        "legacy_total_lambda": (round(legacy.get("lambda_home") + legacy.get("lambda_away"), 4)
                                if legacy.get("lambda_home") is not None else None),
        "pit_total_lambda": pit.get("total_lambda"),
        "lambda_source": pit.get("lambda_source"),
        "dc_applied": pit.get("dc_applied"),
        "opponent_adjustment_applied": pit.get("opponent_adjustment_applied"),
        "fallback_used": pit.get("fallback_used"),
    }


def _ended_matches(db, competition_scope: str, scan_limit: int | None = None) -> list:
    from backend.models.database import Match
    from backend.core.config import _NT_COMPETITIONS

    q = db.query(Match).filter(
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
        Match.match_date.isnot(None),
    )
    if competition_scope == "national_team":
        q = q.filter(Match.league.in_(list(_NT_COMPETITIONS)))
    else:
        raise ValueError(f"unsupported competition_scope={competition_scope!r}")
    q = q.order_by(Match.match_date.desc(), Match.id.desc())
    if scan_limit is not None:
        q = q.limit(scan_limit)
    return q.all()


def run(
    competition_scope: str = "national_team",
    min_ended_matches: int = 100,
    prob_engine: str = "shadow_v2",
    selector: str = "shadow_v2",
    odds_bookmaker: str = BOOKMAKER,
    output_json: str | None = None,
    include_case_study: int | None = None,
    candidate_contract: str | None = None,
) -> dict:
    # If candidate_contract provided, load settings from frozen contract
    _contract_meta: dict | None = None
    if candidate_contract is not None:
        from backend.core.prediction.shadow_candidate_contract import (
            get_candidate_contract, validate_shadow_candidate_contract)
        _c = get_candidate_contract(candidate_contract)
        _v = validate_shadow_candidate_contract(_c)
        if not _v["valid"]:
            raise ValueError(f"Invalid candidate_contract {candidate_contract}: {_v['errors']}")
        # Override settings from contract
        competition_scope = _c.get("scope", competition_scope)
        odds_bookmaker = _c.get("bookmaker", odds_bookmaker)
        _contract_meta = {
            "candidate_id": _c["candidate_id"],
            "lambda_source": _c["lambda_source"],
            "probability_engine": _c["probability_engine"],
            "market_selector": _c["market_selector"],
            "uses_llm": _c["uses_llm"],
            "production_allowed": _c["production_allowed"],
        }

    if prob_engine != "shadow_v2":
        raise ValueError(f"replay requires prob_engine=shadow_v2, got {prob_engine!r}")
    if selector != "shadow_v2":
        raise ValueError(f"replay requires selector=shadow_v2, got {selector!r}")
    if odds_bookmaker != BOOKMAKER:
        raise ValueError("replay uses 1xBet only when odds are used")

    from backend.models.database import SessionLocal

    db = SessionLocal()
    try:
        scan_limit = max(min_ended_matches * 2, min_ended_matches + 25)
        matches = _ended_matches(db, competition_scope, scan_limit=scan_limit)
        rows = []
        sample_count = 0
        for match in matches:
            row = _replay_match(db, match)
            rows.append(row)
            if not row.get("skipped"):
                sample_count += 1
            if sample_count >= min_ended_matches:
                break
        case_study = _case_study(db, include_case_study) if include_case_study else None
    finally:
        db.close()

    valid = [r for r in rows if not r.get("skipped")]
    skipped = [r for r in rows if r.get("skipped")]
    skipped_reasons: dict[str, int] = {}
    for row in skipped:
        reason = row.get("skip_reason") or "UNKNOWN"
        skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1

    metrics_by_mode = {}
    for mode in LAMBDA_MODES:
        mode_rows = [(r.get("lambda_modes") or {}).get(mode) or {} for r in valid]
        metrics_by_mode[mode] = _aggregate_metrics(mode_rows)

    verdict = _verdict(metrics_by_mode)
    out = {
        "tool": "replay_pit_safe_model_core",
        "competition_scope": competition_scope,
        "bookmaker": odds_bookmaker,
        "prob_engine": prob_engine,
        "selector": selector,
        "used_for_final_prediction": False,
        "production_write": False,
        "summary": {
            "matches_scanned": len(rows),
            "sample_count": len(valid),
            "skipped_count": len(skipped),
            "skipped_reasons": skipped_reasons,
            "min_ended_matches": min_ended_matches,
            "sample_status": "ADEQUATE_SAMPLE" if len(valid) >= min_ended_matches else "INSUFFICIENT_SAMPLE_FOR_CONCLUSION",
        },
        "lambda_modes": list(LAMBDA_MODES),
        "mode_metadata": {
            **{m: {"pit_safe": True, "production_candidate_mode": True} for m in PIT_MODES},
            "legacy_non_pit_reference": {
                "pit_safe": False,
                "production_candidate_mode": False,
                "reason": "REFERENCE_ONLY_NON_PIT",
            },
        },
        "metrics_by_mode": metrics_by_mode,
        "model_core_verdict": verdict,
        "matches": rows,
        "case_study": case_study,
        "candidate_contract": _contract_meta,
        "notes": [
            "DIAGNOSTICS_ONLY",
            "HISTORICAL_REPLAY_NOT_PRODUCTION_PERMISSION",
            "NO_FORWARD_SAMPLE_AND_NO_CALIBRATION",
        ],
        # Phase 34 — model scope provenance (NT-only tool)
        "scope_provenance": {
            "model_scope":         "national_team",
            "model_family":        "national_team_v1",
            "scope_router_reason": "NT_COMPETITION_SCOPE_TOOL",
            "nt_guards_applicable":     True,
            "league_guards_applicable": False,
            "note": "replay_pit_safe_model_core is NT-only; domestic matches are routed to domestic_league_legacy",
        },
        # Phase 30/31 — source provenance summary
        "data_sources": {
            "team_stats_source":               "EXISTING_PIT_TEAM_STATS",
            "xg_source":                       "sofascore_match_level_xg_or_SAFE_UNAVAILABLE_GOALS_PROXY",
            "sofascore_season_aggregate_used": False,
            "sofascore_match_level_xg_used":   False,  # SAFE_UNAVAILABLE dominates for NT
            "whoscored_used":                  False,
            "existing_pit_fallback_used":      True,
            "source_policy":                   "phase_30_v1",
        },
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[pit-replay] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    s = out["summary"]
    v = out["model_core_verdict"]
    print(f"\n{'='*72}")
    print("PIT-Safe Model Core Historical Replay — Phase 20")
    print(f"{'='*72}")
    print(f"  scanned={s['matches_scanned']} sample={s['sample_count']} skipped={s['skipped_count']}")
    print(f"  best_pit_mode={v['best_pit_mode']} production_candidate={v['production_candidate']}")
    print(f"  skipped_reasons={s['skipped_reasons']}")
    print(f"{'='*72}\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Replay PIT-safe model core historically")
    ap.add_argument("--competition-scope", default="national_team")
    ap.add_argument("--min-ended-matches", type=int, default=100)
    ap.add_argument("--prob-engine", default="shadow_v2")
    ap.add_argument("--selector", default="shadow_v2")
    ap.add_argument("--odds-bookmaker", default=BOOKMAKER)
    ap.add_argument("--include-case-study", type=int, default=None)
    ap.add_argument("--candidate-contract", default=None,
                    help="Load settings from frozen candidate contract (e.g. shadow_v2_pit_candidate_v1)")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(
        competition_scope=args.competition_scope,
        min_ended_matches=args.min_ended_matches,
        prob_engine=args.prob_engine,
        selector=args.selector,
        odds_bookmaker=args.odds_bookmaker,
        output_json=args.output_json,
        include_case_study=args.include_case_study,
        candidate_contract=args.candidate_contract,
    )
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
