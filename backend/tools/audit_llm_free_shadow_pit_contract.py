"""
LLM-Free Shadow PIT Feature Contract Audit — Phase 15.

Runs the PIT feature contract for each match's LLM-free shadow decision and
summarizes which matches are PIT-ready vs PIT-blocked, plus unknown/unsafe
feature counts. Audit-only — no DB writes, no LLM, no production market
selection, no Prediction writes. 1xBet only.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"


def _audit_one(db, match_id: int) -> dict:
    from backend.models.database import Match
    from backend.core.prediction.pit_feature_contract import build_pit_feature_contract
    from backend.services.odds_service import get_odds_summary

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {"match_id": match_id, "error": "MATCH_NOT_FOUND",
                "overall_status": "BLOCKED"}

    odds = get_odds_summary(match_id, db)
    feature_snapshot = {
        "odds_snapshot_at": (odds or {}).get("fetched_at"),
        "team_stats_cutoff": None,
        "variance_cutoff": None,
        "dc_rho_config_version": "dc_rho.json",
    }
    pit = build_pit_feature_contract(
        match_id, kickoff_at=getattr(match, "match_date", None),
        feature_snapshot=feature_snapshot)
    return {
        "match_id": match_id,
        "fixture": f"{match.home_team} vs {match.away_team}",
        "league": match.league,
        "overall_status": pit["overall_status"],
        "critical_features_pit_safe": pit["critical_features_pit_safe"],
        "blocking_reasons": pit["blocking_reasons"],
        "warnings": pit["warnings"],
        "unknown_feature_count": pit["unknown_feature_count"],
        "unsafe_feature_count": pit["unsafe_feature_count"],
        "features": pit["features"],
    }


def run(match_ids: list[int], lambda_mode: str = "production_compatible",
        prob_engine: str = "shadow_v2", selector: str = "shadow_v2",
        odds_bookmaker: str = "1xBet", output_json: str | None = None) -> dict:
    if prob_engine != "shadow_v2":
        raise ValueError(f"audit requires prob_engine=shadow_v2, got {prob_engine!r}")
    if selector != "shadow_v2":
        raise ValueError(f"audit requires selector=shadow_v2, got {selector!r}")

    from backend.models.database import SessionLocal
    db = SessionLocal()
    matches = []
    try:
        for mid in match_ids:
            matches.append(_audit_one(db, mid))
    finally:
        db.close()

    pit_ready = sum(1 for m in matches if m.get("overall_status") == "READY")
    pit_blocked = sum(1 for m in matches if m.get("overall_status") == "BLOCKED")
    unknown_total = sum(m.get("unknown_feature_count", 0) for m in matches)
    unsafe_total = sum(m.get("unsafe_feature_count", 0) for m in matches)

    out = {
        "tool": "audit_llm_free_shadow_pit_contract",
        "bookmaker": odds_bookmaker,
        "lambda_mode": lambda_mode,
        "summary": {
            "matches_scanned": len(matches),
            "pit_ready": pit_ready,
            "pit_blocked": pit_blocked,
            "unknown_feature_count": unknown_total,
            "unsafe_feature_count": unsafe_total,
        },
        "matches": matches,
        "used_for_final_prediction": False,
        "production_write": False,
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[pit-audit] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    s = out["summary"]
    print(f"\n{'='*70}")
    print("LLM-Free Shadow PIT Feature Contract Audit — Phase 15")
    print(f"  bookmaker=1xBet  scanned={s['matches_scanned']}  "
          f"ready={s['pit_ready']}  blocked={s['pit_blocked']}  "
          f"unknown={s['unknown_feature_count']}  unsafe={s['unsafe_feature_count']}")
    print(f"{'='*70}")
    for m in out["matches"]:
        if "error" in m:
            print(f"\nMatch {m['match_id']}: ERROR {m['error']}"); continue
        print(f"\nMatch {m['match_id']}: {m['fixture']} → {m['overall_status']}")
        print(f"  critical_features_pit_safe: {m['critical_features_pit_safe']}")
        if m["blocking_reasons"]:
            print(f"  blocking: {m['blocking_reasons']}")
        for f in m["features"]:
            if f["required_for_decision"]:
                print(f"    [{f['pit_status']:<10}] {f['feature']:<38} "
                      f"blocking={f['blocking']} {f['reason'] or ''}")
    print('='*70 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="LLM-Free Shadow PIT Contract Audit (Phase 15)")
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
