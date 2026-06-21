"""
Non-PIT vs PIT Lambda Comparison — Phase 16.

Compares the legacy (non-PIT) production-compatible lambda against the PIT-safe
lambda for each match, and whether the target market's edge / decision survives
the switch to leak-free inputs. Audit-only — no DB writes, no LLM, no production
market selection. 1xBet only.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"


def _compare_one(db, match_id: int, target_market: str) -> dict:
    from backend.models.database import Match
    from backend.tools.materialize_shadow_prediction_snapshot import _enrich_stats_for_match
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    from backend.core.prediction.pit_lambda_adapter import compute_production_compatible_lambda_pit
    from backend.tools.audit_shadow_lambda_production_parity import _eval_mode
    from backend.services.odds_service import get_odds_summary

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {"match_id": match_id, "error": "MATCH_NOT_FOUND", "pit_status": "BLOCKED"}

    league = match.league
    cutoff = getattr(match, "match_date", None)
    enriched_h, enriched_a = _enrich_stats_for_match(db, match)
    odds = get_odds_summary(match_id, db)

    # Legacy (non-PIT) production-compatible lambda
    leg_h, leg_a, _ = compute_legacy_lambda(enriched_h, enriched_a, league,
                                            market_odds=odds, include_trace=False)

    # PIT-safe lambda
    pit = compute_production_compatible_lambda_pit(db, match_id, cutoff_at=cutoff,
                                                   include_trace=False)
    pit_blocked = pit.get("blocked", True)

    delta = None
    edge_comparison = None
    if not pit_blocked:
        ph, pa = pit["lambda_home"], pit["lambda_away"]
        delta = {"home": round(ph - leg_h, 4), "away": round(pa - leg_a, 4),
                 "total": round((ph + pa) - (leg_h + leg_a), 4)}

        if odds:
            # Hold variance/reliability constant — isolate the lambda change.
            var_ctx = {"var_home": 0, "var_away": 0, "n_matches": 0}
            is_nt = any(t in league.lower() for t in
                        ("world cup", "nations", "qualif", "friendl", "copa", "euro", "asian cup"))
            mctx = {"is_nt": is_nt, "is_cup": False, "league": league}
            rctx = {"team_stats_tier": "MEDIUM", "player_coverage": 0.0, "variance_warnings": []}

            non_pit_row = _eval_mode(leg_h, leg_a, var_ctx, mctx, rctx, odds, target_market)
            pit_row = _eval_mode(ph, pa, var_ctx, mctx, rctx, odds, target_market)
            edge_comparison = {
                "market": target_market,
                "edge_non_pit": non_pit_row.get("edge"),
                "edge_pit": pit_row.get("edge"),
                "passes_non_pit": non_pit_row.get("passes"),
                "passes_pit": pit_row.get("passes"),
                "decision_same": non_pit_row.get("passes") == pit_row.get("passes"),
            }

    # pit_status
    if pit_blocked:
        pit_status = "BLOCKED"
    elif ("SYNTHETIC_XG_CUTOFF_UNKNOWN" in pit.get("warnings", [])
          or "ASOF_GOALS_PARTIAL_USING_DC_RATINGS" in pit.get("warnings", [])):
        pit_status = "PARTIAL"
    else:
        pit_status = "SAFE"

    return {
        "match_id": match_id,
        "fixture": f"{match.home_team} vs {match.away_team}",
        "league": league,
        "cutoff_at": cutoff.isoformat() if cutoff else None,
        "legacy_non_pit_lambda": {"home": round(leg_h, 4), "away": round(leg_a, 4),
                                  "total": round(leg_h + leg_a, 4)},
        "pit_lambda": ({"home": pit["lambda_home"], "away": pit["lambda_away"],
                        "total": pit["total_lambda"]} if not pit_blocked
                       else {"blocked_reason": pit.get("reason")}),
        "delta": delta,
        "pit_status": pit_status,
        "edge_comparison": edge_comparison,
        "warnings": pit.get("warnings", []),
    }


def run(match_ids: list[int], target_market: str = "UNDER_2_5",
        lambda_mode: str = "production_compatible_pit",
        prob_engine: str = "shadow_v2", selector: str = "shadow_v2",
        odds_bookmaker: str = "1xBet", output_json: str | None = None) -> dict:
    if prob_engine != "shadow_v2":
        raise ValueError(f"comparison requires prob_engine=shadow_v2, got {prob_engine!r}")
    if selector != "shadow_v2":
        raise ValueError(f"comparison requires selector=shadow_v2, got {selector!r}")

    from backend.models.database import SessionLocal
    db = SessionLocal()
    comparisons = []
    try:
        for mid in match_ids:
            comparisons.append(_compare_one(db, mid, target_market))
    finally:
        db.close()

    status_counts: dict[str, int] = {}
    decision_flips = 0
    for c in comparisons:
        status_counts[c["pit_status"]] = status_counts.get(c["pit_status"], 0) + 1
        ec = c.get("edge_comparison")
        if ec and ec.get("decision_same") is False:
            decision_flips += 1

    out = {
        "tool": "audit_pit_lambda_comparison",
        "bookmaker": odds_bookmaker,
        "lambda_mode": lambda_mode,
        "target_market": target_market,
        "summary": {"matches": len(comparisons), "pit_status_counts": status_counts,
                    "decision_flips": decision_flips},
        "comparisons": comparisons,
        "used_for_final_prediction": False,
        "production_write": False,
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[pit-lambda-comparison] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    s = out["summary"]
    print(f"\n{'='*72}")
    print("Non-PIT vs PIT Lambda Comparison — Phase 16")
    print(f"  bookmaker=1xBet  target={out['target_market']}  "
          f"status={s['pit_status_counts']}  decision_flips={s['decision_flips']}")
    print(f"{'='*72}")
    for c in out["comparisons"]:
        if "error" in c:
            print(f"\nMatch {c['match_id']}: ERROR {c['error']}"); continue
        print(f"\nMatch {c['match_id']}: {c['fixture']} → {c['pit_status']}")
        print(f"  non-PIT λ: {c['legacy_non_pit_lambda']}")
        print(f"  PIT λ:     {c['pit_lambda']}")
        if c["delta"]:
            print(f"  delta:     {c['delta']}")
        if c["edge_comparison"]:
            e = c["edge_comparison"]
            print(f"  edge[{e['market']}]: non_pit={e['edge_non_pit']} pit={e['edge_pit']} "
                  f"decision_same={e['decision_same']}")
    print('='*72 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Non-PIT vs PIT Lambda Comparison (Phase 16)")
    ap.add_argument("--match-ids", required=True)
    ap.add_argument("--target-market", default="UNDER_2_5")
    ap.add_argument("--lambda-mode", default="production_compatible_pit")
    ap.add_argument("--prob-engine", default="shadow_v2")
    ap.add_argument("--selector", default="shadow_v2")
    ap.add_argument("--odds-bookmaker", default="1xBet")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.prob_engine != "shadow_v2":
        print("Error: --prob-engine must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.selector != "shadow_v2":
        print("Error: --selector must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    ids = [int(x.strip()) for x in args.match_ids.split(",") if x.strip()]
    out = run(match_ids=ids, target_market=args.target_market, lambda_mode=args.lambda_mode,
              prob_engine=args.prob_engine, selector=args.selector,
              odds_bookmaker=args.odds_bookmaker, output_json=args.output_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
