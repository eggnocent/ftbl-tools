"""Settle completed robust-EV shadow Best Bet decisions.

Usage:
  PYTHONPATH=. venv/bin/python -m backend.tools.settle_best_bet_economic_shadow
"""

from __future__ import annotations

import argparse
import json

from backend.models.database import SessionLocal
from backend.services.best_bet_forward_evaluation_service import settle_finished_best_bet_snapshots


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    db = SessionLocal()
    try:
        print(json.dumps(settle_finished_best_bet_snapshots(db, limit=args.limit), indent=2))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
