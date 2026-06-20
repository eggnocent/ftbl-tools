"""
Phase 6 — Forward eval outcome ingestor.

Reads finished matches that have frozen snapshots and writes result to
graph_forward_eval_results table.

NEVER touches feature_snapshot_json or any snapshot row.
NEVER writes to Prediction, AccuracyLog, or Match tables.
production_write=False always.

Usage:
    venv/bin/python -m backend.tools.update_forward_eval_results \\
      --scope frozen-pending \\
      --output-json /tmp/forward_eval_results_update.json
"""
from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_RESULT_SOURCE_DB = "espn_db"


def _result_key(home_score: int, away_score: int) -> str:
    if home_score > away_score:
        return "home_win"
    if away_score > home_score:
        return "away_win"
    return "draw"


def _ingest_match_result(db, match_id: int) -> dict:
    """Ingest result for one match. Writes to graph_forward_eval_results only."""
    from backend.models.database import Match, GraphForwardEvalResult

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {"match_id": match_id, "status": "MATCH_NOT_FOUND"}

    is_finished = (
        match.status in ("finished", "complete", "final")
        and match.home_score is not None
        and match.away_score is not None
    )
    if not is_finished:
        return {"match_id": match_id, "fixture": f"{match.home_team} vs {match.away_team}",
                "status": "NOT_YET_FINISHED"}

    home_score  = int(match.home_score)
    away_score  = int(match.away_score)
    result_1x2  = _result_key(home_score, away_score)
    total_goals = home_score + away_score
    btts        = (home_score > 0 and away_score > 0)

    existing = db.query(GraphForwardEvalResult).filter(
        GraphForwardEvalResult.match_id == match_id).first()

    now = datetime.now(timezone.utc)
    if existing is None:
        row = GraphForwardEvalResult(
            match_id     = match_id,
            home_score   = home_score,
            away_score   = away_score,
            result_1x2   = result_1x2,
            total_goals  = total_goals,
            btts_result  = btts,
            finished_at  = match.match_date,
            result_source = _RESULT_SOURCE_DB,
            updated_at   = now,
        )
        db.add(row)
        db.commit()
        status = "INGESTED"
    else:
        # Update if scores changed
        if (existing.home_score != home_score or existing.away_score != away_score):
            existing.home_score   = home_score
            existing.away_score   = away_score
            existing.result_1x2   = result_1x2
            existing.total_goals  = total_goals
            existing.btts_result  = btts
            existing.result_source = _RESULT_SOURCE_DB
            existing.updated_at   = now
            db.commit()
            status = "UPDATED"
        else:
            status = "ALREADY_INGESTED"

    return {
        "match_id":    match_id,
        "fixture":     f"{match.home_team} vs {match.away_team}",
        "status":      status,
        "result_1x2":  result_1x2,
        "home_score":  home_score,
        "away_score":  away_score,
        "total_goals": total_goals,
        "btts":        btts,
        "result_source": _RESULT_SOURCE_DB,
        "production_write": False,
        "feature_snapshot_touched": False,
    }


def _frozen_pending_match_ids(db) -> list[int]:
    """Match IDs with at least one snapshot but no result yet ingested."""
    from backend.models.database import (GraphForwardEvalSnapshot,
                                          GraphForwardEvalResult)
    from sqlalchemy import not_, exists
    rows = (db.query(GraphForwardEvalSnapshot.match_id)
              .filter(not_(
                  exists().where(
                      GraphForwardEvalResult.match_id == GraphForwardEvalSnapshot.match_id)
              ))
              .distinct()
              .all())
    return [r[0] for r in rows]


def run(match_ids: list[int] | None = None,
        scope: str = "frozen-pending",
        output_json: str | None = None) -> dict:
    from backend.models.database import SessionLocal

    db = SessionLocal()
    results: list[dict] = []
    try:
        if match_ids:
            ids = match_ids
        elif scope == "frozen-pending":
            ids = _frozen_pending_match_ids(db)
        else:
            ids = _frozen_pending_match_ids(db)

        logger.info(f"[UpdateForwardEvalResults] {len(ids)} match(es) to check")
        for mid in ids:
            r = _ingest_match_result(db, mid)
            results.append(r)
            logger.info(f"  [{r['status']}] {r.get('fixture', mid)}")
    finally:
        db.close()

    ingested       = sum(1 for r in results if r.get("status") == "INGESTED")
    updated        = sum(1 for r in results if r.get("status") == "UPDATED")
    already_done   = sum(1 for r in results if r.get("status") == "ALREADY_INGESTED")
    pending        = sum(1 for r in results if r.get("status") == "NOT_YET_FINISHED")

    summary = {
        "checked":              len(results),
        "ingested":             ingested,
        "updated":              updated,
        "already_ingested":     already_done,
        "still_pending":        pending,
        "production_write":     False,
        "feature_snapshot_touched": False,
    }

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": summary,
        "results": results,
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[UpdateForwardEvalResults] Written to {output_json}")

    return report


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Ingest match results for forward eval (Phase 6)")
    grp = ap.add_mutually_exclusive_group()
    grp.add_argument("--match-ids", help="Comma-separated match IDs")
    grp.add_argument("--scope", default="frozen-pending",
                     choices=["frozen-pending"])
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    ids = ([int(x.strip()) for x in args.match_ids.split(",")]
           if args.match_ids else None)

    report = run(match_ids=ids, scope=args.scope, output_json=args.output_json)
    if not args.quiet:
        s = report["summary"]
        print(f"\nForward Eval Results — {report['generated_at'][:19]}")
        print(f"  Checked: {s['checked']}  Ingested: {s['ingested']}  "
              f"Updated: {s['updated']}  Pending: {s['still_pending']}")


if __name__ == "__main__":
    main()
