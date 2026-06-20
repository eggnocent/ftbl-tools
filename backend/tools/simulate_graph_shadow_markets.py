"""
Phase 4 — Shadow market simulation.

Compares legacy model probabilities vs graph shadow model probabilities,
both against 1xBet implied odds.

Usage:
    venv/bin/python -m backend.tools.simulate_graph_shadow_markets \\
        --match-ids 15796,15789,15786,15787 \\
        --snapshot-json /tmp/shadow_prediction_snapshots.json \\
        --output-json /tmp/graph_shadow_market_sim.json

All probabilities from simple_poisson_v1. NOT for market selection.
Bookmaker: 1xBet only. No sharp/consensus wording.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_ENGINE = "simple_poisson_v1"
_BOOKMAKER = "1xBet"


# Thin wrappers for testability (same pattern as evaluate_graph_shadow_lambda.py)
def get_odds_summary(match_id: int, db):
    from backend.services.odds_service import get_odds_summary as _gos
    return _gos(match_id, db)


def build_prediction_features(db, match_id: int, mode: str = "snapshot") -> dict:
    from backend.core.prediction.feature_builder import build_prediction_features as _bpf
    return _bpf(db, match_id, mode=mode)


def build_lambda_trace(**kwargs) -> dict:
    from backend.core.prediction.lambda_trace import build_lambda_trace as _blt
    return _blt(**kwargs)


def _implied_1x2(odds_summary: dict | None) -> dict:
    """Extract 1xBet de-vig implied 1x2 probabilities from odds summary."""
    if not odds_summary:
        return {}
    h2h = odds_summary.get("h2h") or {}
    return {
        "home": h2h.get("implied_home"),
        "draw": h2h.get("implied_draw"),
        "away": h2h.get("implied_away"),
        "vig_pct": h2h.get("vig_pct"),
        "available": (h2h.get("implied_home") is not None),
    }


def _implied_ou(odds_summary: dict | None, line: float = 2.5) -> dict:
    """Extract implied over/under probability at given line from odds ladder."""
    if not odds_summary:
        return {"available": False}
    totals_lines = odds_summary.get("totals_lines") or []
    for row in totals_lines:
        if row.get("line") == line:
            return {
                "line": line,
                "implied_over": row.get("implied_over"),
                "implied_under": row.get("implied_under"),
                "available": (row.get("implied_over") is not None),
            }
    # Fallback main totals line
    totals = odds_summary.get("totals") or {}
    return {
        "line": line,
        "implied_over": totals.get("implied_over"),
        "implied_under": totals.get("implied_under"),
        "available": (totals.get("implied_over") is not None),
        "note": "main_totals_line_fallback",
    }


def _implied_btts(odds_summary: dict | None) -> dict:
    btts = (odds_summary or {}).get("btts") or {}
    return {
        "implied_yes": btts.get("implied_yes"),
        "implied_no": btts.get("implied_no"),
        "available": (btts.get("implied_yes") is not None),
    }


def _edge(model_prob: float | None, implied_prob: float | None) -> float | None:
    """Edge = model probability − implied probability."""
    if model_prob is None or implied_prob is None:
        return None
    return round(model_prob - implied_prob, 4)


def _decision_delta(legacy_mkts: dict, shadow_mkts: dict,
                    implied: dict) -> dict:
    """Check if shadow probabilities would change value flag vs 1xBet."""
    impl_home = implied.get("home")
    out = {
        "changed_best_side_1x2": False,
        "changed_value_flag": False,
        "reason": None,
    }
    if impl_home is None:
        return out

    def _winner(mkts):
        probs = mkts.get("1x2", {})
        return max(probs, key=lambda k: probs.get(k, 0), default=None)

    leg_winner = _winner(legacy_mkts)
    sha_winner = _winner(shadow_mkts)
    if leg_winner != sha_winner:
        out["changed_best_side_1x2"] = True
        out["reason"] = f"legacy={leg_winner} vs shadow={sha_winner}"

    # Value flag change: edge crosses 0 (positive vs negative)
    leg_prob = (legacy_mkts.get("1x2") or {}).get("home_win")
    sha_prob = (shadow_mkts.get("1x2") or {}).get("home_win")
    leg_edge = _edge(leg_prob, impl_home)
    sha_edge = _edge(sha_prob, impl_home)
    if (leg_edge is not None and sha_edge is not None
            and (leg_edge > 0) != (sha_edge > 0)):
        out["changed_value_flag"] = True
        if out["reason"] is None:
            out["reason"] = f"edge sign flip: legacy={leg_edge:+.3f} shadow={sha_edge:+.3f}"

    return out


def simulate_match(db, match_id: int, materialized: dict | None = None) -> dict:
    """Simulate shadow market comparison for one match."""
    from backend.models.database import Match

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {"match_id": match_id, "error": "match_not_found",
                "used_for_final_prediction": False, "not_used_for_market_selection": True}

    try:
        # Real legacy λ from materialized snapshot or placeholder
        lam_source = "placeholder_1_3"
        lam_h, lam_a = 1.3, 1.3
        lam_warnings: list[str] = []
        if materialized:
            ll = materialized.get("legacy_lambda", {})
            if ll.get("home") is not None and ll.get("away") is not None:
                lam_h = float(ll["home"])
                lam_a = float(ll["away"])
                lam_source = materialized.get("legacy_lambda_source", "materialized_snapshot")
                lam_warnings = materialized.get("lambda_warnings", [])
        if lam_source == "placeholder_1_3":
            lam_warnings.append("LAMBDA_PLACEHOLDER_1_3")

        # Graph features + shadow λ
        gf = build_prediction_features(db, match_id, mode="snapshot")
        trace = build_lambda_trace(
            match_id=match_id,
            legacy_lambda_home=lam_h,
            legacy_lambda_away=lam_a,
            graph_features=gf,
            mode="shadow",
            include_shadow_probabilities=False,
        )
        shadow_h = trace["graph_shadow"]["lambda_home"]
        shadow_a = trace["graph_shadow"]["lambda_away"]

        # Market probabilities (simple Poisson, not production ensemble)
        from backend.core.prediction.shadow_market_probs import (
            compute_full_shadow_markets, market_delta,
        )
        legacy_mkts = compute_full_shadow_markets(lam_h, lam_a)
        shadow_mkts = compute_full_shadow_markets(shadow_h, shadow_a)
        mkt_delta_out = market_delta(legacy_mkts, shadow_mkts)

        # Odds (read-only, 1xBet)
        odds = get_odds_summary(match_id, db)
        impl_1x2 = _implied_1x2(odds)
        impl_ou = _implied_ou(odds, line=2.5)
        impl_btts = _implied_btts(odds)

        # Edge computation
        leg_home_prob = legacy_mkts["1x2"]["home_win"]
        sha_home_prob = shadow_mkts["1x2"]["home_win"]
        leg_ou_prob   = legacy_mkts["totals"]["over_2_5"]
        sha_ou_prob   = shadow_mkts["totals"]["over_2_5"]
        leg_btts_prob = legacy_mkts["btts"]["yes"]
        sha_btts_prob = shadow_mkts["btts"]["yes"]

        impl_home = impl_1x2.get("home")
        impl_over = impl_ou.get("implied_over")
        impl_btts_yes = impl_btts.get("implied_yes")

        markets = {
            "1x2_home": {
                "legacy":  {"prob": leg_home_prob, "implied": impl_home,
                            "edge": _edge(leg_home_prob, impl_home)},
                "shadow":  {"prob": sha_home_prob, "implied": impl_home,
                            "edge": _edge(sha_home_prob, impl_home)},
                "prob_delta": mkt_delta_out.get("1x2.home_win"),
            },
            "1x2_draw": {
                "legacy":  {"prob": legacy_mkts["1x2"]["draw"],
                            "implied": impl_1x2.get("draw"),
                            "edge": _edge(legacy_mkts["1x2"]["draw"], impl_1x2.get("draw"))},
                "shadow":  {"prob": shadow_mkts["1x2"]["draw"],
                            "implied": impl_1x2.get("draw"),
                            "edge": _edge(shadow_mkts["1x2"]["draw"], impl_1x2.get("draw"))},
                "prob_delta": mkt_delta_out.get("1x2.draw"),
            },
            "over_2_5": {
                "legacy":  {"prob": leg_ou_prob, "implied": impl_over,
                            "edge": _edge(leg_ou_prob, impl_over)},
                "shadow":  {"prob": sha_ou_prob, "implied": impl_over,
                            "edge": _edge(sha_ou_prob, impl_over)},
                "prob_delta": mkt_delta_out.get("totals.over_2_5"),
            },
            "btts_yes": {
                "legacy":  {"prob": leg_btts_prob, "implied": impl_btts_yes,
                            "edge": _edge(leg_btts_prob, impl_btts_yes)},
                "shadow":  {"prob": sha_btts_prob, "implied": impl_btts_yes,
                            "edge": _edge(sha_btts_prob, impl_btts_yes)},
                "prob_delta": mkt_delta_out.get("btts.yes"),
            },
        }

        # Decision delta: does shadow change value flag or best side?
        decision = _decision_delta(legacy_mkts, shadow_mkts, impl_1x2)

        # Top contributor
        comps = trace.get("components", [])
        enabled_comps = [c for c in comps if c.get("enabled") and not c.get("ablation_skipped")]
        top_comp = (max(enabled_comps, key=lambda c: abs(c.get("home_adjustment_pct", 0.0)),
                       default=None) if enabled_comps else None)

        return {
            "match_id": match_id,
            "fixture": f"{match.home_team} vs {match.away_team}",
            "league": match.league,
            "bookmaker": _BOOKMAKER,
            "odds_available": bool(odds),
            "engine": _ENGINE,
            "used_for_final_prediction": False,
            "not_used_for_market_selection": True,
            "lambda_source": lam_source,
            "lambda_warnings": lam_warnings,
            "legacy": {
                "lambda": {"home": lam_h, "away": lam_a},
            },
            "graph_shadow": {
                "lambda": {"home": shadow_h, "away": shadow_a},
            },
            "lambda_delta_pct": {
                "home": round(trace["delta"]["home_pct"] * 100, 3),
                "away": round(trace["delta"]["away_pct"] * 100, 3),
            },
            "top_contributor": top_comp["name"] if top_comp else None,
            "markets": markets,
            "decision_delta": decision,
            "implied_odds_summary": {
                "1x2": impl_1x2,
                "over_2_5": impl_ou,
                "btts": impl_btts,
                "bookmaker": _BOOKMAKER,
                "fetched_at": (odds or {}).get("fetched_at"),
            },
        }

    except Exception as e:
        logger.error(f"✗ match {match_id} failed: {e}", exc_info=True)
        return {
            "match_id": match_id,
            "error": str(e),
            "used_for_final_prediction": False,
            "not_used_for_market_selection": True,
        }


def _resolve_ready_match_ids(db) -> list[int]:
    """Return match IDs that are scheduled + have 1xBet odds available."""
    from backend.models.database import Match, MatchOdds
    from sqlalchemy import exists

    rows = (db.query(Match.id)
              .filter(Match.status == "scheduled")
              .filter(exists().where(MatchOdds.match_id == Match.id))
              .order_by(Match.match_date)
              .all())
    return [r[0] for r in rows]


def run(match_ids: list[int], snapshot_json: str | None = None,
        output_json: str | None = None,
        require_real_lambda: bool = False) -> dict:
    from backend.models.database import SessionLocal

    # Load materialized snapshots if provided
    materialized_index: dict[int, dict] = {}
    if snapshot_json:
        with open(snapshot_json) as f:
            snap_data = json.load(f)
        for r in snap_data.get("results", []):
            mid = r.get("match_id")
            if mid is not None:
                materialized_index[int(mid)] = r

    db = SessionLocal()
    results = []
    errors = 0
    skip_no_real_lambda = 0
    try:
        for mid in match_ids:
            mat = materialized_index.get(int(mid))
            if require_real_lambda:
                ll = (mat or {}).get("legacy_lambda", {})
                if ll.get("home") is None or ll.get("away") is None:
                    logger.warning(f"  SKIP {mid}: real legacy λ not available (--require-real-legacy-lambda)")
                    skip_no_real_lambda += 1
                    results.append({"match_id": mid,
                                    "skipped": True,
                                    "reason": "real_lambda_not_available",
                                    "used_for_final_prediction": False,
                                    "not_used_for_market_selection": True})
                    continue
            r = simulate_match(db, mid, materialized=mat)
            results.append(r)
            if "error" in r:
                errors += 1
                logger.error(f"  ✗ {mid}: {r['error']}")
            else:
                lam_warn = "⚠" if r.get("lambda_warnings") else "✓"
                delta_h = r.get("lambda_delta_pct", {}).get("home", 0)
                logger.info(f"  {lam_warn} {r['fixture']}: λ_delta_home={delta_h:+.2f}%  "
                            f"odds={'✓' if r['odds_available'] else '✗'}")
    finally:
        db.close()

    # Summary stats across successful results
    good_results = [r for r in results if "error" not in r and not r.get("skipped")]
    with_real_lambda = sum(1 for r in good_results
                           if r.get("lambda_source") not in ("placeholder_1_3", None))
    with_odds = sum(1 for r in good_results if r.get("odds_available"))
    decision_delta_count = sum(
        1 for r in good_results
        if r.get("decision_delta", {}).get("changed_best_side_1x2") or
           r.get("decision_delta", {}).get("changed_value_flag")
    )
    value_flag_delta = sum(1 for r in good_results
                           if r.get("decision_delta", {}).get("changed_value_flag"))
    lambda_deltas_home = [abs(r.get("lambda_delta_pct", {}).get("home", 0))
                          for r in good_results]
    prob_deltas = [abs(r.get("markets", {}).get("1x2_home", {})
                       .get("prob_delta") or 0)
                   for r in good_results]

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "engine": _ENGINE,
        "bookmaker": _BOOKMAKER,
        "used_for_final_prediction": False,
        "not_used_for_market_selection": True,
        "match_count": len(match_ids),
        "error_count": errors,
        "skipped_count": skip_no_real_lambda,
        "results": results,
        "summary": {
            "match_count": len(match_ids),
            "with_real_legacy_lambda": with_real_lambda,
            "with_1xbet_odds": with_odds,
            "decision_delta_count": decision_delta_count,
            "value_flag_delta_count": value_flag_delta,
            "avg_abs_lambda_delta_pct": round(
                sum(lambda_deltas_home) / len(lambda_deltas_home), 3
            ) if lambda_deltas_home else 0.0,
            "avg_abs_home_win_prob_delta": round(
                sum(prob_deltas) / len(prob_deltas), 4
            ) if prob_deltas else 0.0,
        },
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[SimulateShadowMarkets] Report written to {output_json}")

    return report


def _print_report(report: dict) -> None:
    print(f"\n{'='*65}")
    print(f"Graph Shadow Market Simulation — {report['generated_at'][:10]}")
    print(f"Engine: {report['engine']} | Bookmaker: {report['bookmaker']}")
    print(f"used_for_final_prediction=False | not_used_for_market_selection=True")
    print(f"{'='*65}\n")

    for r in report["results"]:
        if "error" in r:
            print(f"Match {r['match_id']}: ERROR — {r['error']}")
            continue
        print(f"Match {r['match_id']}: {r['fixture']} ({r['league']})")
        ll = r["legacy"]["lambda"]
        sl = r["graph_shadow"]["lambda"]
        dp = r["lambda_delta_pct"]
        print(f"  λ legacy: home={ll['home']:.3f}  away={ll['away']:.3f}  source={r['lambda_source']}")
        print(f"  λ shadow: home={sl['home']:.3f}  away={sl['away']:.3f}  [NOT used for picks]")
        print(f"  Δ λ:      home={dp['home']:+.2f}%  away={dp['away']:+.2f}%")
        print(f"  Top contributor: {r.get('top_contributor')}")
        print(f"  Odds available: {r['odds_available']} (bookmaker: {r['bookmaker']})")

        mkts = r.get("markets", {})
        for mkt_name, mkt in mkts.items():
            leg = mkt.get("legacy", {})
            sha = mkt.get("shadow", {})
            print(f"  {mkt_name:<12}  legacy p={leg.get('prob', 0):.3f} "
                  f"impl={leg.get('implied') or '—'}  edge={leg.get('edge') or '—'}  "
                  f"| shadow p={sha.get('prob', 0):.3f} "
                  f"edge={sha.get('edge') or '—'}  Δp={mkt.get('prob_delta') or 0:+.4f}")

        dd = r.get("decision_delta", {})
        if dd.get("changed_best_side_1x2") or dd.get("changed_value_flag"):
            print(f"  ⚡ DECISION DELTA: {dd.get('reason')}")
        else:
            print(f"  ≡ No decision delta (shadow does not change pick or value flag)")
        print()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Graph shadow market simulation (Phase 4)")
    grp = ap.add_mutually_exclusive_group(required=True)
    grp.add_argument("--match-ids", help="Comma-separated match IDs")
    grp.add_argument("--scope", choices=["ready-matches"],
                     help="Scope: 'ready-matches' = scheduled + 1xBet odds available")
    ap.add_argument("--odds-bookmaker", default="1xBet",
                    help="Bookmaker filter label (informational, default 1xBet)")
    ap.add_argument("--snapshot-json", default=None,
                    help="Materialized shadow snapshots JSON (from materialize tool)")
    ap.add_argument("--require-real-legacy-lambda", action="store_true",
                    help="Skip matches without real legacy λ (no placeholder fallback)")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    if args.scope == "ready-matches":
        from backend.models.database import SessionLocal
        db = SessionLocal()
        try:
            ids = _resolve_ready_match_ids(db)
        finally:
            db.close()
        logger.info(f"[scope=ready-matches] Found {len(ids)} scheduled matches with 1xBet odds")
    else:
        ids = [int(x.strip()) for x in args.match_ids.split(",")]

    report = run(ids,
                 snapshot_json=args.snapshot_json,
                 output_json=args.output_json,
                 require_real_lambda=args.require_real_legacy_lambda)
    if not args.quiet:
        _print_report(report)
        _print_summary(report)
    if report["error_count"] > 0:
        sys.exit(1)


def _print_summary(report: dict) -> None:
    s = report.get("summary", {})
    print(f"\n{'='*65}")
    print("Summary:")
    print(f"  Matches: {s.get('match_count', 0)}  "
          f"Real λ: {s.get('with_real_legacy_lambda', 0)}  "
          f"With 1xBet odds: {s.get('with_1xbet_odds', 0)}")
    print(f"  Decision delta: {s.get('decision_delta_count', 0)}  "
          f"Value flag delta: {s.get('value_flag_delta_count', 0)}")
    print(f"  Avg |Δλ| home: {s.get('avg_abs_lambda_delta_pct', 0):.2f}%  "
          f"Avg |Δp| home_win: {s.get('avg_abs_home_win_prob_delta', 0):.4f}")
    print(f"  used_for_final_prediction=False | not_used_for_market_selection=True")
    print(f"{'='*65}\n")


if __name__ == "__main__":
    main()
