"""Worker runner for queued scrape jobs."""

from __future__ import annotations

import argparse
import socket
import time
import uuid

from backend.models.database import SessionLocal, init_db
from backend.services.scrape_executor_service import execute_scrape_job
from backend.services.scrape_job_service import ScrapeJobService, scrape_job_to_dict


def _worker_id(explicit: str | None = None) -> str:
    return explicit or f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"


def run_job(job_id: int, *, worker_id: str | None = None) -> dict:
    init_db()
    wid = _worker_id(worker_id)
    db = SessionLocal()
    try:
        service = ScrapeJobService(db)
        claimed = service.claim_job(job_id, wid)
        if not claimed:
            existing = service.get_scrape_job(job_id)
            if not existing:
                return {"status": "NOT_FOUND", "job_id": job_id, "worker_id": wid}
            return {
                "status": "NOT_RUNNABLE",
                "job_id": job_id,
                "worker_id": wid,
                "reason": f"job status is {existing.status}",
                "job": scrape_job_to_dict(existing),
            }
        service.update_heartbeat(claimed.id, wid)
    finally:
        db.close()

    result = execute_scrape_job(job_id)

    db = SessionLocal()
    try:
        job = ScrapeJobService(db).get_scrape_job(job_id)
        return {
            "status": result.get("status"),
            "job_id": job_id,
            "worker_id": wid,
            "job": scrape_job_to_dict(job) if job else None,
            "result": result,
        }
    finally:
        db.close()


def run_once(*, max_jobs: int = 1, worker_id: str | None = None) -> list[dict]:
    init_db()
    wid = _worker_id(worker_id)
    results: list[dict] = []
    for _ in range(max(1, int(max_jobs))):
        db = SessionLocal()
        try:
            service = ScrapeJobService(db)
            claimed = service.claim_next_queued_job(wid)
            if not claimed:
                break
            job_id = claimed.id
            service.update_heartbeat(job_id, wid)
        finally:
            db.close()
        result = execute_scrape_job(job_id)
        db = SessionLocal()
        try:
            job = ScrapeJobService(db).get_scrape_job(job_id)
            results.append({
                "status": result.get("status"),
                "job_id": job_id,
                "worker_id": wid,
                "job": scrape_job_to_dict(job) if job else None,
                "result": result,
            })
        finally:
            db.close()
    return results


def run_loop(*, poll_seconds: int = 10, max_jobs: int = 1, worker_id: str | None = None) -> None:
    wid = _worker_id(worker_id)
    while True:
        results = run_once(max_jobs=max_jobs, worker_id=wid)
        for item in results:
            _print_result(item)
        if not results:
            time.sleep(max(1, int(poll_seconds)))


def _print_result(item: dict) -> None:
    job = item.get("job") or {}
    print(
        "job_id={job_id} worker_id={worker_id} status={status} "
        "processed={processed}/{total} success={success} failed={failed} skipped={skipped}".format(
            job_id=item.get("job_id"),
            worker_id=item.get("worker_id"),
            status=job.get("status", item.get("status")),
            processed=job.get("processed_items", 0),
            total=job.get("total_items", 0),
            success=job.get("success_count", 0),
            failed=job.get("failed_count", 0),
            skipped=job.get("skipped_count", 0),
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run queued scrape jobs")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--loop", action="store_true")
    mode.add_argument("--job-id", type=int)
    parser.add_argument("--max-jobs", type=int, default=1)
    parser.add_argument("--poll-seconds", type=int, default=10)
    parser.add_argument("--worker-id")
    args = parser.parse_args()

    if args.job_id:
        _print_result(run_job(args.job_id, worker_id=args.worker_id))
    elif args.once:
        results = run_once(max_jobs=args.max_jobs, worker_id=args.worker_id)
        if not results:
            print("no queued jobs")
        for item in results:
            _print_result(item)
    else:
        run_loop(poll_seconds=args.poll_seconds, max_jobs=args.max_jobs, worker_id=args.worker_id)


if __name__ == "__main__":
    main()
