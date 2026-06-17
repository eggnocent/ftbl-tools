"""Smoke test for WhoScored match history context."""

from __future__ import annotations

import argparse
import re

from backend.models.database import SessionLocal, init_db
from backend.services.scrape_job_service import ScrapeJobService, scrape_job_to_dict
from backend.services.scrape_planner_service import ScrapePlannerService
from backend.services.whoscored_match_context_service import (
    fetch_whoscored_match_context,
    parse_previous_meetings,
    parse_recent_form,
    parse_venue_context,
    parse_whoscored_match_context,
)
from backend.tools.scrape_job_worker import run_job


def run_direct_url(whoscored_url: str) -> dict:
    match_id = _extract_id(whoscored_url)
    try:
        raw = fetch_whoscored_match_context(match_id or "direct", whoscored_url)
        parsed = parse_whoscored_match_context(raw)
        context = _dummy_context(match_id or "direct")
        recent = parse_recent_form(parsed, context)
        meetings = parse_previous_meetings(parsed, context)
        venue = parse_venue_context(parsed, context)
        success = True
        warnings = parsed.get("warnings") or []
    except Exception as exc:
        recent, meetings, venue, success, warnings = [], [], {}, False, [str(exc)]
    return {
        "mode": "direct_url_dry_run",
        "match_id": None,
        "whoscored_match_id": match_id,
        "job_id": None,
        "status_before": "DRY_RUN",
        "status_after": "DRY_RUN",
        "provider_fetch_attempted": True,
        "provider_fetch_success": success,
        "used_cache": False,
        "raw_rows_inserted": 0,
        "raw_rows_updated": 0,
        "home_recent_form_count": sum(1 for row in recent if row.get("context_side") == "home"),
        "away_recent_form_count": sum(1 for row in recent if row.get("context_side") == "away"),
        "previous_meetings_count": len(meetings),
        "venue_name": venue.get("venue_name"),
        "venue_country": venue.get("country"),
        "is_neutral": venue.get("is_neutral"),
        "warnings": warnings,
        "result": "PASS" if success and (recent or meetings or venue.get("venue_name")) else ("WARN" if success else "FAIL"),
    }


def run_local(match_id: int, mode: str, execute_via_worker: bool) -> dict:
    init_db()
    db = SessionLocal()
    try:
        plan = ScrapePlannerService(db).build_match_history_context_plan(match_id)
        service = ScrapeJobService(db)
        job = service.create_scrape_job(
            "MATCH_HISTORY_CONTEXT", "match", match_id, mode, {"plan": plan}, total_items=plan.get("estimated_items", 0)
        )
        before = scrape_job_to_dict(job)
        if execute_via_worker:
            run_job(job.id, worker_id="history-context-smoke")
            db.expire_all()
        after = scrape_job_to_dict(service.get_scrape_job(job.id))
        result = after.get("result_json") or {}
        item = (result.get("items") or [result])[0]
        return {
            "mode": mode,
            "match_id": str(match_id),
            "whoscored_match_id": plan.get("whoscored_match_id") or item.get("whoscored_match_id"),
            "job_id": job.id,
            "status_before": before["status"],
            "status_after": after["status"],
            "provider_fetch_attempted": result.get("provider_fetch_attempted") or item.get("provider_fetch_attempted"),
            "provider_fetch_success": result.get("provider_fetch_success") or item.get("provider_fetch_success"),
            "used_cache": result.get("used_cache") or item.get("used_cache"),
            "raw_rows_inserted": result.get("raw_rows_inserted") or item.get("raw_rows_inserted", 0),
            "raw_rows_updated": result.get("raw_rows_updated") or item.get("raw_rows_updated", 0),
            "home_recent_form_count": result.get("home_recent_form_count") or item.get("home_recent_form_count", 0),
            "away_recent_form_count": result.get("away_recent_form_count") or item.get("away_recent_form_count", 0),
            "previous_meetings_count": result.get("previous_meetings_count") or item.get("previous_meetings_count", 0),
            "venue_name": item.get("venue_name"),
            "venue_country": item.get("venue_country"),
            "is_neutral": item.get("is_neutral"),
            "result": "PASS" if after["status"] == "SUCCESS" else ("WARN" if after["status"] == "PARTIAL_SUCCESS" else "FAIL"),
        }
    finally:
        db.close()


def _dummy_context(match_id: str) -> dict:
    return {
        "match_id": str(match_id),
        "home": {"canonical_team_id": 1, "provider_team_id": None, "team_name": "Home", "country": None},
        "away": {"canonical_team_id": 2, "provider_team_id": None, "team_name": "Away", "country": None},
    }


def _extract_id(url: str) -> str | None:
    match = re.search(r"/matches/(\d+)/", url)
    return match.group(1) if match else None


def _print(data: dict) -> None:
    print("History context smoke:")
    for key in (
        "match_id", "whoscored_match_id", "job_id", "status_before", "status_after",
        "provider_fetch_attempted", "provider_fetch_success", "used_cache", "raw_rows_inserted",
        "raw_rows_updated", "home_recent_form_count", "away_recent_form_count",
        "previous_meetings_count", "venue_name", "venue_country", "is_neutral", "result",
    ):
        print(f"- {key}: {data.get(key)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke test WhoScored match history context")
    parser.add_argument("--whoscored-url")
    parser.add_argument("--match-id", type=int)
    parser.add_argument("--mode", default="missing_only", choices=["missing_only", "force_refresh", "dry_run"])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--execute-via-worker", action="store_true")
    args = parser.parse_args()
    if args.whoscored_url:
        data = run_direct_url(args.whoscored_url)
    elif args.match_id:
        data = run_local(args.match_id, args.mode, args.execute_via_worker)
    else:
        raise SystemExit("--whoscored-url or --match-id is required")
    _print(data)


if __name__ == "__main__":
    main()
