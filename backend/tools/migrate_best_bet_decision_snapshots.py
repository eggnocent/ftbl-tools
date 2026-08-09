"""Create the append-only robust-EV Best Bet decision ledger."""

from __future__ import annotations

import argparse
import hashlib
import json
import time

from backend.models.database import BestBetDecisionSnapshot, SchemaMigration, SessionLocal, init_db


VERSION = "20260809_003_best_bet_decision_snapshots"
NAME = "create_best_bet_decision_snapshot_table"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    db = SessionLocal()
    try:
        if db.get(SchemaMigration, VERSION):
            print(json.dumps({"status": "already_applied", "version": VERSION}))
            return 0
        if not args.apply:
            print(json.dumps({"status": "planned", "version": VERSION,
                              "table": BestBetDecisionSnapshot.__tablename__}))
            return 0
        started = time.monotonic()
        init_db()
        db.add(SchemaMigration(
            version=VERSION,
            name=NAME,
            checksum=hashlib.sha256(f"{VERSION}:{NAME}".encode()).hexdigest(),
            execution_ms=round((time.monotonic() - started) * 1000),
            details_json={"table": BestBetDecisionSnapshot.__tablename__},
        ))
        db.commit()
        print(json.dumps({"status": "applied", "version": VERSION}))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
