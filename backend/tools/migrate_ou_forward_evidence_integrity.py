"""Quarantine legacy O/U evidence and enforce one eligible entry per match arm."""
from __future__ import annotations

import argparse
import hashlib
import json
import time

from sqlalchemy import text

from backend.models.database import SchemaMigration, SessionLocal, init_db


VERSION = "20260808_002_ou_forward_evidence_integrity"
NAME = "quarantine_legacy_ou_evidence_and_unique_eligible_match_arm"
INDEX_NAME = "uq_ou_forward_eval_eligible_match_arm"
LEGACY_STATUS = "QUARANTINED_PRE_INTEGRITY_FIX"
_CHECKSUM = hashlib.sha256(f"{VERSION}:{NAME}".encode()).hexdigest()


def _column_names(db) -> set[str]:
    return {str(row[1]) for row in db.execute(text("PRAGMA table_info(ou_forward_evaluations)")).all()}


def run(db, *, apply: bool) -> dict:
    """Preflight or apply the O/U forward-evidence integrity migration."""
    existing = db.get(SchemaMigration, VERSION)
    if existing is not None:
        return {"status": "already_applied", "version": VERSION, "index": INDEX_NAME}

    columns = _column_names(db)
    legacy_rows = int(db.execute(text("SELECT COUNT(*) FROM ou_forward_evaluations")).scalar_one())
    report = {
        "version": VERSION,
        "index": INDEX_NAME,
        "legacy_rows_to_quarantine": legacy_rows,
        "missing_columns": sorted({"selector_arm", "evidence_status"} - columns),
    }
    if not apply:
        return {"status": "planned", **report}

    started = time.monotonic()
    if "selector_arm" not in columns:
        db.execute(text(
            "ALTER TABLE ou_forward_evaluations "
            "ADD COLUMN selector_arm TEXT NOT NULL DEFAULT 'legacy_production'"
        ))
    if "evidence_status" not in columns:
        db.execute(text(
            "ALTER TABLE ou_forward_evaluations "
            f"ADD COLUMN evidence_status TEXT NOT NULL DEFAULT '{LEGACY_STATUS}'"
        ))
    # The first integrity cutover intentionally excludes every pre-existing row.
    # It preserves the record for audit while preventing retrospective reconstruction
    # from contaminating the new exact-line forward cohort.
    db.execute(text(
        "UPDATE ou_forward_evaluations "
        "SET selector_arm = 'legacy_production', evidence_status = :status"
    ), {"status": LEGACY_STATUS})
    db.execute(text(f"""
        CREATE UNIQUE INDEX IF NOT EXISTS {INDEX_NAME}
        ON ou_forward_evaluations(match_id, selector_arm)
        WHERE entry_status = 'VALID' AND evidence_status = 'ELIGIBLE'
    """))
    db.add(SchemaMigration(
        version=VERSION,
        name=NAME,
        checksum=_CHECKSUM,
        execution_ms=round((time.monotonic() - started) * 1000),
        details_json={"index": INDEX_NAME, "legacy_rows_quarantined": legacy_rows},
    ))
    db.commit()
    return {"status": "applied", **report}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="quarantine legacy rows and create the partial unique index")
    args = parser.parse_args()
    if args.apply:
        init_db()
    db = SessionLocal()
    try:
        print(json.dumps(run(db, apply=args.apply), indent=2, ensure_ascii=False))
        return 0
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
