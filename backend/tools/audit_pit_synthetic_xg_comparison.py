"""
PIT Lambda: goals-only vs synthetic-xG Comparison — Phase 17.

Compares the PIT-safe lambda computed from as-of goals only versus the PIT-safe
lambda that prefers leak-free match-level synthetic-xG, and whether the target
market's edge / decision changes. Audit-only — no DB writes, no LLM, no
production market selection. 1xBet only.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"


def _edge_for(lh, la, league, odds, target_market):
    from backend.tools.audit_shadow_lambda_production_parity import _eval_mode
    var_ctx = {"var_home": 0, "var_away": 0, "n_matches": 0}
    is_nt = any(t in league.lower() for t in
                ("world cup", "nations", "qualif", "friendl", "copa", "euro", "asian cup"))
    mctx = {"is_nt": is_nt, "is_cup": False, "league": league}
    rctx = {"team_stats_tier": "MEDIUM", "player_coverage": 0.0, "variance_warnings": []}
    return _eval_mode(lh, la, var_ctx, mctx, rctx, odds, target_market)


def _compare_one(db, match_id: int, target_market: str) -> dict:
    from backend.models.database import Match
    from backend.core.prediction.pit_lambda_adapter import compute_production_compatible_lambda_pit
    from backend.services.odds_service import get_odds_summary

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {"match_id": match_id, "error": "MATCH_NOT_FOUND", "pit_status": "BLOCKED"}

    league = match.league
    cutoff = getattr(match, "match_date", None)
    odds = get_odds_summary(match_id, db)

    pit_goals = compute_production_compatible_lambda_pit(
        db, match_id, cutoff_at=cutoff, include_trace=False, use_pit_synthetic_xg=False)
    pit_xg = compute_production_compatible_lambda_pit(
        db, match_id, cutoff_at=cutoff, include_trace=False, use_pit_synthetic_xg=True)

    def _lam_block(p):
        if p.get("blocked"):
            return {"home": None, "away": None, "total": None,
                    "available": False, "reason": p.get("reason")}
        return {"home": p["lambda_home"], "away": p["lambda_away"],
                "total": p["total_lambda"], "available": True}

    edge_goals = edge_xg = None
    dec_goals = dec_xg = "UNAVAILABLE"
    xg_used = bool(pit_xg.get("synthetic_xg_status") == "SAFE")

    if odds and not pit_goals.get("blocked"):
        r = _edge_for(pit_goals["lambda_home"], pit_goals["lambda_away"], league, odds, target_market)
        edge_goals = r.get("edge"); dec_goals = "PASS" if r.get("passes") else "FAIL"
    if odds and not pit_xg.get("blocked") and xg_used:
        r = _edge_for(pit_xg["lambda_home"], pit_xg["lambda_away"], league, odds, target_market)
        edge_xg = r.get("edge"); dec_xg = "PASS" if r.get("passes") else "FAIL"

    # pit_status: READY if leak-free xG used; PARTIAL if goals fallback; BLOCKED if no λ.
    if pit_xg.get("blocked"):
        pit_status = "BLOCKED"
    elif xg_used:
        pit_status = "READY"
    else:
        pit_status = "PARTIAL"

    return {
        "match_id": match_id,
        "fixture": f"{match.home_team} vs {match.away_team}",
        "league": league,
        "cutoff_at": cutoff.isoformat() if cutoff else None,
        "pit_lambda_goals_only": _lam_block(pit_goals),
        "pit_lambda_with_synthetic_xg": {
            **_lam_block(pit_xg),
            "synthetic_xg_status": pit_xg.get("synthetic_xg_status"),
            "reason": (None if xg_used else "NO_PRIOR_XG_HISTORY_BEFORE_CUTOFF"),
        },
        "edge_comparison": {
            "market": target_market,
            "edge_goals_only_pit": edge_goals,
            "edge_pit_xg": edge_xg,
            "decision_goals_only_pit": dec_goals,
            "decision_pit_xg": dec_xg,
        },
        "pit_status": pit_status,
        "warnings": pit_xg.get("warnings", []),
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
    for c in comparisons:
        status_counts[c["pit_status"]] = status_counts.get(c["pit_status"], 0) + 1

    out = {
        "tool": "audit_pit_synthetic_xg_comparison",
        "bookmaker": odds_bookmaker,
        "lambda_mode": lambda_mode,
        "target_market": target_market,
        "summary": {"matches": len(comparisons), "pit_status_counts": status_counts},
        "comparisons": comparisons,
        "used_for_final_prediction": False,
        "production_write": False,
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[pit-synthetic-xg-comparison] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    s = out["summary"]
    print(f"\n{'='*72}")
    print("PIT Lambda: goals-only vs synthetic-xG Comparison — Phase 17")
    print(f"  bookmaker=1xBet  target={out['target_market']}  status={s['pit_status_counts']}")
    print(f"{'='*72}")
    for c in out["comparisons"]:
        if "error" in c:
            print(f"\nMatch {c['match_id']}: ERROR {c['error']}"); continue
        print(f"\nMatch {c['match_id']}: {c['fixture']} → {c['pit_status']}")
        print(f"  goals-only PIT λ: {c['pit_lambda_goals_only']}")
        print(f"  synthetic-xG PIT λ: {c['pit_lambda_with_synthetic_xg']}")
        e = c["edge_comparison"]
        print(f"  edge[{e['market']}]: goals={e['edge_goals_only_pit']}({e['decision_goals_only_pit']}) "
              f"xg={e['edge_pit_xg']}({e['decision_pit_xg']})")
    print('='*72 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="PIT goals-only vs synthetic-xG Comparison (Phase 17)")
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
