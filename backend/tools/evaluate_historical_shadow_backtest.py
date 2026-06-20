"""
Phase 5 — Historical shadow backtest evaluator.

Reads output of build_historical_shadow_backtest_set.py and computes:
  - Brier score (legacy, shadow, market implied)
  - Log-loss (legacy, shadow)
  - ECE calibration per model
  - Flat-stake ROI simulation (shadow picks only)
  - CLV if closing odds available
  - Baseline comparisons: A=legacy, B=shadow, C=market implied, D=FIFA naive (NT only)

NOT for production. NOT for market selection.
production_write=False always.
Bookmaker reference: 1xBet only.

Usage:
    venv/bin/python -m backend.tools.evaluate_historical_shadow_backtest \\
        --input-json /tmp/historical_shadow_backtest_set.json \\
        --output-json /tmp/historical_shadow_backtest_report.json
"""
from __future__ import annotations

import argparse
import json
import logging
import math
from collections import defaultdict
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_ENGINE = "simple_poisson_v1"
_BOOKMAKER = "1xBet"

# Calibration bins
_BINS = [(i / 10, (i + 1) / 10) for i in range(10)]


# ── Math helpers ──────────────────────────────────────────────────────────────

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


def _ece(pred_probs: list[float], actuals: list[float],
         n_bins: int = 10) -> float:
    """Expected Calibration Error (equal-width bins)."""
    bins = defaultdict(lambda: {"sum_pred": 0.0, "sum_act": 0.0, "n": 0})
    for p, a in zip(pred_probs, actuals):
        b = min(int(p * n_bins), n_bins - 1)
        bins[b]["sum_pred"] += p
        bins[b]["sum_act"] += a
        bins[b]["n"] += 1
    n_total = len(pred_probs)
    if n_total == 0:
        return 0.0
    ece = sum(
        (info["n"] / n_total) * abs(info["sum_act"] / info["n"] -
                                     info["sum_pred"] / info["n"])
        for info in bins.values() if info["n"] > 0
    )
    return round(ece, 5)


def _reliability_diagram(pred_probs: list[float], actuals: list[float],
                          n_bins: int = 10) -> list[dict]:
    """Reliability diagram bins."""
    bins = defaultdict(lambda: {"sum_pred": 0.0, "sum_act": 0.0, "n": 0})
    for p, a in zip(pred_probs, actuals):
        b = min(int(p * n_bins), n_bins - 1)
        bins[b]["sum_pred"] += p
        bins[b]["sum_act"] += a
        bins[b]["n"] += 1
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


def _roi_simulation(records: list[dict]) -> dict:
    """Flat-stake ROI: bet on shadow best-side if edge > 0 vs 1xBet implied."""
    bets = []
    for rec in records:
        shadow = rec.get("shadow_probs") or {}
        implied = {}
        h2h = (rec.get("odds_1xbet") or {})
        implied["home_win"] = h2h.get("implied_home")
        implied["draw"]     = h2h.get("implied_draw")
        implied["away_win"] = h2h.get("implied_away")
        if not all(implied.values()):
            continue
        # Best side by shadow prob
        best_side = max(shadow, key=lambda k: shadow.get(k, 0), default=None)
        if best_side is None:
            continue
        edge = (shadow.get(best_side) or 0) - (implied.get(best_side) or 0)
        if edge <= 0:
            continue  # No positive edge — skip
        # Bet: odds for best_side
        odd_map = {"home_win": h2h.get("home"), "draw": h2h.get("draw"),
                   "away_win": h2h.get("away")}
        odds = odd_map.get(best_side)
        if not odds or odds <= 1.0:
            continue
        result_key = (rec.get("result") or {}).get("result_key")
        won = (result_key == best_side)
        pnl = (odds - 1) if won else -1.0
        bets.append({
            "match_id": rec.get("match_id"),
            "side": best_side,
            "edge": round(edge, 4),
            "odds": odds,
            "won": won,
            "pnl": pnl,
        })
    n_bets = len(bets)
    total_pnl = sum(b["pnl"] for b in bets)
    return {
        "bet_count": n_bets,
        "hit_count": sum(1 for b in bets if b["won"]),
        "hit_rate": round(sum(1 for b in bets if b["won"]) / max(n_bets, 1), 4),
        "total_pnl": round(total_pnl, 4),
        "roi": round(total_pnl / max(n_bets, 1), 4),
        "avg_edge": round(sum(b["edge"] for b in bets) / max(n_bets, 1), 4),
        "note": ("shadow_positive_edge_only | not_used_for_market_selection | "
                 "WARN: small sample if n<50"),
    }


def _market_implied_probs(rec: dict) -> dict | None:
    """Extract 1xBet implied 1x2 probs as a model baseline."""
    h2h = (rec.get("odds_1xbet") or {})
    home = h2h.get("implied_home")
    draw = h2h.get("implied_draw")
    away = h2h.get("implied_away")
    if home is None or draw is None or away is None:
        return None
    return {"home_win": home, "draw": draw, "away_win": away}


# ── Core evaluation ───────────────────────────────────────────────────────────

def evaluate(records: list[dict]) -> dict:
    """Compute all backtest metrics from eligible records."""
    eligible = [r for r in records if r.get("eligible") is True]
    n = len(eligible)
    logger.info(f"Evaluating {n} eligible records (of {len(records)} total)")

    # Collect per-record values
    brier_leg, brier_sha, brier_imp = [], [], []
    ll_leg, ll_sha = [], []
    # For ECE: collect (prob, actual) pairs for home_win outcome
    ece_pairs_leg: list[tuple[float, float]] = []
    ece_pairs_sha: list[tuple[float, float]] = []
    ece_pairs_imp: list[tuple[float, float]] = []
    hit_leg, hit_sha = 0, 0

    for rec in eligible:
        leg_p  = rec.get("legacy_probs") or {}
        sha_p  = rec.get("shadow_probs") or {}
        imp_p  = _market_implied_probs(rec)
        result = rec.get("result") or {}
        rk     = result.get("result_key")
        if not rk:
            continue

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

        # ECE: use home_win prob vs indicator
        act_home = 1.0 if rk == "home_win" else 0.0
        if leg_p.get("home_win") is not None:
            ece_pairs_leg.append((float(leg_p["home_win"]), act_home))
        if sha_p.get("home_win") is not None:
            ece_pairs_sha.append((float(sha_p["home_win"]), act_home))
        if imp_p and imp_p.get("home_win") is not None:
            ece_pairs_imp.append((float(imp_p["home_win"]), act_home))

        # Hit: best-prob side correct
        if leg_p:
            best_leg = max(leg_p, key=lambda k: leg_p.get(k, 0))
            if best_leg == rk:
                hit_leg += 1
        if sha_p:
            best_sha = max(sha_p, key=lambda k: sha_p.get(k, 0))
            if best_sha == rk:
                hit_sha += 1

    roi = _roi_simulation(eligible)

    # ECE
    ece_leg = _ece([p for p, _ in ece_pairs_leg], [a for _, a in ece_pairs_leg])
    ece_sha = _ece([p for p, _ in ece_pairs_sha], [a for _, a in ece_pairs_sha])
    ece_imp = _ece([p for p, _ in ece_pairs_imp], [a for _, a in ece_pairs_imp])

    # Reliability diagram
    rel_diag_leg = _reliability_diagram([p for p, _ in ece_pairs_leg],
                                         [a for _, a in ece_pairs_leg])
    rel_diag_sha = _reliability_diagram([p for p, _ in ece_pairs_sha],
                                         [a for _, a in ece_pairs_sha])

    return {
        "n_eligible": n,
        "n_evaluated": len(brier_leg),
        "baselines": {
            "A_legacy_model": {
                "avg_brier_1x2": _safe_avg(brier_leg),
                "avg_logloss_1x2": _safe_avg(ll_leg),
                "ece": ece_leg,
                "hit_rate": round(hit_leg / max(n, 1), 4),
                "hit_count": hit_leg,
                "reliability_diagram": rel_diag_leg,
            },
            "B_graph_shadow": {
                "avg_brier_1x2": _safe_avg(brier_sha),
                "avg_logloss_1x2": _safe_avg(ll_sha),
                "ece": ece_sha,
                "hit_rate": round(hit_sha / max(n, 1), 4),
                "hit_count": hit_sha,
                "reliability_diagram": rel_diag_sha,
            },
            "C_market_implied_1xbet": {
                "avg_brier_1x2": _safe_avg(brier_imp),
                "avg_logloss_1x2": None,
                "ece": ece_imp,
                "note": "logloss: 1xBet vig means market sums > 1 — not directly comparable",
            },
            "D_naive_fifa_prior_nt_only": {
                "note": "NOT_IMPLEMENTED: FIFA rating prior requires ranking snapshot at match date",
                "avg_brier_1x2": None,
            },
        },
        "roi_simulation": roi,
        "clv_summary": {
            "note": "CLV requires odds_at_close; set via POST /api/odds/close-batch. Not yet available for historical matches.",
            "available": False,
        },
    }


def run(input_json: str, output_json: str | None = None) -> dict:
    with open(input_json) as f:
        data = json.load(f)

    records = data.get("results", [])
    metrics = evaluate(records)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "engine": _ENGINE,
        "bookmaker_reference": _BOOKMAKER,
        "production_write": False,
        "not_used_for_market_selection": True,
        "input_summary": data.get("summary", {}),
        "warn_non_pit": data.get("warn_non_pit", True),
        "pit_note": data.get("pit_note"),
        "metrics": metrics,
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[EvalHistoricalBacktest] Report written to {output_json}")

    return report


def _print_report(report: dict) -> None:
    m = report["metrics"]
    print(f"\n{'='*65}")
    print(f"Historical Graph Shadow Backtest — {report['generated_at'][:10]}")
    print(f"Engine: {report['engine']} | Ref bookmaker: {report['bookmaker_reference']}")
    print(f"warn_non_pit=True | production_write=False | not_used_for_market_selection=True")
    print(f"{'='*65}")
    print(f"  N eligible: {m['n_eligible']}  N evaluated: {m['n_evaluated']}")
    print()
    print(f"  {'Model':<30} {'Brier↓':>8} {'LogLoss↓':>10} {'ECE↓':>8} {'HitRate':>8}")
    print(f"  {'-'*66}")
    bl = m["baselines"]
    for label, d in [("A legacy_model", bl["A_legacy_model"]),
                     ("B graph_shadow", bl["B_graph_shadow"]),
                     ("C market_implied_1xbet", bl["C_market_implied_1xbet"])]:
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
    roi = m["roi_simulation"]
    print(f"  ROI simulation (shadow positive-edge bets):")
    print(f"    bets={roi['bet_count']}  hits={roi['hit_count']}  "
          f"hit_rate={roi['hit_rate']}  ROI={roi['roi']:+.4f}  avg_edge={roi['avg_edge']:+.4f}")
    print()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Evaluate historical shadow backtest (Phase 5)")
    ap.add_argument("--input-json", required=True)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    report = run(args.input_json, output_json=args.output_json)
    if not args.quiet:
        _print_report(report)


if __name__ == "__main__":
    main()
