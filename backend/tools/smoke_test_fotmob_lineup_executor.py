"""Smoke test FotMob lineup job execution for one match."""

from __future__ import annotations

import argparse

from sqlalchemy import func

from backend.models.database import (
    FotMobMatchLineupPlayer,
    ScrapeJob,
    SessionLocal,
    init_db,
)
from backend.services.fotmob_lineup_service import duplicate_lineup_players
from backend.services.scrape_job_service import ScrapeJobService, scrape_job_to_dict
from backend.services.scrape_planner_service import ScrapePlannerService
from backend.tools.scrape_job_worker import run_job


def run_smoke(match_id: int, mode: str = "force_refresh", execute_via_worker: bool = False) -> dict:
    init_db()
    db = SessionLocal()
    try:
        planner = ScrapePlannerService(db)
        plan = planner.build_match_lineup_plan(match_id)
        if plan.get("status") != "READY":
            return {
                "status": plan.get("status"),
                "match_id": str(match_id),
                "fotmob_match_id": plan.get("fotmob_match_id"),
                "missing": plan.get("missing", []),
                "candidates": plan.get("candidates", []),
                "result": "FAIL",
            }
        service = ScrapeJobService(db)
        job = service.create_scrape_job(
            "MATCH_LINEUP",
            "match",
            match_id,
            mode,
            {"plan": plan},
            total_items=plan.get("estimated_items", 1),
        )
        status_before = job.status
        if execute_via_worker:
            run_job(job.id, worker_id="fotmob-lineup-smoke")
        db.expire_all()
        stored = service.get_scrape_job(job.id)
        payload = scrape_job_to_dict(stored)
        result_json = payload.get("result_json") or {}
        duplicates = duplicate_lineup_players(db, match_id)
        result = "PASS"
        if payload.get("status") not in {"SUCCESS", "PARTIAL_SUCCESS"}:
            result = "FAIL"
        elif payload.get("status") == "PARTIAL_SUCCESS" or duplicates:
            result = "WARN"
        return {
            "status": payload.get("status"),
            "match_id": str(match_id),
            "fotmob_match_id": plan.get("fotmob_match_id"),
            "job_id": job.id,
            "status_before": status_before,
            "status_after": payload.get("status"),
            "duplicate_lineup_players": duplicates,
            "lineup_player_rows_total": _player_count(db, match_id),
            "result": result,
            **result_json,
        }
    finally:
        db.close()


def _player_count(db, match_id: int) -> int:
    return int(db.query(func.count(FotMobMatchLineupPlayer.id)).filter(
        FotMobMatchLineupPlayer.match_id == str(match_id)
    ).scalar() or 0)


def _print_report(data: dict) -> None:
    print("Smoke FotMob lineup:")
    print(f"- match_id: {data.get('match_id')}")
    print(f"- fotmob_match_id: {data.get('fotmob_match_id')}")
    if data.get("status") == "MATCH_PROVIDER_MAPPING_REQUIRED":
        print("MATCH_PROVIDER_MAPPING_REQUIRED")
        print(f"missing: {', '.join(data.get('missing') or [])}")
        print(f"- result: {data.get('result')}")
        return
    print(f"- job_id: {data.get('job_id')}")
    print(f"- status_before: {data.get('status_before')}")
    print(f"- status_after: {data.get('status_after')}")
    print(f"- provider_fetch_attempted: {data.get('provider_fetch_attempted')}")
    print(f"- provider_fetch_success: {data.get('provider_fetch_success')}")
    print(f"- used_cache: {data.get('used_cache')}")
    print(f"- raw_rows_inserted: {data.get('raw_rows_inserted')}")
    print(f"- raw_rows_updated: {data.get('raw_rows_updated')}")
    print(f"- lineup_team_rows_inserted: {data.get('lineup_team_rows_inserted')}")
    print(f"- lineup_team_rows_updated: {data.get('lineup_team_rows_updated')}")
    print(f"- lineup_player_rows_inserted: {data.get('lineup_player_rows_inserted')}")
    print(f"- lineup_player_rows_updated: {data.get('lineup_player_rows_updated')}")
    print(f"- players_found: {data.get('players_found')}")
    print(f"- starters_found: {data.get('starters_found')}")
    print(f"- substitutes_found: {data.get('substitutes_found')}")
    print(f"- duplicate_lineup_players: {data.get('duplicate_lineup_players')}")
    print(f"- result: {data.get('result')}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke test FotMob lineup scrape job")
    parser.add_argument("--match-id", type=int, required=True)
    parser.add_argument("--mode", choices=("missing_only", "force_refresh", "failed_only"), default="force_refresh")
    parser.add_argument("--execute-via-worker", action="store_true")
    args = parser.parse_args()
    _print_report(run_smoke(args.match_id, args.mode, args.execute_via_worker))


if __name__ == "__main__":
    main()
