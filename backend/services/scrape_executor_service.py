"""Background execution for scrape jobs.

The executor is intentionally conservative: API requests only enqueue jobs.
Long-running provider calls happen in a worker thread and update scrape_jobs.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sqlalchemy import func

from backend.models.database import (
    SessionLocal,
    ScrapeJob,
    WhoScoredCompetition,
    WhoScoredStage,
    WhoScoredTeamStatsCanonical,
)
from backend.services.scrape_job_service import TERMINAL_STATUSES, ScrapeJobService

_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scrape-job")


def enqueue_scrape_job(job_id: int) -> None:
    _EXECUTOR.submit(execute_scrape_job, job_id)


def execute_scrape_job(job_id: int) -> dict[str, Any]:
    db = SessionLocal()
    service = ScrapeJobService(db)
    try:
        job = service.get_scrape_job(job_id)
        if not job:
            return {"status": "FAILED", "error": f"job not found: {job_id}"}
        if job.status in TERMINAL_STATUSES:
            return {"status": "NOT_RUNNABLE", "reason": f"job already {job.status}"}
        if job.status not in {"QUEUED", "RUNNING"}:
            return {"status": "NOT_RUNNABLE", "reason": f"job status is {job.status}"}
        if job.status == "QUEUED":
            service.mark_scrape_job_running(job_id)
        db.refresh(job)
        if job.job_type in {"TEAM_STATS", "TEAM_STATS_SCOPE"}:
            return execute_team_stats_scope_job(job)
        if job.job_type == "MATCH_LINEUP":
            return execute_match_lineup_job(job)
        if job.job_type == "MATCH_PLAYER_STATS":
            return execute_match_player_stats_job(job)
        if job.job_type == "MATCH_ALL_DATA":
            return execute_match_all_data_job(job)
        service.mark_scrape_job_failed(job_id, error_summary=f"unsupported job_type: {job.job_type}")
        return {"status": "FAILED"}
    except Exception as exc:  # pragma: no cover - defensive worker guard
        db.rollback()
        try:
            service.mark_scrape_job_failed(job_id, error_summary=str(exc))
        except Exception:
            pass
        return {"status": "FAILED", "error": str(exc)}
    finally:
        db.close()


def execute_team_stats_scope_job(job: ScrapeJob) -> dict[str, Any]:
    db = SessionLocal()
    service = ScrapeJobService(db)
    try:
        payload = job.payload_json or {}
        plan = payload.get("plan", payload)
        steps = plan.get("steps", [])
        if job.total_items != len(steps):
            service.update_scrape_job_progress(job.id, total_items=len(steps))
        results = []
        for step in steps:
            current = service.get_scrape_job(job.id)
            if current and current.status == "CANCELLED":
                return {"status": "CANCELLED"}
            outcome = _execute_team_stats_step(db, job, step)
            results.append(outcome)
            service.update_scrape_job_progress(
                job.id,
                processed_delta=1,
                success_delta=1 if outcome["status"] == "SUCCESS" else 0,
                failed_delta=1 if outcome["status"] == "FAILED" else 0,
                skipped_delta=1 if outcome["status"].startswith("SKIPPED") else 0,
                result={"items": results},
                error_summary=outcome.get("error") if outcome["status"] == "FAILED" else None,
            )
        return _finish_from_counts(service, job.id, results)
    finally:
        db.close()


def execute_match_lineup_job(job: ScrapeJob) -> dict[str, Any]:
    return _execute_stubbed_match_job(job, "MATCH_LINEUP")


def execute_match_player_stats_job(job: ScrapeJob) -> dict[str, Any]:
    return _execute_stubbed_match_job(job, "MATCH_PLAYER_STATS")


def execute_match_all_data_job(job: ScrapeJob) -> dict[str, Any]:
    return _execute_stubbed_match_job(job, "MATCH_ALL_DATA")


def _execute_stubbed_match_job(job: ScrapeJob, job_type: str) -> dict[str, Any]:
    db = SessionLocal()
    service = ScrapeJobService(db)
    try:
        plan = (job.payload_json or {}).get("plan", job.payload_json or {})
        steps = plan.get("steps", [])
        results = []
        if job.total_items != len(steps):
            service.update_scrape_job_progress(job.id, total_items=len(steps))
        for step in steps:
            outcome = {
                "status": step.get("execution_status", "SKIPPED_NOT_IMPLEMENTED"),
                "job_type": job_type,
                "provider": step.get("provider"),
                "action": step.get("action"),
                "reason": "execution_not_implemented_for_dashboard_mvp",
            }
            results.append(outcome)
            service.update_scrape_job_progress(
                job.id,
                processed_delta=1,
                skipped_delta=1,
                result={"items": results},
            )
        service.mark_scrape_job_partial(
            job.id,
            result={"items": results},
            error_summary="SKIPPED_NOT_IMPLEMENTED",
        )
        return {"status": "PARTIAL_SUCCESS", "items": results}
    finally:
        db.close()


def _execute_team_stats_step(db, job: ScrapeJob, step: dict[str, Any]) -> dict[str, Any]:
    if step.get("execution_status") in {"SKIPPED_NOT_AVAILABLE", "SKIPPED_NOT_IMPLEMENTED"}:
        return {
            "status": step["execution_status"],
            "provider": step.get("provider"),
            "action": step.get("action"),
            "stage_id": step.get("stage_id"),
        }
    if step.get("action") != "scrape_team_stats_stage":
        return {
            "status": "SKIPPED_NOT_IMPLEMENTED",
            "provider": step.get("provider"),
            "action": step.get("action"),
            "reason": "only whoscored stage team stats execution is implemented",
        }
    if job.mode == "missing_only" and _stage_has_stats(db, step):
        return {
            "status": "SKIPPED_CACHE_HIT",
            "stage_id": step.get("stage_id"),
        }

    try:
        from backend.tools.whoscored_stats_scrape_batch import build_collect_spec, run_stage, stage_audit

        stage = db.query(WhoScoredStage).filter(
            WhoScoredStage.provider == "whoscored",
            WhoScoredStage.stage_id == str(step.get("stage_id")),
            WhoScoredStage.season_id == str(step.get("season_id")),
        ).first()
        if not stage:
            return {"status": "FAILED", "stage_id": step.get("stage_id"), "error": "stage_not_found"}
        comp = db.query(WhoScoredCompetition).filter(
            WhoScoredCompetition.provider == stage.provider,
            WhoScoredCompetition.league_key_internal == stage.league_key_internal,
            WhoScoredCompetition.season_id == stage.season_id,
        ).first()
        if not comp:
            return {"status": "FAILED", "stage_id": step.get("stage_id"), "error": "competition_not_found"}
        spec = build_collect_spec(db, stage, comp)
        result = run_stage(db, spec, retry=0, backoff_seconds=0)
        audit = stage_audit(db, spec, result)
        if result.get("status") == "SKIPPED_NOT_AVAILABLE" or audit.status == "SKIPPED_NOT_AVAILABLE":
            return {"status": "SKIPPED_NOT_AVAILABLE", "stage_id": step.get("stage_id"), "audit": audit.__dict__}
        if result.get("ok"):
            return {"status": "SUCCESS", "stage_id": step.get("stage_id"), "audit": audit.__dict__}
        return {"status": "FAILED", "stage_id": step.get("stage_id"), "error": result.get("error")}
    except Exception as exc:  # pragma: no cover - live network path
        db.rollback()
        return {"status": "FAILED", "stage_id": step.get("stage_id"), "error": str(exc)}


def _stage_has_stats(db, step: dict[str, Any]) -> bool:
    if not step.get("stage_id"):
        return False
    count = db.query(func.count(WhoScoredTeamStatsCanonical.id)).filter(
        WhoScoredTeamStatsCanonical.provider == "whoscored",
        WhoScoredTeamStatsCanonical.stage_id == str(step.get("stage_id")),
    ).scalar() or 0
    return int(count) > 0


def _finish_from_counts(service: ScrapeJobService, job_id: int, results: list[dict[str, Any]]) -> dict[str, Any]:
    failed = [item for item in results if item.get("status") == "FAILED"]
    success = [item for item in results if item.get("status") == "SUCCESS"]
    skipped = [item for item in results if str(item.get("status", "")).startswith("SKIPPED")]
    result = {"items": results}
    if failed and not success and not skipped:
        service.mark_scrape_job_failed(job_id, result=result, error_summary=f"{len(failed)} item(s) failed")
        return {"status": "FAILED", **result}
    if failed or (success and skipped):
        service.mark_scrape_job_partial(job_id, result=result, error_summary=f"{len(failed)} item(s) failed")
        return {"status": "PARTIAL_SUCCESS", **result}
    if skipped and any(item.get("status") == "SKIPPED_NOT_IMPLEMENTED" for item in skipped):
        service.mark_scrape_job_partial(job_id, result=result, error_summary="SKIPPED_NOT_IMPLEMENTED")
        return {"status": "PARTIAL_SUCCESS", **result}
    service.mark_scrape_job_success(job_id, result=result)
    return {"status": "SUCCESS", **result}
