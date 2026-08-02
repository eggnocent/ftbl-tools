"""Settle finished forward O/U evidence rows without touching production predictions."""
from __future__ import annotations

import argparse
import json

from backend.models.database import SessionLocal
from backend.services.ou_forward_evaluation_service import settle_finished_evaluations


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    db = SessionLocal()
    try:
        print(json.dumps(settle_finished_evaluations(db, limit=args.limit), indent=2))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
