"""Materialize non-goal prior-season xG estimates and report coverage.

Examples:
    PYTHONPATH=. venv/bin/python -m backend.tools.backfill_prior_xg_estimates --all --apply
    PYTHONPATH=. venv/bin/python -m backend.tools.backfill_prior_xg_estimates --season 2025-2026 --apply
"""
from __future__ import annotations

import argparse
import json

from sqlalchemy import func

from backend.core.prediction.prior_xg_resolver import MODEL_VERSION, materialize_estimates, native_xg_rates
from backend.models.database import SessionLocal, TeamStats, TeamXgEstimate


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true", help="include all historical league seasons")
    parser.add_argument("--season", action="append", default=[], help="target season (repeatable)")
    parser.add_argument("--league", action="append", default=[], help="target league (repeatable)")
    parser.add_argument("--apply", action="store_true", help="persist materialized estimates")
    args = parser.parse_args()
    if not args.all and not args.season:
        parser.error("choose --all or at least one --season")
    db = SessionLocal()
    try:
        seasons = set(args.season) if args.season else None
        leagues = set(args.league) if args.league else None
        if args.apply:
            report = materialize_estimates(db, leagues=leagues, seasons=seasons)
            db.commit()
        else:
            report = {"status": "dry_run", "hint": "pass --apply to persist"}
        query = db.query(TeamStats).filter(TeamStats.matches_played > 0)
        if seasons:
            query = query.filter(TeamStats.season.in_(sorted(seasons)))
        if leagues:
            query = query.filter(TeamStats.league.in_(sorted(leagues)))
        rows = query.all()
        native = sum(1 for row in rows if native_xg_rates(row)[0])
        estimate_ids = {
            item[0] for item in db.query(TeamXgEstimate.team_stats_id).filter(
                TeamXgEstimate.model_version == MODEL_VERSION,
                TeamXgEstimate.team_stats_id.in_([row.id for row in rows] or [-1]),
            ).all()
        }
        usable = native + sum(1 for row in rows if row.id in estimate_ids and not native_xg_rates(row)[0])
        report.update({
            "model_version": MODEL_VERSION,
            "rows": len(rows), "native_rows": native, "estimated_rows": len(estimate_ids),
            "usable_rows": usable,
            "coverage_pct": round(100 * usable / len(rows), 2) if rows else 0.0,
        })
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
