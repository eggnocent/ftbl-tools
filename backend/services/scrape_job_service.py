"""Scrape job persistence and status helpers."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models.database import ScrapeJob

JOB_TYPES = {
    "TEAM_STATS",
    "MATCH_LINEUP",
    "MATCH_PLAYER_STATS",
    "MATCH_ALL_DATA",
    "MATCH_ALL_DATA_BATCH",
    "MATCH_XG_REFRESH",
    "MATCH_HISTORY_CONTEXT",
    "MATCH_MANAGER_CONTEXT",
    "TEAM_STATS_SCOPE",
    "TIER_A_TEAM_STATS",
    "FIFA_RANKING",
    "ESPN_ALL",
}
SCOPE_TYPES = {"match", "team", "competition", "continent", "international", "all", None}
MODES = {"missing_only", "failed_only", "force_refresh", "dry_run"}
TERMINAL_STATUSES = {"SUCCESS", "PARTIAL_SUCCESS", "FAILED", "CANCELLED"}


def _validate(job_type: str, scope_type: str | None, mode: str) -> None:
    if job_type not in JOB_TYPES:
        raise ValueError(f"unsupported scrape job_type: {job_type}")
    if scope_type not in SCOPE_TYPES:
        raise ValueError(f"unsupported scrape scope_type: {scope_type}")
    if mode not in MODES:
        raise ValueError(f"unsupported scrape mode: {mode}")


class ScrapeJobService:
    def __init__(self, db: Session) -> None:
        self.db = db

    def create_scrape_job(
        self,
        job_type: str,
        scope_type: str | None,
        scope_key: str | int | None,
        mode: str = "missing_only",
        payload: dict[str, Any] | None = None,
        *,
        total_items: int | None = None,
        start_immediately: bool = False,
        worker_id: str | None = None,
    ) -> ScrapeJob:
        _validate(job_type, scope_type, mode)
        estimated = int(total_items if total_items is not None else (payload or {}).get("estimated_items", 0) or 0)
        now = datetime.utcnow() if start_immediately else None
        job = ScrapeJob(
            job_type=job_type,
            scope_type=scope_type,
            scope_key=str(scope_key) if scope_key is not None else None,
            mode=mode,
            status="RUNNING" if start_immediately else "QUEUED",
            total_items=estimated,
            payload_json=payload or {},
            worker_id=worker_id if start_immediately else None,
            started_at=now,
            heartbeat_at=now,
        )
        self.db.add(job)
        self.db.commit()
        self.db.refresh(job)
        return job

    def get_scrape_job(self, job_id: int) -> ScrapeJob | None:
        return self.db.query(ScrapeJob).filter(ScrapeJob.id == int(job_id)).first()

    def find_active_scrape_job(
        self,
        *,
        job_type: str,
        scope_type: str | None,
        scope_key: str | int | None,
    ) -> ScrapeJob | None:
        normalized_scope_key = (
            str(scope_key) if scope_key is not None else None
        )
        return (
            self.db.query(ScrapeJob)
            .filter(
                ScrapeJob.job_type == job_type,
                ScrapeJob.scope_type == scope_type,
                ScrapeJob.scope_key == normalized_scope_key,
                ScrapeJob.status.in_(("QUEUED", "RUNNING")),
            )
            .order_by(ScrapeJob.created_at.desc(), ScrapeJob.id.desc())
            .first()
        )

    def find_active_scrape_job_by_type(self, *, job_type: str) -> ScrapeJob | None:
        """Return the newest provider-wide active job for a dedicated worker."""
        return (
            self.db.query(ScrapeJob)
            .filter(
                ScrapeJob.job_type == job_type,
                ScrapeJob.status.in_(("QUEUED", "RUNNING")),
            )
            .order_by(ScrapeJob.created_at.desc(), ScrapeJob.id.desc())
            .first()
        )

    def fail_stale_scrape_jobs(
        self,
        *,
        job_type: str,
        scope_type: str | None,
        scope_key_prefix: str,
        stale_after_seconds: int,
    ) -> int:
        """Release abandoned active leases using their last persisted heartbeat."""
        timeout = max(1, int(stale_after_seconds))
        now = datetime.utcnow()
        cutoff = now - timedelta(seconds=timeout)
        heartbeat = func.coalesce(
            ScrapeJob.heartbeat_at,
            ScrapeJob.started_at,
            ScrapeJob.created_at,
        )
        updated = (
            self.db.query(ScrapeJob)
            .filter(
                ScrapeJob.job_type == job_type,
                ScrapeJob.scope_type == scope_type,
                ScrapeJob.scope_key.like(f"{scope_key_prefix}%"),
                ScrapeJob.status.in_(("QUEUED", "RUNNING")),
                heartbeat < cutoff,
            )
            .update(
                {
                    ScrapeJob.status: "FAILED",
                    ScrapeJob.error_summary: (
                        f"stale job recovered after {timeout}s without heartbeat"
                    ),
                    ScrapeJob.finished_at: now,
                    ScrapeJob.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        self.db.commit()
        self.db.expire_all()
        return int(updated)

    def list_scrape_jobs(
        self,
        *,
        status: str | None = None,
        job_type: str | None = None,
        limit: int = 50,
    ) -> list[ScrapeJob]:
        q = self.db.query(ScrapeJob)
        if status:
            q = q.filter(ScrapeJob.status == status)
        if job_type:
            q = q.filter(ScrapeJob.job_type == job_type)
        return (
            q.order_by(ScrapeJob.created_at.desc(), ScrapeJob.id.desc())
            .limit(max(1, min(int(limit), 200)))
            .all()
        )

    def mark_scrape_job_running(self, job_id: int) -> ScrapeJob:
        job = self._require(job_id)
        if job.status == "CANCELLED":
            return job
        job.status = "RUNNING"
        job.started_at = job.started_at or datetime.utcnow()
        job.heartbeat_at = datetime.utcnow()
        job.updated_at = datetime.utcnow()
        self.db.commit()
        self.db.refresh(job)
        return job

    def claim_next_queued_job(self, worker_id: str) -> ScrapeJob | None:
        job = self.db.query(ScrapeJob).filter(
            ScrapeJob.status == "QUEUED",
        ).order_by(ScrapeJob.created_at.asc(), ScrapeJob.id.asc()).first()
        if not job:
            return None
        return self.claim_job(job.id, worker_id)

    def claim_job(self, job_id: int, worker_id: str) -> ScrapeJob | None:
        now = datetime.utcnow()
        updated = self.db.query(ScrapeJob).filter(
            ScrapeJob.id == int(job_id),
            ScrapeJob.status == "QUEUED",
        ).update(
            {
                ScrapeJob.status: "RUNNING",
                ScrapeJob.worker_id: worker_id,
                ScrapeJob.started_at: now,
                ScrapeJob.heartbeat_at: now,
                ScrapeJob.updated_at: now,
            },
            synchronize_session=False,
        )
        self.db.commit()
        if updated != 1:
            self.db.expire_all()
            return None
        return self.get_scrape_job(job_id)

    def update_heartbeat(self, job_id: int, worker_id: str | None = None) -> ScrapeJob:
        job = self._require(job_id)
        if worker_id is not None and job.worker_id != worker_id:
            raise ValueError(f"job {job_id} is not claimed by worker {worker_id}")
        job.heartbeat_at = datetime.utcnow()
        job.updated_at = datetime.utcnow()
        self.db.commit()
        self.db.refresh(job)
        return job

    def update_scrape_job_progress(
        self,
        job_id: int,
        *,
        processed_delta: int = 0,
        success_delta: int = 0,
        failed_delta: int = 0,
        skipped_delta: int = 0,
        total_items: int | None = None,
        result: dict[str, Any] | None = None,
        error_summary: str | None = None,
    ) -> ScrapeJob:
        now = datetime.utcnow()
        values: dict[Any, Any] = {
            ScrapeJob.processed_items: ScrapeJob.processed_items + int(processed_delta),
            ScrapeJob.success_count: ScrapeJob.success_count + int(success_delta),
            ScrapeJob.failed_count: ScrapeJob.failed_count + int(failed_delta),
            ScrapeJob.skipped_count: ScrapeJob.skipped_count + int(skipped_delta),
            ScrapeJob.heartbeat_at: now,
            ScrapeJob.updated_at: now,
        }
        if total_items is not None:
            values[ScrapeJob.total_items] = int(total_items)
        if result is not None:
            values[ScrapeJob.result_json] = result
        if error_summary is not None:
            values[ScrapeJob.error_summary] = error_summary

        self.db.query(ScrapeJob).filter(
            ScrapeJob.id == int(job_id),
            ScrapeJob.status.in_(("QUEUED", "RUNNING")),
        ).update(values, synchronize_session=False)
        self.db.commit()
        self.db.expire_all()
        return self._require(job_id)

    def mark_scrape_job_success(
        self,
        job_id: int,
        *,
        result: dict[str, Any] | None = None,
        error_summary: str | None = None,
    ) -> ScrapeJob:
        return self._finish(job_id, "SUCCESS", result=result, error_summary=error_summary)

    def mark_scrape_job_partial(
        self,
        job_id: int,
        *,
        result: dict[str, Any] | None = None,
        error_summary: str | None = None,
    ) -> ScrapeJob:
        return self._finish(job_id, "PARTIAL_SUCCESS", result=result, error_summary=error_summary)

    def mark_scrape_job_failed(
        self,
        job_id: int,
        *,
        error_summary: str,
        result: dict[str, Any] | None = None,
    ) -> ScrapeJob:
        return self._finish(job_id, "FAILED", result=result, error_summary=error_summary)

    def cancel_scrape_job(self, job_id: int) -> ScrapeJob:
        now = datetime.utcnow()
        self.db.query(ScrapeJob).filter(
            ScrapeJob.id == int(job_id),
            ScrapeJob.status.in_(("QUEUED", "RUNNING")),
        ).update(
            {
                ScrapeJob.status: "CANCELLED",
                ScrapeJob.finished_at: now,
                ScrapeJob.updated_at: now,
            },
            synchronize_session=False,
        )
        self.db.commit()
        self.db.expire_all()
        return self._require(job_id)

    def _finish(
        self,
        job_id: int,
        status: str,
        *,
        result: dict[str, Any] | None = None,
        error_summary: str | None = None,
    ) -> ScrapeJob:
        now = datetime.utcnow()
        values: dict[Any, Any] = {
            ScrapeJob.status: status,
            ScrapeJob.finished_at: now,
            ScrapeJob.heartbeat_at: now,
            ScrapeJob.updated_at: now,
        }
        if result is not None:
            values[ScrapeJob.result_json] = result
        if error_summary is not None:
            values[ScrapeJob.error_summary] = error_summary

        self.db.query(ScrapeJob).filter(
            ScrapeJob.id == int(job_id),
            ScrapeJob.status.in_(("QUEUED", "RUNNING")),
        ).update(values, synchronize_session=False)
        self.db.commit()
        self.db.expire_all()
        return self._require(job_id)

    def _require(self, job_id: int) -> ScrapeJob:
        job = self.get_scrape_job(job_id)
        if not job:
            raise ValueError(f"scrape job not found: {job_id}")
        return job


def scrape_job_to_dict(job: ScrapeJob) -> dict[str, Any]:
    total = int(job.total_items or 0)
    processed = int(job.processed_items or 0)
    progress = round((processed / total) * 100, 2) if total > 0 else 0.0
    return {
        "id": job.id,
        "job_type": job.job_type,
        "scope_type": job.scope_type,
        "scope_key": job.scope_key,
        "mode": job.mode,
        "status": job.status,
        "total_items": total,
        "processed_items": processed,
        "success_count": int(job.success_count or 0),
        "failed_count": int(job.failed_count or 0),
        "skipped_count": int(job.skipped_count or 0),
        "progress_percent": progress,
        "payload_json": job.payload_json,
        "result_json": job.result_json,
        "error_summary": job.error_summary,
        "worker_id": job.worker_id,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "heartbeat_at": job.heartbeat_at.isoformat() if job.heartbeat_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }
