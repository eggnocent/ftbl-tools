"""
Phase 6 — Forward eval snapshot evaluator.

Joins graph_forward_eval_snapshots with graph_forward_eval_results
and computes Brier, LogLoss, ECE, ROI.

NEVER writes to production tables.
Closing odds for CLV only (not features).
1xBet only.

Usage:
    venv/bin/python -m backend.tools.evaluate_forward_eval_snapshots \\
      --snapshot-label T_24H \\
      --output-json /tmp/forward_eval_report_T24H.json

    # All labels:
    venv/bin/python -m backend.tools.evaluate_forward_eval_snapshots \\
      --output-json /tmp/forward_eval_report_all.json
"""
from __future__ import annotations

import argparse
import json
import logging
import math
from collections import defaultdict
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_ENGINE    = "simple_poisson_v1"
_BOOKMAKER = "1xBet"


# ── Math helpers (same as evaluate_historical_shadow_backtest.py) ─────────────

def _brier_1x2(probs: dict, result_key: str) -> float | None:
    p_h = probs.get("home_win")
    p_d = probs.get("draw")
    p_a = probs.get("away_win")
    if any(v is None for v in [p_h, p_d, p_a]):
        return None
    actuals = {"home_win": 0.0, "draw": 0.0, "away_win": 0.0}
    actuals[result_key] = 1.0
    model = {"home_win": p_h, "draw": p_d, "away_win": p_a}
    return sum((model[k] - actuals[k]) ** 2 for k in actuals) / 3


def _logloss_1x2(probs: dict, result_key: str) -> float | None:
    p = probs.get(result_key)
    if p is None:
        return None
    return -math.log(max(1e-7, min(1 - 1e-7, float(p))))


def _safe_avg(vals: list) -> float | None:
    valid = [v for v in vals if v is not None]
    return round(sum(valid) / len(valid), 6) if valid else None


def _ece(pred_probs: list[float], actuals: list[float], n_bins: int = 10) -> float:
    bins: dict = defaultdict(lambda: {"sum_pred": 0.0, "sum_act": 0.0, "n": 0})
    for p, a in zip(pred_probs, actuals):
        b = min(int(p * n_bins), n_bins - 1)
        bins[b]["sum_pred"] += p
        bins[b]["sum_act"]  += a
        bins[b]["n"]        += 1
    n_total = len(pred_probs)
    if n_total == 0:
        return 0.0
    return round(sum(
        (info["n"] / n_total) * abs(info["sum_act"] / info["n"] -
                                      info["sum_pred"] / info["n"])
        for info in bins.values() if info["n"] > 0
    ), 5)


def _reliability_diagram(pred_probs: list[float], actuals: list[float],
                           n_bins: int = 10) -> list[dict]:
    bins: dict = defaultdict(lambda: {"sum_pred": 0.0, "sum_act": 0.0, "n": 0})
    for p, a in zip(pred_probs, actuals):
        b = min(int(p * n_bins), n_bins - 1)
        bins[b]["sum_pred"] += p
        bins[b]["sum_act"]  += a
        bins[b]["n"]        += 1
    result = []
    for i in range(n_bins):
        lo, hi = i / n_bins, (i + 1) / n_bins
        info = bins.get(i, {"sum_pred": 0, "sum_act": 0, "n": 0})
        if info["n"] > 0:
            result.append({
                "bin": f"{lo:.1f}-{hi:.1f}",
                "n": info["n"],
                "avg_pred": round(info["sum_pred"] / info["n"], 4),
                "actual_rate": round(info["sum_act"] / info["n"], 4),
            })
    return result


def _roi_simulation(records: list[dict], model_key: str = "shadow") -> dict:
    """Flat-stake ROI for positive-edge picks only."""
    bets = []
    for rec in records:
        probs  = rec.get(f"{model_key}_probs") or {}
        h2h    = rec.get("odds_snapshot") or {}
        implied = {
            "home_win": h2h.get("implied_home"),
            "draw":     h2h.get("implied_draw"),
            "away_win": h2h.get("implied_away"),
        }
        if not all(implied.values()):
            continue
        best_side = max(probs, key=lambda k: probs.get(k, 0), default=None)
        if best_side is None:
            continue
        edge = (probs.get(best_side) or 0) - (implied.get(best_side) or 0)
        if edge <= 0:
            continue
        odd_map = {"home_win": h2h.get("home"), "draw": h2h.get("draw"),
                   "away_win": h2h.get("away")}
        odds = odd_map.get(best_side)
        if not odds or odds <= 1.0:
            continue
        result_key = rec.get("result_1x2")
        won = (result_key == best_side)
        pnl = (odds - 1) if won else -1.0
        bets.append({"side": best_side, "edge": edge, "odds": odds, "won": won, "pnl": pnl})

    n_bets = len(bets)
    total_pnl = sum(b["pnl"] for b in bets)
    return {
        "bet_count":  n_bets,
        "hit_count":  sum(1 for b in bets if b["won"]),
        "hit_rate":   round(sum(1 for b in bets if b["won"]) / max(n_bets, 1), 4),
        "total_pnl":  round(total_pnl, 4),
        "roi":        round(total_pnl / max(n_bets, 1), 4),
        "avg_edge":   round(sum(b["edge"] for b in bets) / max(n_bets, 1), 4),
        "note": (f"{model_key}_positive_edge_only | not_used_for_market_selection"
                 " | WARN: small sample if n<50"),
    }


def _clv_pp(open_implied: float | None, close_implied: float | None) -> float | None:
    if open_implied is None or close_implied is None:
        return None
    return round((open_implied - close_implied) * 100, 3)


# ── DB-level join ──────────────────────────────────────────────────────────────

def _load_pairs(db, snapshot_label: str | None = None) -> list[dict]:
    """Join snapshots + results into flat evaluation records."""
    from backend.models.database import (GraphForwardEvalSnapshot,
                                          GraphForwardEvalResult)
    q = db.query(GraphForwardEvalSnapshot, GraphForwardEvalResult).outerjoin(
        GraphForwardEvalResult,
        GraphForwardEvalSnapshot.match_id == GraphForwardEvalResult.match_id,
    )
    if snapshot_label:
        q = q.filter(GraphForwardEvalSnapshot.snapshot_label == snapshot_label)
    q = q.filter(GraphForwardEvalSnapshot.is_pre_kickoff.is_(True))

    rows = []
    for snap, result in q.all():
        legacy_probs = json.loads(snap.legacy_probs_json or "{}") or {}
        shadow_probs = json.loads(snap.shadow_probs_json or "{}") or {}
        odds_snap    = json.loads(snap.odds_snapshot_json or "{}") or {}
        reliability  = json.loads(snap.dataset_reliability_json or "{}") or {}

        rows.append({
            "match_id":        snap.match_id,
            "fixture":         snap.fixture,
            "league":          snap.odds_bookmaker,
            "snapshot_label":  snap.snapshot_label,
            "minutes_before_kickoff": snap.minutes_before_kickoff,
            "legacy_probs":    legacy_probs,
            "shadow_probs":    shadow_probs,
            "odds_snapshot":   odds_snap,
            "odds_bookmaker":  snap.odds_bookmaker,
            "reliability":     reliability,
            # Result (None if not yet ingested)
            "result_1x2":      result.result_1x2 if result else None,
            "home_score":      result.home_score  if result else None,
            "away_score":      result.away_score  if result else None,
            "total_goals":     result.total_goals if result else None,
            "btts_result":     result.btts_result if result else None,
            "result_available": result is not None,
        })
    return rows


# ── Core evaluation ────────────────────────────────────────────────────────────

def evaluate(records: list[dict]) -> dict:
    """Compute all metrics over evaluated (result_available) records."""
    evaluated = [r for r in records if r.get("result_available") and r.get("result_1x2")]
    pending   = [r for r in records if not r.get("result_available")]
    n_eval = len(evaluated)

    if n_eval == 0:
        return {
            "status": "PENDING_RESULTS",
            "frozen_snapshots": len(records),
            "evaluated": 0,
            "pending": len(pending),
        }

    # Per-record metrics
    brier_leg, brier_sha, brier_imp = [], [], []
    ll_leg, ll_sha                  = [], []
    ece_pairs_leg: list[tuple] = []
    ece_pairs_sha: list[tuple] = []
    ece_pairs_imp: list[tuple] = []
    hit_leg = hit_sha = 0

    for rec in evaluated:
        rk      = rec["result_1x2"]
        leg_p   = rec.get("legacy_probs") or {}
        sha_p   = rec.get("shadow_probs") or {}
        odds_s  = rec.get("odds_snapshot") or {}
        imp_home = odds_s.get("implied_home")
        imp_draw = odds_s.get("implied_draw")
        imp_away = odds_s.get("implied_away")
        imp_p = ({"home_win": imp_home, "draw": imp_draw, "away_win": imp_away}
                 if all(v is not None for v in [imp_home, imp_draw, imp_away]) else None)

        b_leg = _brier_1x2(leg_p, rk)
        b_sha = _brier_1x2(sha_p, rk)
        b_imp = _brier_1x2(imp_p, rk) if imp_p else None
        l_leg = _logloss_1x2(leg_p, rk)
        l_sha = _logloss_1x2(sha_p, rk)

        if b_leg is not None: brier_leg.append(b_leg)
        if b_sha is not None: brier_sha.append(b_sha)
        if b_imp is not None: brier_imp.append(b_imp)
        if l_leg is not None: ll_leg.append(l_leg)
        if l_sha is not None: ll_sha.append(l_sha)

        act_home = 1.0 if rk == "home_win" else 0.0
        if leg_p.get("home_win") is not None:
            ece_pairs_leg.append((float(leg_p["home_win"]), act_home))
        if sha_p.get("home_win") is not None:
            ece_pairs_sha.append((float(sha_p["home_win"]), act_home))
        if imp_p and imp_p.get("home_win") is not None:
            ece_pairs_imp.append((float(imp_p["home_win"]), act_home))

        if leg_p:
            best_leg = max(leg_p, key=lambda k: leg_p.get(k, 0))
            if best_leg == rk:
                hit_leg += 1
        if sha_p:
            best_sha = max(sha_p, key=lambda k: sha_p.get(k, 0))
            if best_sha == rk:
                hit_sha += 1

    roi_legacy = _roi_simulation(evaluated, model_key="legacy")
    roi_shadow = _roi_simulation(evaluated, model_key="shadow")

    ece_leg = _ece([p for p, _ in ece_pairs_leg], [a for _, a in ece_pairs_leg])
    ece_sha = _ece([p for p, _ in ece_pairs_sha], [a for _, a in ece_pairs_sha])
    ece_imp = _ece([p for p, _ in ece_pairs_imp], [a for _, a in ece_pairs_imp])

    rel_diag_leg = _reliability_diagram([p for p, _ in ece_pairs_leg],
                                         [a for _, a in ece_pairs_leg])
    rel_diag_sha = _reliability_diagram([p for p, _ in ece_pairs_sha],
                                         [a for _, a in ece_pairs_sha])

    # Breakdowns
    def _by_bucket(key: str, all_recs: list[dict]) -> dict:
        groups: dict[str, list] = defaultdict(list)
        for rec in all_recs:
            groups[str(rec.get(key, "unknown"))].append(rec)
        return {k: {"n": len(v), "evaluated": sum(1 for r in v if r.get("result_available"))}
                for k, v in groups.items()}

    breakdown = {
        "by_snapshot_label": _by_bucket("snapshot_label", records),
        "by_odds_availability": {
            "has_odds": sum(1 for r in evaluated if r.get("odds_snapshot")),
            "no_odds": sum(1 for r in evaluated if not r.get("odds_snapshot")),
        },
    }

    # CLV (only if closing odds available — from Prediction.odds_at_close via match_id)
    clv_values: list[float] = []
    for rec in evaluated:
        odds_s = rec.get("odds_snapshot") or {}
        # CLV: open implied vs close implied for shadow best pick
        sha_p = rec.get("shadow_probs") or {}
        if not sha_p:
            continue
        best = max(sha_p, key=lambda k: sha_p.get(k, 0), default=None)
        if best is None:
            continue
        open_map = {"home_win": odds_s.get("implied_home"),
                    "draw": odds_s.get("implied_draw"),
                    "away_win": odds_s.get("implied_away")}
        # close_odds — from odds_at_close field on Prediction if available
        clv = _clv_pp(open_map.get(best), None)  # close impl not yet in snap
        if clv is not None:
            clv_values.append(clv)

    clv_summary = {
        "available": len(clv_values) > 0,
        "n": len(clv_values),
        "avg_clv_pp": round(sum(clv_values) / len(clv_values), 3) if clv_values else None,
        "positive_clv_rate": round(sum(1 for v in clv_values if v > 0) / max(len(clv_values), 1), 3),
        "note": ("CLV requires closing odds (odds_at_close). "
                 "Use POST /api/odds/close-batch to capture closing odds."),
    }

    return {
        "n_evaluated": n_eval,
        "n_pending":   len(pending),
        "n_total":     len(records),
        "baselines": {
            "A_legacy_model": {
                "avg_brier_1x2":   _safe_avg(brier_leg),
                "avg_logloss_1x2": _safe_avg(ll_leg),
                "ece":             ece_leg,
                "hit_rate":        round(hit_leg / max(n_eval, 1), 4),
                "hit_count":       hit_leg,
                "roi_flat_stake":  roi_legacy,
                "reliability_diagram": rel_diag_leg,
            },
            "B_graph_shadow": {
                "avg_brier_1x2":   _safe_avg(brier_sha),
                "avg_logloss_1x2": _safe_avg(ll_sha),
                "ece":             ece_sha,
                "hit_rate":        round(hit_sha / max(n_eval, 1), 4),
                "hit_count":       hit_sha,
                "roi_flat_stake":  roi_shadow,
                "reliability_diagram": rel_diag_sha,
            },
            "C_market_implied_1xbet": {
                "avg_brier_1x2": _safe_avg(brier_imp),
                "ece":           ece_imp,
                "note": "logloss/ROI: vig means sum > 1 — not directly comparable",
            },
            "D_naive_fifa_prior_nt_only": {
                "note": "NOT_IMPLEMENTED: requires FIFA ranking snapshot at match date",
                "avg_brier_1x2": None,
            },
        },
        "clv_summary": clv_summary,
        "breakdown":   breakdown,
    }


def run(snapshot_label: str | None = None,
        output_json: str | None = None) -> dict:
    from backend.models.database import SessionLocal

    db = SessionLocal()
    try:
        records = _load_pairs(db, snapshot_label=snapshot_label)
    finally:
        db.close()

    metrics = evaluate(records)

    report = {
        "generated_at":              datetime.now(timezone.utc).isoformat(),
        "snapshot_label_filter":     snapshot_label or "all",
        "engine":                    _ENGINE,
        "bookmaker_reference":       _BOOKMAKER,
        "production_write":          False,
        "used_for_final_prediction": False,
        "not_used_for_market_selection": True,
        "metrics": metrics,
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[EvalForwardEval] Report written to {output_json}")

    return report


def _print_report(report: dict) -> None:
    m = report["metrics"]
    if m.get("status") == "PENDING_RESULTS":
        print(f"\nForward Eval — PENDING_RESULTS")
        print(f"  Frozen snapshots: {m.get('frozen_snapshots', '?')}  "
              f"Pending: {m.get('pending', '?')}")
        return

    print(f"\n{'='*65}")
    print(f"Forward Eval Snapshots — {report['generated_at'][:10]}")
    print(f"Label: {report['snapshot_label_filter']}  Engine: {report['engine']}")
    print(f"production_write=False | used_for_final_prediction=False")
    print(f"{'='*65}")
    print(f"  N evaluated: {m['n_evaluated']}  N pending: {m['n_pending']}")
    print()
    print(f"  {'Model':<30} {'Brier↓':>8} {'LogLoss↓':>10} {'ECE↓':>8} {'HitRate':>8}")
    print(f"  {'-'*66}")
    bl = m["baselines"]
    for label, d in [("A legacy_model", bl["A_legacy_model"]),
                     ("B graph_shadow",  bl["B_graph_shadow"]),
                     ("C market_1xbet",  bl["C_market_implied_1xbet"])]:
        b = d.get("avg_brier_1x2")
        l = d.get("avg_logloss_1x2")
        e = d.get("ece")
        h = d.get("hit_rate")
        print(f"  {label:<30} "
              f"{str(round(b,5) if b else '—'):>8} "
              f"{str(round(l,5) if l else '—'):>10} "
              f"{str(round(e,5) if e else '—'):>8} "
              f"{str(round(h,4) if h else '—'):>8}")
    print()
    sha_roi = (bl["B_graph_shadow"].get("roi_flat_stake") or {})
    print(f"  Shadow ROI: bets={sha_roi.get('bet_count')} "
          f"hit_rate={sha_roi.get('hit_rate')} ROI={sha_roi.get('roi')}")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Evaluate forward eval snapshots (Phase 6)")
    ap.add_argument("--snapshot-label", default=None,
                    help="Filter by label (T_24H, T_6H, etc.); None = all")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    report = run(snapshot_label=args.snapshot_label, output_json=args.output_json)
    if not args.quiet:
        _print_report(report)


if __name__ == "__main__":
    main()
