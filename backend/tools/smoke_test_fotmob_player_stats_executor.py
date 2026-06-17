"""Smoke test FotMob player-stats job execution for one match."""

from __future__ import annotations

import argparse

from sqlalchemy import func

from backend.models.database import FotMobMatchPlayerStats, SessionLocal, init_db
from backend.services.fotmob_player_stats_service import duplicate_player_stats
from backend.services.scrape_job_service import ScrapeJobService, scrape_job_to_dict
from backend.services.scrape_planner_service import ScrapePlannerService
from backend.tools.scrape_job_worker import run_job


def run_smoke(
    match_id: int,
    mode: str = "force_refresh",
    execute_via_worker: bool = False,
    execute_all_data_via_worker: bool = False,
) -> dict:
    init_db()
    db = SessionLocal()
    try:
        planner = ScrapePlannerService(db)
        if execute_all_data_via_worker:
            plan = planner.build_match_all_data_plan(match_id)
            job_type = "MATCH_ALL_DATA"
        else:
            plan = planner.build_match_player_stats_plan(match_id)
            job_type = "MATCH_PLAYER_STATS"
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
            job_type,
            "match",
            match_id,
            mode,
            {"plan": plan},
            total_items=plan.get("estimated_items", len(plan.get("steps", []))),
        )
        status_before = job.status
        if execute_via_worker or execute_all_data_via_worker:
            run_job(job.id, worker_id="fotmob-player-stats-smoke")
        db.expire_all()
        stored = service.get_scrape_job(job.id)
        payload = scrape_job_to_dict(stored)
        result_json = payload.get("result_json") or {}
        duplicates = duplicate_player_stats(db, match_id)
        result = "PASS"
        if payload.get("status") not in {"SUCCESS", "PARTIAL_SUCCESS"}:
            result = "FAIL"
        elif duplicates:
            result = "WARN"
        elif payload.get("status") == "PARTIAL_SUCCESS" and _player_stats_not_implemented(result_json):
            result = "FAIL"
        return {
            "status": payload.get("status"),
            "match_id": str(match_id),
            "fotmob_match_id": _plan_fotmob_match_id(plan),
            "job_id": job.id,
            "status_before": status_before,
            "status_after": payload.get("status"),
            "duplicate_player_stats": duplicates,
            "player_stats_rows_total": _player_stats_count(db, match_id),
            "result": result,
            **result_json,
        }
    finally:
        db.close()


def _player_stats_count(db, match_id: int) -> int:
    return int(db.query(func.count(FotMobMatchPlayerStats.id)).filter(
        FotMobMatchPlayerStats.match_id == str(match_id)
    ).scalar() or 0)


def _plan_fotmob_match_id(plan: dict) -> str | None:
    if plan.get("fotmob_match_id"):
        return plan.get("fotmob_match_id")
    for step in plan.get("steps") or []:
        if step.get("fotmob_match_id"):
            return step.get("fotmob_match_id")
    return None


def _player_stats_not_implemented(result_json: dict) -> bool:
    for item in result_json.get("items") or []:
        if item.get("provider") == "fotmob" and item.get("action") == "scrape_player_stats":
            return item.get("status") == "SKIPPED_NOT_IMPLEMENTED"
    return False


def _print_report(data: dict) -> None:
    print("Smoke FotMob player stats:")
    print(f"- match_id: {data.get('match_id')}")
    print(f"- fotmob_match_id: {data.get('fotmob_match_id')}")
    if data.get("status") in {"TEAM_MAPPING_REQUIRED", "MATCH_PROVIDER_MAPPING_REQUIRED"}:
        print(data.get("status"))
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
    print(f"- player_stats_rows_inserted: {data.get('player_stats_rows_inserted')}")
    print(f"- player_stats_rows_updated: {data.get('player_stats_rows_updated')}")
    print(f"- players_found: {data.get('players_found')}")
    print(f"- players_with_rating: {data.get('players_with_rating')}")
    print(f"- players_with_minutes: {data.get('players_with_minutes')}")
    print(f"- players_without_lineup: {data.get('players_without_lineup')}")
    print(f"- duplicate_player_stats: {data.get('duplicate_player_stats')}")
    print(f"- result: {data.get('result')}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke test FotMob player stats scrape job")
    parser.add_argument("--match-id", type=int, required=True)
    parser.add_argument("--mode", choices=("missing_only", "force_refresh", "failed_only"), default="force_refresh")
    parser.add_argument("--execute-via-worker", action="store_true")
    parser.add_argument("--execute-all-data-via-worker", action="store_true")
    args = parser.parse_args()
    _print_report(run_smoke(
        args.match_id,
        args.mode,
        args.execute_via_worker,
        args.execute_all_data_via_worker,
    ))


if __name__ == "__main__":
    main()
