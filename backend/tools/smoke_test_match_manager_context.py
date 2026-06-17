"""Smoke test for FotMob match manager context."""

from __future__ import annotations

import argparse
import re

from backend.models.database import SessionLocal, init_db
from backend.services.fotmob_manager_profile_service import fetch_fotmob_manager_profile, parse_fotmob_manager_profile
from backend.services.scrape_job_service import ScrapeJobService, scrape_job_to_dict
from backend.services.scrape_planner_service import ScrapePlannerService
from backend.tools.scrape_job_worker import run_job


def run_direct(fotmob_match_url: str | None, manager_profile_url: str | None) -> dict:
    fotmob_match_id = _extract_fotmob_match_id(fotmob_match_url or "")
    profile_success = False
    warnings = []
    profiles = 0
    if manager_profile_url:
        manager_id = _extract_manager_id(manager_profile_url)
        try:
            raw = fetch_fotmob_manager_profile(manager_id or "direct", manager_profile_url)
            parsed = parse_fotmob_manager_profile(raw)
            profile_success = bool(parsed.get("manager_name") or parsed.get("fotmob_manager_id"))
            profiles = 1 if profile_success else 0
        except Exception as exc:
            warnings.append(str(exc))
    return {
        "mode": "direct_url_dry_run",
        "match_id": None,
        "fotmob_match_id": fotmob_match_id,
        "job_id": None,
        "status_before": "DRY_RUN",
        "status_after": "DRY_RUN",
        "lineup_used_cache": False,
        "managers_found": 1 if manager_profile_url else 0,
        "manager_assignments_upserted": 0,
        "manager_profiles_inserted": 0,
        "manager_profiles_updated": 0,
        "managers_with_profile_id": 1 if manager_profile_url else 0,
        "profile_fetch_success": profile_success,
        "warnings": warnings,
        "result": "PASS" if profile_success else "WARN",
    }


def run_local(match_id: int, mode: str, execute_via_worker: bool) -> dict:
    init_db()
    db = SessionLocal()
    try:
        plan = ScrapePlannerService(db).build_match_manager_context_plan(match_id)
        service = ScrapeJobService(db)
        job = service.create_scrape_job(
            "MATCH_MANAGER_CONTEXT", "match", match_id, mode, {"plan": plan}, total_items=plan.get("estimated_items", 0)
        )
        before = scrape_job_to_dict(job)
        if execute_via_worker:
            run_job(job.id, worker_id="manager-context-smoke")
            db.expire_all()
        after = scrape_job_to_dict(service.get_scrape_job(job.id))
        result = after.get("result_json") or {}
        item = _manager_item(result)
        return {
            "mode": mode,
            "match_id": str(match_id),
            "fotmob_match_id": plan.get("fotmob_match_id") or item.get("fotmob_match_id"),
            "job_id": job.id,
            "status_before": before["status"],
            "status_after": after["status"],
            "lineup_used_cache": any((x.get("action") == "scrape_lineup" and x.get("used_cache")) for x in result.get("items", [])),
            "managers_found": result.get("managers_found") or item.get("managers_found", 0),
            "manager_assignments_upserted": result.get("manager_assignments_upserted") or item.get("manager_assignments_upserted", 0),
            "manager_profiles_inserted": result.get("manager_profiles_inserted") or item.get("manager_profiles_inserted", 0),
            "manager_profiles_updated": result.get("manager_profiles_updated") or item.get("manager_profiles_updated", 0),
            "managers_with_profile_id": result.get("managers_with_profile_id") or item.get("managers_with_profile_id", 0),
            "profile_fetch_success": item.get("profile_fetch_success"),
            "warnings": result.get("warnings") or item.get("warnings", []),
            "result": "PASS" if after["status"] == "SUCCESS" else ("WARN" if after["status"] == "PARTIAL_SUCCESS" else "FAIL"),
        }
    finally:
        db.close()


def _manager_item(result: dict) -> dict:
    for item in result.get("items") or []:
        if item.get("action") == "scrape_manager_context":
            return item
    return result


def _extract_fotmob_match_id(url: str) -> str | None:
    match = re.search(r"#(\d+)", url or "")
    return match.group(1) if match else None


def _extract_manager_id(url: str) -> str | None:
    match = re.search(r"/players/(\d+)", url or "")
    return match.group(1) if match else None


def _print(data: dict) -> None:
    print("Manager context smoke:")
    for key in (
        "match_id", "fotmob_match_id", "job_id", "status_before", "status_after", "lineup_used_cache",
        "managers_found", "manager_assignments_upserted", "manager_profiles_inserted",
        "manager_profiles_updated", "managers_with_profile_id", "profile_fetch_success", "warnings", "result",
    ):
        print(f"- {key}: {data.get(key)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke test FotMob match manager context")
    parser.add_argument("--fotmob-match-url")
    parser.add_argument("--manager-profile-url")
    parser.add_argument("--match-id", type=int)
    parser.add_argument("--mode", default="missing_only", choices=["missing_only", "force_refresh", "dry_run"])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--execute-via-worker", action="store_true")
    args = parser.parse_args()
    if args.fotmob_match_url or args.manager_profile_url:
        data = run_direct(args.fotmob_match_url, args.manager_profile_url)
    elif args.match_id:
        data = run_local(args.match_id, args.mode, args.execute_via_worker)
    else:
        raise SystemExit("--fotmob-match-url/--manager-profile-url or --match-id is required")
    _print(data)


if __name__ == "__main__":
    main()
