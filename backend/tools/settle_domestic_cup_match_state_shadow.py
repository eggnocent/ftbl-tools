"""Settle eligible domestic-cup match-state shadows with regulation evidence."""
from __future__ import annotations

import argparse
import json

from backend.models.database import SessionLocal
from backend.services.domestic_cup_match_state_shadow_service import (
    settle_match_state_shadow_snapshots,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--match-id", type=int, default=None)
    args = parser.parse_args(argv)
    db = SessionLocal()
    try:
        result = settle_match_state_shadow_snapshots(db, match_id=args.match_id)
    finally:
        db.close()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
