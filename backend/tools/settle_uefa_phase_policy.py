"""Settle frozen UEFA phase decisions from explicit regulation-time evidence."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Match, UefaPhasePolicyDecisionRow, UefaPhasePolicyResult
from backend.services.uefa_phase_policy_service import settle_uefa_phase_decisions


def _pending_count(db, match_id: int | None) -> int:
    query = (
        db.query(UefaPhasePolicyDecisionRow)
        .join(Match, Match.id == UefaPhasePolicyDecisionRow.match_id)
        .outerjoin(
            UefaPhasePolicyResult,
            UefaPhasePolicyResult.decision_id == UefaPhasePolicyDecisionRow.id,
        )
        .filter(
            UefaPhasePolicyResult.id.is_(None),
            Match.status == "finished",
            UefaPhasePolicyDecisionRow.is_pre_kickoff.is_(True),
            UefaPhasePolicyDecisionRow.used_for_final_prediction.is_(True),
        )
    )
    if match_id is not None:
        query = query.filter(UefaPhasePolicyDecisionRow.match_id == int(match_id))
    return query.count()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="football.db")
    parser.add_argument("--match-id", type=int, default=None)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    database = Path(args.db).expanduser().resolve()
    if not database.exists():
        raise FileNotFoundError(f"database not found: {database}")
    engine = create_engine(f"sqlite:///{database}")
    db = sessionmaker(bind=engine)()
    try:
        pending = _pending_count(db, args.match_id)
        result = (
            settle_uefa_phase_decisions(db, match_id=args.match_id)
            if args.apply else {"settled": 0, "skipped": 0}
        )
    finally:
        db.close()
        engine.dispose()

    print(json.dumps({
        "database": str(database),
        "match_id": args.match_id,
        "apply": bool(args.apply),
        "finished_unsettled": pending,
        **result,
    }, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
