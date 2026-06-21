"""
LLM-Free Shadow vs Production Decision Comparison — Phase 14.

Compares the LLM-free shadow decision contract against the current production
Prediction (best_bet) per match, surfacing where the two diverge. Audit-only:
reads production predictions, never writes. Does NOT trigger a production
prediction. 1xBet only.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"


def _production_for(db, match_id: int) -> dict:
    """Read the existing production best_bet for a match. Never triggers prediction."""
    from backend.models.database import Match
    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {"available": False, "reason": "MATCH_NOT_FOUND"}
    best_bet = getattr(match, "best_bet", None)
    if not best_bet:
        return {"available": False, "reason": "PRODUCTION_PREDICTION_NOT_AVAILABLE"}
    try:
        bb = json.loads(best_bet) if isinstance(best_bet, str) else best_bet
    except (ValueError, TypeError):
        return {"available": False, "reason": "PRODUCTION_BEST_BET_UNPARSEABLE"}
    return {
        "available": True,
        "uses_llm": True,  # production path uses LLM Turn 1 direction (Framework B)
        "best_bet": bb.get("market") or bb.get("selection") or bb,
        "raw": bb,
    }


def _compare_one(db, match_id: int, lambda_mode: str, prob_engine: str,
                 selector: str) -> dict:
    from backend.core.prediction.shadow_decision_contract import build_llm_free_shadow_decision

    prod = _production_for(db, match_id)
    contract = build_llm_free_shadow_decision(
        match_id, lambda_mode=lambda_mode, prob_engine=prob_engine,
        selector=selector, bookmaker=_BOOKMAKER, db=db)

    shadow_bet = contract.get("best_shadow_bet") or {}
    shadow_market = shadow_bet.get("market")
    shadow_side = shadow_bet.get("side")

    shadow_block = {
        "available": bool(shadow_market),
        "uses_llm": False,
        "best_shadow_bet": shadow_market,
        "tier": shadow_bet.get("tier"),
        "production_allowed": contract.get("production_allowed", False),
        "decision_contract": contract.get("decision_contract"),
    }

    # Comparison
    if not prod["available"]:
        comparison = {
            "same_market": None,
            "same_side": None,
            "decision_delta": "PRODUCTION_PREDICTION_NOT_AVAILABLE",
            "reason": prod.get("reason"),
        }
    elif not shadow_market:
        comparison = {
            "same_market": None,
            "same_side": None,
            "decision_delta": "SHADOW_NOT_EXECUTABLE",
            "reason": (contract.get("best_shadow_bet") or {}).get("reason"),
        }
    else:
        prod_market = str(prod.get("best_bet") or "")
        same_market = shadow_market.lower() in prod_market.lower() if prod_market else False
        comparison = {
            "same_market": same_market,
            "same_side": same_market and (str(shadow_side or "").lower() in prod_market.lower()),
            "decision_delta": ("SHADOW_MATCHES_LLM_PRODUCTION" if same_market
                               else "SHADOW_DIFFERS_FROM_LLM_PRODUCTION"),
            "reason": "LLM_FREE_SHADOW_DECISION_CONTRACT",
        }

    return {
        "match_id": match_id,
        "fixture": contract.get("fixture"),
        "production": prod if not prod["available"] else
                      {"available": True, "uses_llm": True, "best_bet": prod["best_bet"]},
        "shadow_llm_free": shadow_block,
        "comparison": comparison,
    }


def run(match_ids: list[int], lambda_mode: str = "production_compatible",
        prob_engine: str = "shadow_v2", selector: str = "shadow_v2",
        odds_bookmaker: str = "1xBet", output_json: str | None = None) -> dict:
    if prob_engine != "shadow_v2":
        raise ValueError(f"compare requires prob_engine=shadow_v2, got {prob_engine!r}")
    if selector != "shadow_v2":
        raise ValueError(f"compare requires selector=shadow_v2, got {selector!r}")

    from backend.models.database import SessionLocal
    db = SessionLocal()
    comparisons = []
    try:
        for mid in match_ids:
            comparisons.append(_compare_one(db, mid, lambda_mode, prob_engine, selector))
    finally:
        db.close()

    # Summary
    deltas: dict[str, int] = {}
    for c in comparisons:
        d = c["comparison"]["decision_delta"]
        deltas[d] = deltas.get(d, 0) + 1

    out = {
        "tool": "compare_llm_free_shadow_vs_production",
        "bookmaker": odds_bookmaker,
        "lambda_mode": lambda_mode,
        "summary": {"matches": len(comparisons), "decision_delta_counts": deltas},
        "comparisons": comparisons,
        "used_for_final_prediction": False,
        "production_write": False,
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[compare] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*70}")
    print("LLM-Free Shadow vs Production Comparison — Phase 14")
    print(f"  bookmaker=1xBet  lambda_mode={out['lambda_mode']}")
    print(f"  deltas: {out['summary']['decision_delta_counts']}")
    print(f"{'='*70}")
    for c in out["comparisons"]:
        print(f"\nMatch {c['match_id']}: {c.get('fixture')}")
        print(f"  production: {c['production']}")
        print(f"  shadow_llm_free: {c['shadow_llm_free']}")
        print(f"  comparison: {c['comparison']}")
    print('='*70 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="LLM-Free Shadow vs Production Comparison (Phase 14)")
    ap.add_argument("--match-ids", required=True)
    ap.add_argument("--lambda-mode", default="production_compatible")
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
    out = run(match_ids=ids, lambda_mode=args.lambda_mode, prob_engine=args.prob_engine,
              selector=args.selector, odds_bookmaker=args.odds_bookmaker,
              output_json=args.output_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
