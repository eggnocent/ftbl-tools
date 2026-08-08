"""Cron-friendly AH closing capture (T−15m to T+5m) plus settlement."""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta
from typing import Any

from backend.models.database import AhForwardEvaluation, Match, SessionLocal
from backend.services.ah_forward_evaluation_service import settle_finished_evaluations
from backend.services.odds_service import fetch_closing_odds


CLOSE_OPEN_BEFORE = timedelta(minutes=15)
CLOSE_OPEN_AFTER = timedelta(minutes=5)


def run(*, limit: int = 100, settle: bool = True, now: datetime | None = None) -> dict[str, Any]:
    """Capture due AH close quotes and settle all finished evidence rows.

    This runner is safe for external cron: it only asks the existing closing
    capture service to process rows whose close remains pending.  The service
    itself performs the exact-line validation and commits state transitions.
    """
    current = (now or datetime.utcnow()).replace(tzinfo=None)
    lo, hi = current - CLOSE_OPEN_BEFORE, current + CLOSE_OPEN_AFTER
    db = SessionLocal()
    try:
        matches = (
            db.query(Match)
            .join(AhForwardEvaluation, AhForwardEvaluation.match_id == Match.id)
            .filter(
                Match.match_date >= lo,
                Match.match_date <= hi,
                AhForwardEvaluation.entry_status == "VALID",
                AhForwardEvaluation.closing_status == "PENDING",
            )
            .distinct()
            .order_by(Match.match_date, Match.id)
            .limit(limit)
            .all()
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

        settlement = settle_finished_evaluations(db) if settle else {"settled": 0}
        return {
            "window_utc": [lo.isoformat(), hi.isoformat()],
            "matches_found": len(matches),
            "results": results,
            "settlement": settlement,
        }
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--no-settle", action="store_true", help="skip settlement of finished evidence")
    args = parser.parse_args()
    print(json.dumps(run(limit=args.limit, settle=not args.no_settle), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
