"""Smoke test for FotMob FIFA men's ranking scrape job."""

from __future__ import annotations

import argparse

from backend.models.database import SessionLocal, init_db
from backend.services.scrape_job_service import ScrapeJobService, scrape_job_to_dict
from backend.services.fifa_ranking_service import scrape_fifa_ranking_men
from backend.tools.scrape_job_worker import run_job


def run_smoke(
    *,
    source: str = "fotmob",
    ranking_type: str = "men",
    mode: str = "missing_only",
    execute_via_worker: bool = False,
) -> dict:
    init_db()
    db = SessionLocal()
    try:
        if source != "fotmob" or ranking_type != "men":
            raise ValueError("only FotMob men's FIFA ranking is supported")
        service = ScrapeJobService(db)
        job = service.create_scrape_job(
            "FIFA_RANKING",
            "all",
            "men",
            mode,
            {"source": source, "ranking_type": ranking_type},
            total_items=1,
        )
        before = scrape_job_to_dict(job)
        if execute_via_worker:
            run_job(job.id, worker_id="fifa-ranking-smoke")
            db.expire_all()
        after_job = service.get_scrape_job(job.id)
        after = scrape_job_to_dict(after_job)
        result = after.get("result_json") or {}
        return {
            "source": source,
            "ranking_type": ranking_type,
            "job_id": job.id,
            "status_before": before["status"],
            "status_after": after["status"],
            "provider_fetch_attempted": result.get("provider_fetch_attempted"),
            "provider_fetch_success": result.get("provider_fetch_success"),
            "used_cache": result.get("used_cache"),
            "snapshot_id": result.get("snapshot_id"),
            "ranking_date": result.get("ranking_date"),
            "rows_inserted": result.get("rows_inserted", 0),
            "rows_updated": result.get("rows_updated", 0),
            "total_rows": result.get("total_rows", 0),
            "mapped_count": result.get("mapped_count", 0),
            "unmapped_count": result.get("unmapped_count", 0),
            "candidate_count": result.get("candidate_count", 0),
            "ambiguous_count": result.get("ambiguous_count", 0),
            "result": _result_label(after["status"], result),
        }
    finally:
        db.close()


def run_dry_run(*, source: str = "fotmob", ranking_type: str = "men", mode: str = "dry_run") -> dict:
    init_db()
    db = SessionLocal()
    try:
        result = scrape_fifa_ranking_men(db, mode=mode, dry_run=True)
        return {
            "source": source,
            "ranking_type": ranking_type,
            "job_id": None,
            "status_before": "DRY_RUN",
            "status_after": result.get("status"),
            "provider_fetch_attempted": result.get("provider_fetch_attempted"),
            "provider_fetch_success": result.get("provider_fetch_success"),
            "used_cache": result.get("used_cache"),
            "snapshot_id": result.get("snapshot_id"),
            "ranking_date": result.get("ranking_date"),
            "rows_inserted": result.get("rows_inserted", 0),
            "rows_updated": result.get("rows_updated", 0),
            "total_rows": result.get("total_rows", 0),
            "mapped_count": result.get("mapped_count", 0),
            "unmapped_count": result.get("unmapped_count", 0),
            "candidate_count": result.get("candidate_count", 0),
            "ambiguous_count": result.get("ambiguous_count", 0),
            "result": "PASS" if result.get("total_rows", 0) > 0 else "FAIL",
        }
    finally:
        db.close()


def _result_label(status: str, result: dict) -> str:
    if status == "SUCCESS" and int(result.get("total_rows") or 0) > 0:
        return "PASS"
    if status == "PARTIAL_SUCCESS" or int(result.get("unmapped_count") or 0) > 0:
        return "WARN"
    return "FAIL"


def _print_result(data: dict) -> None:
    print("FIFA ranking smoke:")
    for key in (
        "source",
        "ranking_type",
        "job_id",
        "status_before",
        "status_after",
        "provider_fetch_attempted",
        "provider_fetch_success",
        "used_cache",
        "snapshot_id",
        "ranking_date",
        "rows_inserted",
        "rows_updated",
        "total_rows",
        "mapped_count",
        "unmapped_count",
        "candidate_count",
        "ambiguous_count",
        "result",
    ):
        print(f"- {key}: {data.get(key)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke test FotMob FIFA men's ranking scraper")
    parser.add_argument("--source", default="fotmob")
    parser.add_argument("--ranking-type", default="men")
    parser.add_argument("--mode", default="missing_only", choices=["missing_only", "force_refresh", "dry_run"])
    parser.add_argument("--execute-via-worker", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.dry_run or args.mode == "dry_run":
        data = run_dry_run(source=args.source, ranking_type=args.ranking_type, mode=args.mode)
    else:
        data = run_smoke(
            source=args.source,
            ranking_type=args.ranking_type,
            mode=args.mode,
            execute_via_worker=args.execute_via_worker,
        )
    _print_result(data)


if __name__ == "__main__":
    main()
