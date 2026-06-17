"""Small end-to-end smoke test for dashboard scrape jobs.

This command intentionally runs one explicit scope only. It does not fan out to
all continents, all international competitions, or all leagues.
"""

from __future__ import annotations

import argparse

from sqlalchemy import func

from backend.models.database import (
    SessionLocal,
    WhoScoredTeamStatsCanonical,
    WhoScoredTeamStatsRaw,
    init_db,
)
from backend.services.scrape_job_service import ScrapeJobService, scrape_job_to_dict
from backend.services.scrape_planner_service import ScrapePlannerService
from backend.tools.scrape_job_worker import run_job


def _stats_counts(db, stage_id: str | None = None) -> dict[str, object]:
    raw_q = db.query(WhoScoredTeamStatsRaw)
    canonical_q = db.query(WhoScoredTeamStatsCanonical)
    if stage_id:
        raw_q = raw_q.filter(WhoScoredTeamStatsRaw.stage_id == str(stage_id))
        canonical_q = canonical_q.filter(WhoScoredTeamStatsCanonical.stage_id == str(stage_id))
    return {
        "raw": raw_q.count(),
        "canonical": canonical_q.count(),
        "raw_max_scraped_at": raw_q.with_entities(func.max(WhoScoredTeamStatsRaw.scraped_at)).scalar(),
        "canonical_max_updated_at": canonical_q.with_entities(func.max(WhoScoredTeamStatsCanonical.updated_at)).scalar(),
    }


def _duplicate_audit(db) -> dict[str, int]:
    canonical_dupes = db.query(
        WhoScoredTeamStatsCanonical.provider,
        WhoScoredTeamStatsCanonical.league_key_internal,
        WhoScoredTeamStatsCanonical.season_id,
        WhoScoredTeamStatsCanonical.stage_id,
        WhoScoredTeamStatsCanonical.scope,
        WhoScoredTeamStatsCanonical.team_id,
        func.count(WhoScoredTeamStatsCanonical.id).label("n"),
    ).group_by(
        WhoScoredTeamStatsCanonical.provider,
        WhoScoredTeamStatsCanonical.league_key_internal,
        WhoScoredTeamStatsCanonical.season_id,
        WhoScoredTeamStatsCanonical.stage_id,
        WhoScoredTeamStatsCanonical.scope,
        WhoScoredTeamStatsCanonical.team_id,
    ).having(func.count(WhoScoredTeamStatsCanonical.id) > 1).count()

    raw_dupes = db.query(
        WhoScoredTeamStatsRaw.provider,
        WhoScoredTeamStatsRaw.cache_key,
        WhoScoredTeamStatsRaw.team_id,
        WhoScoredTeamStatsRaw.rate_mode,
        WhoScoredTeamStatsRaw.raw_field_name,
        func.count(WhoScoredTeamStatsRaw.id).label("n"),
    ).group_by(
        WhoScoredTeamStatsRaw.provider,
        WhoScoredTeamStatsRaw.cache_key,
        WhoScoredTeamStatsRaw.team_id,
        WhoScoredTeamStatsRaw.rate_mode,
        WhoScoredTeamStatsRaw.raw_field_name,
    ).having(func.count(WhoScoredTeamStatsRaw.id) > 1).count()

    return {
        "duplicate_canonical_keys": int(canonical_dupes or 0),
        "duplicate_raw_native_keys": int(raw_dupes or 0),
    }


def run_smoke(
    scope_type: str,
    scope_key: str | None,
    mode: str,
    *,
    execute: bool,
    execute_via_worker: bool = False,
    limit_items: int | None = None,
) -> dict:
    init_db()
    db = SessionLocal()
    try:
        stage_id = str(scope_key) if scope_type == "competition" and str(scope_key or "").isdigit() else None
        before = _stats_counts(db, stage_id)
        planner = ScrapePlannerService(db)
        plan = planner.build_team_stats_scope_plan(scope_type, scope_key, mode)
        if limit_items is not None and plan.get("steps") is not None:
            plan["steps"] = plan["steps"][:max(0, int(limit_items))]
            plan["estimated_items"] = len(plan["steps"])
        dry_run_status = "DRY_RUN" if plan.get("status") == "READY" else plan.get("status")

        job_id = None
        claimed_by = None
        status_before = None
        status_after = None
        job_payload = {
            "total_items": plan.get("estimated_items", 0),
            "processed_items": 0,
            "success_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
        }

        if execute and plan.get("status") == "READY":
            service = ScrapeJobService(db)
            job = service.create_scrape_job(
                "TEAM_STATS_SCOPE",
                scope_type,
                scope_key,
                mode,
                {"plan": plan},
                total_items=plan.get("estimated_items", 0),
            )
            job_id = job.id
            status_before = job.status
            if execute_via_worker:
                claimed_by = "smoke-worker"
                run_job(job.id, worker_id="smoke-worker")
            else:
                from backend.services.scrape_executor_service import execute_scrape_job

                execute_scrape_job(job.id)
            db.expire_all()
            job = service.get_scrape_job(job.id)
            status_after = job.status if job else None
            if job:
                job_payload = scrape_job_to_dict(job)

        after = _stats_counts(db, stage_id)
        dupes = _duplicate_audit(db)
        summary = job_payload.get("result_json") or {}
        result = "PASS"
        reason = "OK"
        if plan.get("status") != "READY":
            result = "FAIL"
            reason = f"plan status {plan.get('status')}"
        elif execute and status_after not in {"SUCCESS", "PARTIAL_SUCCESS"}:
            result = "FAIL"
            reason = f"job status {status_after}"
        elif execute and job_payload["failed_count"]:
            result = "WARN"
            reason = "job has failed items"
        elif execute and mode == "force_refresh":
            raw_proof = int(summary.get("raw_rows_inserted") or 0) + int(summary.get("raw_rows_updated") or 0)
            canonical_proof = (
                int(summary.get("canonical_rows_inserted") or 0)
                + int(summary.get("canonical_rows_updated") or 0)
            )
            if not summary.get("provider_fetch_attempted") or not summary.get("provider_fetch_success"):
                result = "FAIL"
                reason = "provider fetch was not successful"
            elif raw_proof <= 0 and canonical_proof > 0:
                result = "WARN"
                reason = "canonical write proof exists but raw write proof missing"
            elif raw_proof <= 0:
                result = "FAIL"
                reason = "raw write proof missing"
            elif canonical_proof <= 0:
                result = "WARN"
                reason = "raw write proof exists but canonical write proof missing"
        elif execute and summary.get("used_cache"):
            result = "PASS"
            reason = "cache-hit idempotency smoke"
        elif execute and after["canonical"] == before["canonical"] and not job_payload["skipped_count"]:
            result = "WARN"
            reason = "no canonical count change and no skipped items"

        return {
            "dry_run_status": dry_run_status,
            "created_job_id": job_id,
            "job_id": job_id,
            "claimed_by": claimed_by,
            "job_status_before": status_before,
            "job_status_after": status_after,
            "status_before": status_before,
            "status_after": status_after,
            **job_payload,
            "db_before": before,
            "db_after": after,
            **dupes,
            "result": result,
            "reason": reason,
            "worker_mode": "worker" if execute_via_worker else ("direct" if execute else "none"),
            "plan": plan,
            **summary,
        }
    finally:
        db.close()


def _print_report(data: dict) -> None:
    print("Smoke test:")
    print(f"- worker_mode: {data.get('worker_mode')}")
    print(f"- dry_run_status: {data.get('dry_run_status')}")
    print(f"- job_id: {data.get('job_id')}")
    print(f"- claimed_by: {data.get('claimed_by')}")
    print(f"- created_job_id: {data.get('created_job_id')}")
    print(f"- job_status_before: {data.get('job_status_before')}")
    print(f"- job_status_after: {data.get('job_status_after')}")
    print(f"- total_items: {data.get('total_items')}")
    print(f"- processed_items: {data.get('processed_items')}")
    print(f"- success_count: {data.get('success_count')}")
    print(f"- failed_count: {data.get('failed_count')}")
    print(f"- skipped_count: {data.get('skipped_count')}")
    print(f"- provider_fetch_attempted: {data.get('provider_fetch_attempted')}")
    print(f"- provider_fetch_success: {data.get('provider_fetch_success')}")
    print(f"- used_cache: {data.get('used_cache')}")
    print(f"- raw_rows_inserted: {data.get('raw_rows_inserted')}")
    print(f"- raw_rows_updated: {data.get('raw_rows_updated')}")
    print(f"- canonical_rows_inserted: {data.get('canonical_rows_inserted')}")
    print(f"- canonical_rows_updated: {data.get('canonical_rows_updated')}")
    print(f"- raw_max_scraped_at_before: {data.get('raw_max_scraped_at_before')}")
    print(f"- raw_max_scraped_at_after: {data.get('raw_max_scraped_at_after')}")
    print(f"- canonical_max_updated_at_before: {data.get('canonical_max_updated_at_before')}")
    print(f"- canonical_max_updated_at_after: {data.get('canonical_max_updated_at_after')}")
    print("")
    print("DB before:")
    print(f"- whoscored_team_stats_raw: {data['db_before']['raw']}")
    print(f"- whoscored_team_stats_canonical: {data['db_before']['canonical']}")
    print(f"- raw_max_scraped_at: {data['db_before'].get('raw_max_scraped_at')}")
    print(f"- canonical_max_updated_at: {data['db_before'].get('canonical_max_updated_at')}")
    print("")
    print("DB after:")
    print(f"- whoscored_team_stats_raw: {data['db_after']['raw']}")
    print(f"- whoscored_team_stats_canonical: {data['db_after']['canonical']}")
    print(f"- raw_max_scraped_at: {data['db_after'].get('raw_max_scraped_at')}")
    print(f"- canonical_max_updated_at: {data['db_after'].get('canonical_max_updated_at')}")
    print("")
    print("DB audit:")
    print(f"- duplicate_canonical_keys: {data.get('duplicate_canonical_keys')}")
    print(f"- duplicate_raw_native_keys: {data.get('duplicate_raw_native_keys')}")
    print("")
    print("Result:")
    print(f"- {data.get('result')}")
    print(f"- reason: {data.get('reason')}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke test dashboard scrape job executor")
    parser.add_argument("--scope-type", required=True, choices=["competition", "continent", "international", "team", "all"])
    parser.add_argument("--scope-key")
    parser.add_argument("--mode", default="missing_only", choices=["missing_only", "failed_only", "force_refresh", "dry_run"])
    parser.add_argument("--limit-items", type=int)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--execute-via-worker", action="store_true")
    args = parser.parse_args()

    data = run_smoke(
        args.scope_type,
        args.scope_key,
        args.mode,
        execute=bool((args.execute or args.execute_via_worker) and not args.dry_run),
        execute_via_worker=bool(args.execute_via_worker),
        limit_items=args.limit_items,
    )
    _print_report(data)


if __name__ == "__main__":
    main()
