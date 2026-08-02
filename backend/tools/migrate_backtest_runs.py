"""Create isolated persistent storage for Python-only historical backtests."""
from __future__ import annotations

import argparse
import hashlib
import json
import time

from backend.models.database import BacktestRun, BacktestRunMatch, SchemaMigration, SessionLocal, init_db


VERSION = "20260802_002_backtest_runs"
NAME = "create_isolated_backtest_run_tables"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    checksum = hashlib.sha256(f"{VERSION}:{NAME}".encode()).hexdigest()
    db = SessionLocal()
    try:
        if db.get(SchemaMigration, VERSION):
            print(json.dumps({"status": "already_applied", "version": VERSION}, indent=2))
            return 0
        if not args.apply:
            print(json.dumps({"status": "planned", "version": VERSION, "tables": [BacktestRun.__tablename__, BacktestRunMatch.__tablename__]}, indent=2))
            return 0
        started = time.monotonic()
        init_db()
        db.add(SchemaMigration(
            version=VERSION, name=NAME, checksum=checksum,
            execution_ms=round((time.monotonic() - started) * 1000),
            details_json={"tables": [BacktestRun.__tablename__, BacktestRunMatch.__tablename__]},
        ))
        db.commit()
        print(json.dumps({"status": "applied", "version": VERSION}, indent=2))
        return 0
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
