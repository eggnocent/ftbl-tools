"""
Audit consistency between forward odds freshness and freeze dry-run odds status.

Manual CLI only. Runs the same match scope through the shared odds status
resolver and freeze dry-run, then reports status mismatches.
"""
from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"


def run(match_ids: list[int], odds_bookmaker: str = _BOOKMAKER,
        output_json: str | None = None,
        now: "datetime | None" = None) -> dict:
    if odds_bookmaker != _BOOKMAKER:
        raise ValueError("forward odds status consistency supports 1xBet only")

    from backend.core.prediction.forward_odds_status import resolve_forward_odds_status
    from backend.tools.freeze_shadow_watchlist_snapshots import run as freeze_run

    freshness_by_match = {
        int(mid): resolve_forward_odds_status(int(mid), bookmaker=odds_bookmaker, now=now)
        for mid in match_ids
    }
    freeze = freeze_run(
        match_ids=[int(mid) for mid in match_ids],
        prob_engine="shadow_v2",
        selector="shadow_v2",
        use_pit_lambda=True,
        decision_contract="llm_free_shadow_v1",
        include_robustness=True,
        group_correlated_markets=True,
        freeze_window_min_hours=1,
        freeze_window_max_hours=24,
        dry_run=True,
    )

    matches = []
    mismatches = 0
    for trace in freeze.get("eligibility_traces", []):
        mid = int(trace["match_id"])
        freshness_status = freshness_by_match[mid]["status"]
        freeze_status = (trace.get("odds_audit") or {}).get("status")
        if freeze_status is None:
            freeze_status = trace.get("final_reason")
        consistent = freshness_status == freeze_status
        if not consistent:
            mismatches += 1
        matches.append({
            "match_id": mid,
            "freshness_status": freshness_status,
            "freeze_status": freeze_status,
            "consistent": consistent,
        })

    out = {
        "tool": "audit_forward_odds_status_consistency",
        "bookmaker": odds_bookmaker,
        "summary": {
            "matches_checked": len(matches),
            "consistent": mismatches == 0,
            "mismatches": mismatches,
        },
        "matches": matches,
        "used_for_final_prediction": False,
        "production_write": False,
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[odds-status-consistency] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    s = out["summary"]
    print(f"\n{'='*70}")
    print("Forward Odds Status Consistency — Phase 19.5")
    print(f"{'='*70}")
    print(f"  matches_checked={s['matches_checked']}  consistent={s['consistent']}  "
          f"mismatches={s['mismatches']}")
    for row in out["matches"]:
        if not row["consistent"]:
            print(f"  mismatch match_id={row['match_id']} "
                  f"freshness={row['freshness_status']} freeze={row['freeze_status']}")
    print(f"{'='*70}\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Audit forward odds status consistency")
    ap.add_argument("--match-ids", required=True, help="Comma-separated match IDs")
    ap.add_argument("--odds-bookmaker", default=_BOOKMAKER)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    ids = [int(x.strip()) for x in args.match_ids.split(",") if x.strip()]
    out = run(ids, odds_bookmaker=args.odds_bookmaker, output_json=args.output_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
