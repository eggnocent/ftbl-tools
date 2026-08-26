"""Plan or append one manually governed UEFA phase rollout transition."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.services.uefa_phase_policy_service import (
    apply_uefa_rollout_change,
    load_uefa_rollout_authority,
    plan_uefa_rollout_change,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--target", required=True,
        choices=("SHADOW", "CANARY", "FULL", "KILLED"),
    )
    parser.add_argument("--percent", type=float, default=0.0)
    parser.add_argument("--evidence-run-id", default=None)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--actor", default="operator")
    parser.add_argument("--db", default="football.db")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    engine = create_engine(f"sqlite:///{Path(args.db).expanduser().resolve()}")
    db = sessionmaker(bind=engine)()
    kwargs = {
        "target_state": args.target,
        "canary_percent": args.percent,
        "evidence_run_id": args.evidence_run_id,
        "operator_reason": args.reason,
        "actor": args.actor,
        "automatic": False,
    }
    try:
        plan = plan_uefa_rollout_change(db, **kwargs)
        if not args.apply:
            payload = {
                **{key: value for key, value in plan.items() if key != "evidence_run"},
                "dry_run": True,
                "current_authority": load_uefa_rollout_authority(db),
            }
            print(json.dumps(payload, indent=2, sort_keys=True, default=str))
            return 0 if plan["allowed"] else 2
        if not plan["allowed"]:
            print(json.dumps({
                **{key: value for key, value in plan.items() if key != "evidence_run"},
                "applied": False,
            }, indent=2, sort_keys=True, default=str))
            return 2
        event = apply_uefa_rollout_change(db, **kwargs)
        print(json.dumps({
            "applied": True,
            "event_id": event.event_id,
            "previous_state": event.previous_state,
            "target_state": event.target_state,
            "canary_percent": event.canary_percent,
            "authority": load_uefa_rollout_authority(db),
        }, indent=2, sort_keys=True, default=str))
        return 0
    finally:
        db.close()
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
