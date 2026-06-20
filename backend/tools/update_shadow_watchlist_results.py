"""
Update Shadow Watchlist Results — Phase 11 (shell).

Scans frozen shadow watchlist snapshots (result_status=pending), and when a
final score exists, marks them evaluated with:
  - market_hit (true/false)
  - profit_units at raw_odds assuming 1u shadow stake
  - closing odds (if available) + CLV (if closing odds available)

SHADOW-ONLY — only touches graph_shadow_watchlist_snapshots. NEVER writes
Prediction or Match.best_bet. No LLM. No auto bet placement.

This is a SHELL: result resolution covers totals (UNDER/OVER) + BTTS markets
deterministically; other markets are left pending with a note (extend later).
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


def _final_score(db, match_id: int) -> tuple[int, int] | None:
    """Return (home_score, away_score) if the match is finished, else None.

    Read-only. Prefers GraphForwardEvalResult, falls back to Match.
    """
    from backend.models.database import Match, GraphForwardEvalResult
    res = db.query(GraphForwardEvalResult).filter(
        GraphForwardEvalResult.match_id == match_id).first()
    if res is not None and res.home_score is not None and res.away_score is not None:
        return int(res.home_score), int(res.away_score)
    m = db.query(Match).filter(Match.id == match_id).first()
    if m is not None and (m.status or "").lower() in ("finished", "ft", "completed") \
            and m.home_score is not None and m.away_score is not None:
        return int(m.home_score), int(m.away_score)
    return None


def _evaluate_market(market: str, line: float | None,
                     home_score: int, away_score: int) -> bool | None:
    """Deterministic outcome for supported markets. None = unsupported/void."""
    total = home_score + away_score
    if market.startswith("UNDER") and line is not None:
        if abs(total - line) < 1e-9:
            return None  # push (integer line) — void
        return total < line
    if market.startswith("OVER") and line is not None:
        if abs(total - line) < 1e-9:
            return None
        return total > line
    if market == "BTTS_YES":
        return home_score >= 1 and away_score >= 1
    if market == "BTTS_NO":
        return not (home_score >= 1 and away_score >= 1)
    return None  # unsupported in shell (1X2/AH/DC) — extend later


def _profit_units(hit: bool | None, raw_odds: float | None) -> float | None:
    """1u shadow stake P/L. hit True → odds-1; False → -1; None(push/void) → 0."""
    if hit is None:
        return 0.0
    if raw_odds is None:
        return None
    return round((raw_odds - 1.0) if hit else -1.0, 4)


def _clv(raw_implied: float | None, closing_implied: float | None) -> dict | None:
    """CLV in implied-prob pp (book_clv): implied_close - implied_open for our pick."""
    if raw_implied is None or closing_implied is None:
        return None
    return {
        "open_implied":   round(raw_implied, 4),
        "close_implied":  round(closing_implied, 4),
        "book_clv_pp":    round((closing_implied - raw_implied) * 100, 2),
        "note": "book_clv only (single-book 1xBet, no sharp anchor)",
    }


def run(snapshot_id: str | None = None, output_json: str | None = None,
        include_retrospective_debug: bool = False) -> dict:
    """Resolve pending frozen snapshots that now have a final score. Shadow-only.

    By default ONLY evaluates snapshot_mode=FORWARD. RETROSPECTIVE_DEBUG rows
    (post-kickoff debug freezes) are skipped — they are excluded from metrics —
    unless include_retrospective_debug=True.
    """
    from backend.models.database import SessionLocal, GraphShadowWatchlistSnapshot, init_db

    init_db()

    db = SessionLocal()
    evaluated, still_pending, unsupported = [], [], []
    skipped_retrospective_debug = []
    try:
        q = db.query(GraphShadowWatchlistSnapshot).filter(
            GraphShadowWatchlistSnapshot.result_status == "pending")
        if snapshot_id:
            q = q.filter(GraphShadowWatchlistSnapshot.snapshot_id == snapshot_id)
        rows = q.all()

        for r in rows:
            # PIT hygiene: skip retrospective-debug rows unless explicitly included.
            if (r.snapshot_mode == "RETROSPECTIVE_DEBUG" or r.excluded_from_metrics) \
                    and not include_retrospective_debug:
                skipped_retrospective_debug.append({
                    "match_id": r.match_id, "market": r.market,
                    "reason": "SKIPPED_RETROSPECTIVE_DEBUG_EXCLUDED_FROM_METRICS",
                })
                continue
            score = _final_score(db, r.match_id)
            if score is None:
                still_pending.append({"match_id": r.match_id, "market": r.market})
                continue
            hs, as_ = score
            hit = _evaluate_market(r.market, r.line, hs, as_)
            if hit is None and not (r.market.startswith(("UNDER", "OVER")) or r.market.startswith("BTTS")):
                # Unsupported market type in shell — leave pending with note.
                unsupported.append({"match_id": r.match_id, "market": r.market})
                continue

            profit = _profit_units(hit, r.raw_odds)
            outcome = {
                "home_score": hs, "away_score": as_, "total_goals": hs + as_,
                "market_hit": hit,
                "profit_units_1u": profit,
                "void": hit is None,
            }
            r.outcome_json = json.dumps(outcome)
            r.result_status = "void" if hit is None else "evaluated"
            r.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()

            evaluated.append({
                "match_id": r.match_id, "fixture": r.fixture, "market": r.market,
                "raw_odds": r.raw_odds, "market_hit": hit,
                "profit_units_1u": profit, "result_status": r.result_status,
                "used_for_final_prediction": False, "production_allowed": False,
            })
    finally:
        db.close()

    out = {
        "tool": "update_shadow_watchlist_results",
        "used_for_final_prediction": False,
        "production_write": False,
        "include_retrospective_debug": include_retrospective_debug,
        "summary": {
            "evaluated":   len(evaluated),
            "still_pending": len(still_pending),
            "unsupported_market": len(unsupported),
            "skipped_retrospective_debug": len(skipped_retrospective_debug),
        },
        "evaluated": evaluated,
        "still_pending": still_pending,
        "unsupported_market": unsupported,
        "skipped_retrospective_debug": skipped_retrospective_debug,
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[update-results] Report written to {output_json}")
    return out


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Update Shadow Watchlist Results (Phase 11 shell)")
    ap.add_argument("--snapshot-id", default=None, help="Limit to one freeze run")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--include-retrospective-debug", action="store_true",
                    help="Also evaluate RETROSPECTIVE_DEBUG rows (normally excluded from metrics)")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    out = run(snapshot_id=args.snapshot_id, output_json=args.output_json,
              include_retrospective_debug=args.include_retrospective_debug)
    if not args.quiet:
        s = out["summary"]
        print(f"\nShadow watchlist results: evaluated={s['evaluated']}  "
              f"pending={s['still_pending']}  unsupported={s['unsupported_market']}  "
              f"skipped_retrospective_debug={s['skipped_retrospective_debug']}")
        for e in out["evaluated"]:
            print(f"  {e['match_id']} {e.get('fixture','')} {e['market']} @ {e['raw_odds']}: "
                  f"hit={e['market_hit']} P/L={e['profit_units_1u']}u ({e['result_status']})")


if __name__ == "__main__":
    main()
