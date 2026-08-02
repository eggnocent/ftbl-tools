"""Add non-destructive indexes used by point-in-time historical replay."""
from __future__ import annotations

import argparse
import hashlib
import json
import time

from sqlalchemy import text

from backend.models.database import SchemaMigration, SessionLocal


VERSION = "20260802_003_historical_replay_indexes"
NAME = "add_match_history_indexes_for_pit_replay"
STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS ix_matches_home_history ON matches (league, season, home_team, match_date)",
    "CREATE INDEX IF NOT EXISTS ix_matches_away_history ON matches (league, season, away_team, match_date)",
)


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
            print(json.dumps({"status": "planned", "version": VERSION, "indexes": 2}, indent=2))
            return 0
        started = time.monotonic()
        for statement in STATEMENTS:
            db.execute(text(statement))
        db.add(SchemaMigration(
            version=VERSION,
            name=NAME,
            checksum=checksum,
            execution_ms=round((time.monotonic() - started) * 1000),
            details_json={"indexes": ["ix_matches_home_history", "ix_matches_away_history"]},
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
