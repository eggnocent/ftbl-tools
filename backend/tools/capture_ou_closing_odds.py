"""Cron-friendly closing capture for forward O/U evaluation (T−15m to T+5m)."""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta

from backend.models.database import Match, OuForwardEvaluation, SessionLocal
from backend.services.odds_service import fetch_closing_odds
from backend.services.ou_forward_evaluation_service import settle_finished_evaluations, capture_closing_snapshots
from backend.core.timeframes import utc_naive, WIB
from datetime import timezone


CLOSE_OPEN_BEFORE = timedelta(minutes=15)
CLOSE_OPEN_AFTER = timedelta(minutes=5)


def run(*, limit: int = 30, settle: bool = True, now: datetime | None = None) -> dict:
    current = utc_naive(now or datetime.utcnow())
    earliest_kickoff = current - CLOSE_OPEN_AFTER
    latest_kickoff = current + CLOSE_OPEN_BEFORE
    db = SessionLocal()
    try:
        matches = (
            db.query(Match)
            .join(OuForwardEvaluation, OuForwardEvaluation.match_id == Match.id)
            .filter(
                Match.match_date >= earliest_kickoff.replace(tzinfo=timezone.utc).astimezone(WIB).replace(tzinfo=None),
                Match.match_date <= latest_kickoff.replace(tzinfo=timezone.utc).astimezone(WIB).replace(tzinfo=None),
                OuForwardEvaluation.evidence_status == "ELIGIBLE",
                OuForwardEvaluation.entry_status == "VALID",
                OuForwardEvaluation.closing_status == "PENDING",
            )
            .distinct().order_by(Match.match_date, Match.id).limit(limit).all()
        )
        results = []
        for match in matches:
            try:
                results.append({
                    "match_id": match.id,
                    "fixture": f"{match.home_team} vs {match.away_team}",
                    "predictions_updated": fetch_closing_odds(match.id, db),
                })
            except Exception as exc:
                db.rollback()
                results.append({"match_id": match.id, "error": str(exc)})
        overdue = (db.query(Match).join(OuForwardEvaluation, OuForwardEvaluation.match_id == Match.id)
                   .filter(Match.match_date < earliest_kickoff.replace(tzinfo=timezone.utc).astimezone(WIB).replace(tzinfo=None),
                           OuForwardEvaluation.evidence_status == "ELIGIBLE", OuForwardEvaluation.entry_status == "VALID",
                           OuForwardEvaluation.closing_status == "PENDING").distinct().all())
        for match in overdue:
            capture_closing_snapshots(db, match=match, closing_odds=None, captured_at=current)
        settlement = settle_finished_evaluations(db) if settle else {"settled": 0}
        return {
            "window_utc": [earliest_kickoff.isoformat(), latest_kickoff.isoformat()], "matches_found": len(matches),
            "results": results, "settlement": settlement,
        }
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--no-settle", action="store_true", help="skip settlement of newly finished rows")
    args = parser.parse_args()
    print(json.dumps(run(limit=args.limit, settle=not args.no_settle), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
