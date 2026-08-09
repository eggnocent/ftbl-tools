"""Guard BTTS forward evidence against duplicate valid match-arm rows."""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from typing import Any

from sqlalchemy import text

from backend.models.database import SchemaMigration, SessionLocal, init_db


VERSION = "20260809_002_btts_forward_evidence_integrity"
NAME = "unique_valid_eligible_btts_forward_entry_per_match_arm"
INDEX_NAME = "uq_btts_forward_eval_valid_match_arm"
_CHECKSUM = hashlib.sha256(f"{VERSION}:{NAME}".encode()).hexdigest()


def _duplicates(db) -> list[dict[str, Any]]:
    rows = db.execute(text("""
        SELECT match_id, selector_arm, COUNT(*) AS count
        FROM btts_forward_evaluations
        WHERE entry_status = 'VALID' AND evidence_status = 'ELIGIBLE'
        GROUP BY match_id, selector_arm
        HAVING COUNT(*) > 1
        ORDER BY match_id, selector_arm
    """)).mappings().all()
    return [
        {"match_id": int(row["match_id"]), "selector_arm": str(row["selector_arm"]), "count": int(row["count"])}
        for row in rows
    ]


def run(db, *, apply: bool) -> dict[str, Any]:
    existing = db.get(SchemaMigration, VERSION)
    if existing is not None:
        return {"status": "already_applied", "version": VERSION, "index": INDEX_NAME}
    duplicates = _duplicates(db)
    if duplicates:
        return {
            "status": "preflight_failed",
            "version": VERSION,
            "index": INDEX_NAME,
            "duplicate_valid_match_arms": duplicates,
        }
    if not apply:
        return {
            "status": "planned",
            "version": VERSION,
            "index": INDEX_NAME,
            "duplicate_valid_match_arms": [],
        }
    started = time.monotonic()
    db.execute(text(f"""
        CREATE UNIQUE INDEX IF NOT EXISTS {INDEX_NAME}
        ON btts_forward_evaluations(match_id, selector_arm)
        WHERE entry_status = 'VALID' AND evidence_status = 'ELIGIBLE'
    """))
    db.add(SchemaMigration(
        version=VERSION,
        name=NAME,
        checksum=_CHECKSUM,
        execution_ms=round((time.monotonic() - started) * 1000),
        details_json={"index": INDEX_NAME, "duplicate_valid_match_arms": 0},
    ))
    db.commit()
    return {"status": "applied", "version": VERSION, "index": INDEX_NAME}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="create the partial unique index after a clean preflight")
    args = parser.parse_args()
    if args.apply:
        init_db()
    db = SessionLocal()
    try:
        report = run(db, apply=args.apply)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 2 if args.apply and report["status"] == "preflight_failed" else 0
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
