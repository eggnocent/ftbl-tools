"""Create BTTS point-in-time feature and frozen-shadow artifact tables."""

from __future__ import annotations

import argparse
import hashlib
import json
import time

from backend.models.database import (
    BttsPitFeatureSnapshot,
    BttsShadowModelArtifact,
    SchemaMigration,
    SessionLocal,
    init_db,
)


VERSION = "20260809_003_btts_pit_shadow"
NAME = "create_btts_pit_snapshot_and_shadow_artifact_tables"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="create PIT tables and persist migration record")
    args = parser.parse_args()
    db = SessionLocal()
    try:
        if db.get(SchemaMigration, VERSION):
            print(json.dumps({"status": "already_applied", "version": VERSION}, ensure_ascii=False, indent=2))
            return 0
        report = {
            "version": VERSION,
            "tables": [BttsPitFeatureSnapshot.__tablename__, BttsShadowModelArtifact.__tablename__],
        }
        if not args.apply:
            print(json.dumps({"status": "planned", **report}, ensure_ascii=False, indent=2))
            return 0
        started = time.monotonic()
        init_db()
        db.add(SchemaMigration(
            version=VERSION,
            name=NAME,
            checksum=hashlib.sha256(f"{VERSION}:{NAME}".encode()).hexdigest(),
            execution_ms=round((time.monotonic() - started) * 1000),
            details_json=report,
        ))
        db.commit()
        print(json.dumps({"status": "applied", **report}, ensure_ascii=False, indent=2))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
