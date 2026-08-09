"""Report paired legacy vs robust-EV Best Bet forward evidence."""

from __future__ import annotations

import json

from backend.models.database import SessionLocal
from backend.services.best_bet_forward_evaluation_service import evaluate_promotion_evidence


def main() -> int:
    db = SessionLocal()
    try:
        print(json.dumps(evaluate_promotion_evidence(db), indent=2))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
