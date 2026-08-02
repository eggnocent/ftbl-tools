"""Backfill and materialize the prerequisite baselines for Python-only replay.

Targets are deliberately older than the replay seasons:
  replay 2025       -> baseline 2024
  replay 2025-2026  -> baseline 2024-2025
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from backend.core.prediction.prior_xg_resolver import MODEL_VERSION, materialize_estimates, native_xg_rates
from backend.models.database import Match, SessionLocal, TeamStats, TeamXgEstimate, init_db
from backend.services.prior_season_sofascore_backfill import domestic_sofascore_leagues
from backend.tools.backfill_prior_season_sofascore import run as run_sofascore_backfill


TARGETS = {"2025": "2024", "2025-2026": "2024-2025"}


def _replay_leagues(db: Any, replay_season: str) -> list[str]:
    available = set(domestic_sofascore_leagues())
    rows = db.query(Match.league).filter(Match.season == replay_season).distinct().all()
    return sorted({league for (league,) in rows if league in available})


def _coverage(db: Any, target_season: str, leagues: list[str]) -> dict[str, Any]:
    rows = db.query(TeamStats).filter(
        TeamStats.season == target_season, TeamStats.league.in_(leagues), TeamStats.matches_played > 0,
    ).all()
    estimate_ids = {
        row_id for (row_id,) in db.query(TeamXgEstimate.team_stats_id).filter(
            TeamXgEstimate.model_version == MODEL_VERSION,
            TeamXgEstimate.team_stats_id.in_([row.id for row in rows] or [-1]),
        ).all()
    }
    native = sum(bool(native_xg_rates(row)[0]) for row in rows)
    estimated = sum(row.id in estimate_ids and not native_xg_rates(row)[0] for row in rows)
    return {
        "team_rows": len(rows), "native_xg_rows": native, "estimated_xg_rows": estimated,
        "usable_xg_rows": native + estimated,
        "usable_xg_coverage": round((native + estimated) / len(rows), 4) if rows else 0.0,
    }


def run(*, apply: bool, include_match_xg: bool = True) -> dict[str, Any]:
    init_db()
    db = SessionLocal()
    try:
        output: dict[str, Any] = {"apply": apply, "targets": {}}
        for replay_season, target_season in TARGETS.items():
            leagues = _replay_leagues(db, replay_season)
            if apply:
                backfill = run_sofascore_backfill(
                    leagues=leagues, apply=True, resume=True,
                    include_match_xg=include_match_xg, target_season=target_season,
                )
                # The backfill owns a separate SQLAlchemy session.  Discard any
                # cached rows before materialising/reading coverage in this one.
                db.expire_all()
                materialized = materialize_estimates(db, leagues=set(leagues), seasons={target_season})
                db.commit()
            else:
                backfill = run_sofascore_backfill(
                    leagues=leagues, apply=False, resume=True,
                    include_match_xg=include_match_xg, target_season=target_season,
                )
                materialized = {"status": "dry_run"}
            output["targets"][target_season] = {
                "replay_season": replay_season, "leagues": leagues,
                "backfill": backfill, "estimate_materialization": materialized,
                "coverage": _coverage(db, target_season, leagues),
            }
        return output
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--skip-match-xg", action="store_true",
        help="phase 1: ingest fixture/team stats, then use non-goal estimates for missing native xG",
    )
    parser.add_argument("--output-json", type=Path)
    args = parser.parse_args()
    result = run(apply=args.apply, include_match_xg=not args.skip_match_xg)
    payload = json.dumps(result, indent=2, ensure_ascii=False, default=str)
    print(payload)
    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(payload + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
