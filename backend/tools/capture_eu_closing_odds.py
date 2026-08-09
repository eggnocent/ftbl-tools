"""Cron-friendly EU Handicap close capture (T−15m to T+5m) plus settlement."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta

from backend.models.database import EuForwardEvaluation, Match, SessionLocal
from backend.services.eu_forward_evaluation_service import capture_closing_snapshot, settle_finished_evaluations
from backend.services.odds_service import fetch_closing_odds, get_odds_summary


CLOSE_OPEN_BEFORE = timedelta(minutes=15)
CLOSE_OPEN_AFTER = timedelta(minutes=5)


def run(*, limit: int = 100, settle: bool = True, now: datetime | None = None) -> dict:
    current = (now or datetime.utcnow()).replace(tzinfo=None)
    lo, hi = current - CLOSE_OPEN_AFTER, current + CLOSE_OPEN_BEFORE
    db = SessionLocal()
    try:
        matches = (
            db.query(Match)
            .join(EuForwardEvaluation, EuForwardEvaluation.match_id == Match.id)
            .filter(
                Match.match_date >= lo,
                Match.match_date <= hi,
                EuForwardEvaluation.evidence_status == "ELIGIBLE",
                EuForwardEvaluation.entry_status == "VALID",
                EuForwardEvaluation.closing_status == "PENDING",
            )
            .distinct().order_by(Match.match_date, Match.id).limit(limit).all()
        )
        results = []
        for match in matches:
            try:
                fetch = fetch_closing_odds(match.id, db)
                results.append({
                    "match_id": match.id,
                    "fixture": f"{match.home_team} vs {match.away_team}",
                    "predictions_updated": fetch,
                    "capture": capture_closing_snapshot(
                        db, match=match, closing_odds=get_odds_summary(match.id, db), captured_at=current,
                    ),
                })
            except Exception as exc:
                db.rollback()
                results.append({"match_id": match.id, "error": str(exc)})
        return {
            "window_utc": [lo.isoformat(), hi.isoformat()],
            "matches_found": len(matches),
            "results": results,
            "settlement": settle_finished_evaluations(db) if settle else {"settled": 0},
        }
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--no-settle", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(limit=args.limit, settle=not args.no_settle), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
