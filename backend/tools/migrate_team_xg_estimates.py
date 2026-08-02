"""Versioned migration for the separate non-goal xG estimate store.

Usage:
    PYTHONPATH=. venv/bin/python -m backend.tools.migrate_team_xg_estimates --apply
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time

from backend.models.database import SchemaMigration, SessionLocal, TeamXgEstimate, init_db


VERSION = "20260802_001_team_xg_estimates"
NAME = "create_team_xg_estimates"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="create table and write migration ledger")
    args = parser.parse_args()
    checksum = hashlib.sha256(f"{VERSION}:{NAME}".encode()).hexdigest()
    db = SessionLocal()
    try:
        existing = db.get(SchemaMigration, VERSION)
        if existing:
            print(json.dumps({"status": "already_applied", "version": VERSION}, indent=2))
            return 0
        if not args.apply:
            print(json.dumps({
                "status": "planned", "version": VERSION, "table": TeamXgEstimate.__tablename__,
                "apply_command": "PYTHONPATH=. venv/bin/python -m backend.tools.migrate_team_xg_estimates --apply",
            }, indent=2))
            return 0
        started = time.monotonic()
        init_db()  # SQLAlchemy checkfirst makes this idempotent for SQLite.
        db.add(SchemaMigration(
            version=VERSION,
            name=NAME,
            checksum=checksum,
            execution_ms=round((time.monotonic() - started) * 1000),
            details_json={"table": TeamXgEstimate.__tablename__, "policy": "non_goal_prior_xg_v1"},
        ))
        db.commit()
        print(json.dumps({"status": "applied", "version": VERSION, "table": TeamXgEstimate.__tablename__}, indent=2))
        return 0
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
