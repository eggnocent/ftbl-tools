"""Background execution for scrape jobs.

The executor is intentionally conservative: API requests only enqueue jobs.
Long-running provider calls happen in a worker thread and update scrape_jobs.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any

logger = logging.getLogger(__name__)

from sqlalchemy import func

from backend.models.database import (
    SessionLocal,
    FotMobMatchLineupRaw,
    HeadToHead,
    Match,
    MatchLineup,
    MatchPreviousMeeting,
    MatchRecentForm,
    ScrapeJob,
    WhoScoredCompetition,
    WhoScoredStage,
    WhoScoredTeamStatsCanonical,
    WhoScoredTeamStatsRaw,
)
from backend.services.scrape_job_service import TERMINAL_STATUSES, ScrapeJobService
from backend.services.fotmob_lineup_service import scrape_lineup_for_match
from backend.services.fotmob_player_stats_service import (
    scrape_player_stats_for_match,
    scrape_player_stats_from_profiles_for_match,
)
from backend.services.fotmob_manager_profile_service import scrape_manager_context_for_match
from backend.services.fifa_ranking_service import scrape_fifa_ranking_men
from backend.services.whoscored_match_context_service import scrape_whoscored_match_context_for_match
from backend.services.tier_a_whoscored_service import TierAWhoScoredError
from backend.services.tier_a_team_stats_runner import run_tier_a_team_stats

_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scrape-job")
_TIER_A_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tier-a-stats")


def enqueue_scrape_job(job_id: int) -> None:
    _EXECUTOR.submit(execute_scrape_job, job_id)


def enqueue_tier_a_team_stats_job(job_id: int) -> None:
    """Queue Tier A work separately so it cannot starve generic scrape jobs."""
    _TIER_A_EXECUTOR.submit(execute_scrape_job, job_id)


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
        if job.job_type == "TIER_A_TEAM_STATS":
            return execute_tier_a_team_stats_job(job)
        if job.job_type in {"TEAM_STATS", "TEAM_STATS_SCOPE"}:
            return execute_team_stats_scope_job(job)
        if job.job_type == "MATCH_LINEUP":
            return execute_match_lineup_job(job)
        if job.job_type == "MATCH_PLAYER_STATS":
            return execute_match_player_stats_job(job)
        if job.job_type == "MATCH_HISTORY_CONTEXT":
            return execute_match_context_job(job)
        if job.job_type == "MATCH_MANAGER_CONTEXT":
            return execute_match_context_job(job)
        if job.job_type == "MATCH_ALL_DATA":
            return execute_match_all_data_job(job)
        if job.job_type == "FIFA_RANKING":
            return execute_fifa_ranking_job(job)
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


_TIER_A_PROVIDER_ABORT_CODES = {
    "PROVIDER_CHALLENGE",
    "PROVIDER_DISCOVERY_UNAVAILABLE",
    "PROVIDER_TRANSPORT_UNAVAILABLE",
}
_TIER_A_SUMMARY_FIELDS = (
    "league_key",
    "competition",
    "target_season",
    "provider_season",
    "stage_id",
    "season_id",
    "n_teams",
    "expected_teams",
    "saved_teams",
    "snapshot_count",
    "identity_unmapped",
    "discovery_source",
)


def _compact_tier_a_success(league_key: str, result: dict[str, Any]) -> dict[str, Any]:
    summary = {
        field: result[field]
        for field in _TIER_A_SUMMARY_FIELDS
        if field in result
    }
    summary["league_key"] = league_key
    summary["status"] = "SUCCESS"
    return summary


def _compact_tier_a_error(
    league_key: str,
    error: TierAWhoScoredError,
) -> dict[str, Any]:
    summary = {
        field: error.context[field]
        for field in _TIER_A_SUMMARY_FIELDS
        if field in error.context
    }
    return {
        **summary,
        "league_key": league_key,
        "status": "FAILED",
        "code": error.code,
        "message": error.message,
    }


def _finish_tier_a_job(
    service: ScrapeJobService,
    job_id: int,
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    result = {"provider": "whoscored", "items": results}
    failures = [item for item in results if item["status"] == "FAILED"]
    successes = [item for item in results if item["status"] == "SUCCESS"]
    if failures and successes:
        service.mark_scrape_job_partial(
            job_id,
            result=result,
            error_summary=f"{len(failures)} league(s) failed",
        )
        return {"status": "PARTIAL_SUCCESS", **result}
    if failures:
        service.mark_scrape_job_failed(
            job_id,
            result=result,
            error_summary=f"{len(failures)} league(s) failed",
        )
        return {"status": "FAILED", **result}
    service.mark_scrape_job_success(job_id, result=result)
    return {"status": "SUCCESS", **result}


def execute_tier_a_team_stats_job(job: ScrapeJob) -> dict[str, Any]:
    """Run WhoScored leagues one at a time and checkpoint every outcome."""
    db = SessionLocal()
    service = ScrapeJobService(db)
    try:
        league_keys = list((job.payload_json or {}).get("league_keys") or [])
        if job.total_items != len(league_keys):
            service.update_scrape_job_progress(job.id, total_items=len(league_keys))
        results: list[dict[str, Any]] = []
        for index, league_key in enumerate(league_keys):
            current = service.get_scrape_job(job.id)
            if current is None or current.status == "CANCELLED":
                return {"status": "CANCELLED", "provider": "whoscored", "items": results}

            try:
                run_result = run_tier_a_team_stats(
                    db,
                    league_key,
                    scrape_job_id=job.id,
                )
                outcome = _compact_tier_a_success(league_key, run_result)
            except TierAWhoScoredError as error:
                outcome = _compact_tier_a_error(league_key, error)
            except Exception as error:  # pragma: no cover - defensive provider boundary
                logger.exception("Tier A WhoScored scrape failed for %s", league_key)
                outcome = {
                    "league_key": league_key,
                    "status": "FAILED",
                    "code": "UNEXPECTED_SCRAPE_ERROR",
                    "message": str(error),
                }

            # A cancellation can arrive while the current provider request is in flight.
            current = service.get_scrape_job(job.id)
            if current is None or current.status == "CANCELLED":
                return {"status": "CANCELLED", "provider": "whoscored", "items": results}

            results.append(outcome)
            service.update_scrape_job_progress(
                job.id,
                processed_delta=1,
                success_delta=1 if outcome["status"] == "SUCCESS" else 0,
                failed_delta=1 if outcome["status"] == "FAILED" else 0,
                result={"provider": "whoscored", "items": results},
                error_summary=(
                    f"{outcome.get('code')}: {outcome.get('message')}"
                    if outcome["status"] == "FAILED"
                    else None
                ),
            )

            if outcome.get("code") in _TIER_A_PROVIDER_ABORT_CODES:
                remaining = league_keys[index + 1 :]
                skipped = [
                    {
                        "league_key": key,
                        "status": "SKIPPED_PROVIDER_ABORT",
                        "reason": outcome["code"],
                    }
                    for key in remaining
                ]
                if skipped:
                    results.extend(skipped)
                    service.update_scrape_job_progress(
                        job.id,
                        processed_delta=len(skipped),
                        skipped_delta=len(skipped),
                        result={"provider": "whoscored", "items": results},
                    )
                break

        return _finish_tier_a_job(service, job.id, results)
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
                failed_delta=1 if _is_failed_status(outcome["status"]) else 0,
                skipped_delta=1 if outcome["status"].startswith("SKIPPED") else 0,
                result={"items": results},
                error_summary=outcome.get("error") if outcome["status"] == "FAILED" else None,
            )
        return _finish_from_counts(service, job.id, results)
    finally:
        db.close()


def execute_match_lineup_job(job: ScrapeJob) -> dict[str, Any]:
    db = SessionLocal()
    service = ScrapeJobService(db)
    try:
        plan = (job.payload_json or {}).get("plan", job.payload_json or {})
        steps = plan.get("steps") or [{"provider": "fotmob", "action": "scrape_lineup", "match_id": job.scope_key}]
        if job.total_items != len(steps):
            service.update_scrape_job_progress(job.id, total_items=len(steps))
        results = []
        for step in steps:
            outcome = _execute_match_step(db, job, step)
            results.append(outcome)
            service.update_scrape_job_progress(
                job.id,
                processed_delta=1,
                success_delta=1 if outcome["status"] in {"SUCCESS", "PARTIAL_SUCCESS"} else 0,
                failed_delta=1 if _is_failed_status(outcome["status"]) else 0,
                skipped_delta=1 if outcome["status"].startswith("SKIPPED") else 0,
                result={"items": results},
                error_summary=outcome.get("error") if outcome["status"] == "FAILED" else None,
            )
        return _finish_from_counts(service, job.id, results)
    finally:
        db.close()


def execute_match_player_stats_job(job: ScrapeJob) -> dict[str, Any]:
    db = SessionLocal()
    service = ScrapeJobService(db)
    try:
        plan = (job.payload_json or {}).get("plan", job.payload_json or {})
        steps = plan.get("steps") or [{"provider": "fotmob", "action": "scrape_player_stats", "match_id": job.scope_key}]
        if job.total_items != len(steps):
            service.update_scrape_job_progress(job.id, total_items=len(steps))
        results = []
        for step in steps:
            outcome = _execute_match_step(db, job, step)
            results.append(outcome)
            service.update_scrape_job_progress(
                job.id,
                processed_delta=1,
                success_delta=1 if outcome["status"] in {"SUCCESS", "PARTIAL_SUCCESS"} else 0,
                failed_delta=1 if _is_failed_status(outcome["status"]) else 0,
                skipped_delta=1 if outcome["status"].startswith("SKIPPED") else 0,
                result={"items": results},
                error_summary=outcome.get("error") if outcome["status"] == "FAILED" else None,
            )
        return _finish_from_counts(service, job.id, results)
    finally:
        db.close()


def execute_match_context_job(job: ScrapeJob) -> dict[str, Any]:
    db = SessionLocal()
    service = ScrapeJobService(db)
    try:
        plan = (job.payload_json or {}).get("plan", job.payload_json or {})
        steps = plan.get("steps") or []
        if job.total_items != len(steps):
            service.update_scrape_job_progress(job.id, total_items=len(steps))
        results = []
        for step in steps:
            outcome = _execute_match_step(db, job, step)
            results.append(outcome)
            service.update_scrape_job_progress(
                job.id,
                processed_delta=1,
                success_delta=1 if outcome["status"] in {"SUCCESS", "PARTIAL_SUCCESS"} else 0,
                failed_delta=1 if _is_failed_status(outcome["status"]) else 0,
                skipped_delta=1 if outcome["status"].startswith("SKIPPED") else 0,
                result={"items": results},
                error_summary=outcome.get("error") if outcome["status"] == "FAILED" else None,
            )
        return _finish_from_counts(service, job.id, results)
    finally:
        db.close()


def execute_match_all_data_job(job: ScrapeJob) -> dict[str, Any]:
    db = SessionLocal()
    service = ScrapeJobService(db)
    try:
        plan = (job.payload_json or {}).get("plan", job.payload_json or {})
        steps = plan.get("steps", [])
        results = []
        if job.total_items != len(steps):
            service.update_scrape_job_progress(job.id, total_items=len(steps))
        for step in steps:
            outcome = _execute_match_step(db, job, step)
            results.append(outcome)
            service.update_scrape_job_progress(
                job.id,
                processed_delta=1,
                success_delta=1 if outcome["status"] in {"SUCCESS", "PARTIAL_SUCCESS"} else 0,
                failed_delta=1 if _is_failed_status(outcome["status"]) else 0,
                skipped_delta=1 if outcome["status"].startswith("SKIPPED") else 0,
                result={"items": results},
                error_summary=outcome.get("error") if outcome["status"] == "FAILED" else None,
            )
        return _finish_from_counts(service, job.id, results)
    finally:
        db.close()


def execute_fifa_ranking_job(job: ScrapeJob) -> dict[str, Any]:
    db = SessionLocal()
    service = ScrapeJobService(db)
    try:
        payload = job.payload_json or {}
        if payload.get("source", "fotmob") != "fotmob" or payload.get("ranking_type", "men") != "men":
            result = {
                "status": "FAILED",
                "source": payload.get("source"),
                "ranking_type": payload.get("ranking_type"),
                "error": "only FotMob men's FIFA ranking is supported",
            }
            service.mark_scrape_job_failed(job.id, error_summary=result["error"], result=result)
            return result
        if job.total_items != 1:
            service.update_scrape_job_progress(job.id, total_items=1)
        outcome = scrape_fifa_ranking_men(db, mode=job.mode)
        service.update_scrape_job_progress(
            job.id,
            processed_delta=1,
            success_delta=1 if outcome["status"] in {"SUCCESS", "SKIPPED_CACHE_HIT"} else 0,
            failed_delta=1 if _is_failed_status(outcome["status"]) else 0,
            skipped_delta=1 if outcome["status"].startswith("SKIPPED") else 0,
            result=outcome,
            error_summary=outcome.get("error") if outcome["status"] == "FAILED" else None,
        )
        if outcome["status"] == "FAILED":
            service.mark_scrape_job_failed(job.id, error_summary=outcome.get("error", "FIFA ranking scrape failed"), result=outcome)
            return outcome
        service.mark_scrape_job_success(job.id, result=outcome)
        return {"status": "SUCCESS", **outcome}
    finally:
        db.close()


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


def _execute_whoscored_match_context_auto_discover(db, step: dict[str, Any], job: ScrapeJob) -> dict[str, Any]:
    """
    Ketika whoscored_match_id tidak tersimpan, coba auto-discover URL via WhoScored LiveScores
    (Playwright), simpan URL ke DB, lalu langsung scrape match context.
    """
    from backend.scraper.whoscored_match_context import discover_match_url
    from backend.services.whoscored_match_context_service import (
        scrape_whoscored_match_context_for_match,
        validate_and_persist_whoscored_url,
    )

    match_id = step.get("match_id") or job.scope_key
    base = {"provider": "whoscored", "action": "scrape_match_context", "match_id": str(match_id)}

    match = db.query(Match).filter(Match.id == int(match_id)).first()
    if not match:
        return {**base, "status": "FAILED", "error": "match_not_found"}

    # GATE TIER A: step ini di-plan tanpa cek liga, dan executor memperlakukan
    # status "SKIPPED_NOT_AVAILABLE" sbg PEMICU discovery Playwright → liga Tier
    # B/C ikut bayar ~100s per job (kasus 23287 Danish Superliga: 108s dari 175s,
    # lalu FAILED HOME_AWAY_TEAM_MISMATCH). WhoScored adalah provider Tier A;
    # H2H + recent form untuk semua tier sudah dari FotMob (save_form_h2h).
    # Match yang SUDAH punya whoscored_url tak lewat sini (plan langsung READY).
    from backend.scraper.espn import TIER_A_LEAGUES
    if match.league not in TIER_A_LEAGUES:
        logger.info(f"[WS-Discover] SKIP match {match_id}: liga '{match.league}' bukan Tier A "
                    f"(H2H/form sudah dari FotMob)")
        return {
            **base,
            "status": "SKIPPED_NOT_AVAILABLE",
            "reason": "league_not_tier_a",
            "league": match.league,
            "missing": ["whoscored_match_id"],
        }

    logger.info(f"[WS-Discover] Auto-discover WhoScored URL untuk match {match_id} "
                f"({match.home_team} vs {match.away_team} @ {match.match_date})")

    found_url = discover_match_url(match.home_team, match.away_team, match.match_date)
    if not found_url:
        return {
            **base,
            "status": "SKIPPED_NOT_AVAILABLE",
            "reason": "whoscored_url_not_discovered",
            "missing": ["whoscored_match_id"],
        }

    # Simpan URL ke DB (untuk run berikutnya tidak perlu discover lagi)
    try:
        validate_and_persist_whoscored_url(db, match_id, found_url, validate=False)
    except Exception as exc:
        logger.warning(f"[WS-Discover] Gagal simpan URL: {exc}")

    logger.info(f"[WS-Discover] URL ditemukan: {found_url} → lanjut scrape context")

    # Langsung scrape match context dengan URL yang ditemukan
    return scrape_whoscored_match_context_for_match(
        db, match_id, mode=job.mode, whoscored_url=found_url
    )


def _execute_match_step(db, job: ScrapeJob, step: dict[str, Any]) -> dict[str, Any]:
    if step.get("provider") == "fotmob" and step.get("action") == "scrape_lineup":
        return scrape_lineup_for_match(db, step.get("match_id") or job.scope_key, mode=job.mode)
    if step.get("provider") == "fotmob" and step.get("action") == "scrape_player_stats":
        if step.get("execution_status"):
            return {
                "status": step.get("execution_status"),
                "job_type": job.job_type,
                "provider": "fotmob",
                "action": "scrape_player_stats",
                "match_id": step.get("match_id") or job.scope_key,
                "reason": step.get("reason"),
                "missing": step.get("missing", []),
                "candidates": step.get("candidates", []),
            }
        match_id = step.get("match_id") or job.scope_key
        result = scrape_player_stats_for_match(db, match_id, mode=job.mode)
        # Match belum dimainkan → playerStats belum ada di halaman match FotMob.
        # Fallback: scrape season stats dari halaman profil masing-masing pemain di lineup.
        # also_season_stats=True → satu fetch profil sekalian UPSERT season PlayerStats
        # (source='fotmob') → detail sheet + predict player-join dapat data (bukan cuma
        # FotMobMatchPlayerStats untuk badge inline).
        if result.get("error") == "player_stats_missing_in_provider_payload":
            result = scrape_player_stats_from_profiles_for_match(
                db, match_id, mode=job.mode, also_season_stats=True,
            )
            result["fallback_from"] = "match_player_stats"
        else:
            # Match-page path sudah isi FotMobMatchPlayerStats — tetap refresh season
            # PlayerStats dari profil (season_only → tak nulis ulang match-stats).
            try:
                _season = scrape_player_stats_from_profiles_for_match(
                    db, match_id, mode=job.mode, also_season_stats=True, season_only=True,
                )
                result["season_playerstats_saved"] = _season.get("season_playerstats_saved", 0)
            except Exception as _e:
                result["season_playerstats_error"] = str(_e)
        return result
    if step.get("provider") == "fotmob" and step.get("action") == "scrape_manager_context":
        if step.get("execution_status"):
            return {
                "status": step.get("execution_status"),
                "job_type": job.job_type,
                "provider": "fotmob",
                "action": "scrape_manager_context",
                "match_id": step.get("match_id") or job.scope_key,
                "reason": step.get("reason"),
                "missing": step.get("missing", []),
            }
        return scrape_manager_context_for_match(db, step.get("match_id") or job.scope_key, mode=job.mode)
    if step.get("provider") == "whoscored" and step.get("action") == "scrape_match_context":
        if job.job_type == "MATCH_ALL_DATA":
            # All-data match detail is FotMob-only. This guard protects already
            # queued/persisted legacy plans that still contain a WhoScored
            # match-context step, preventing expensive LiveScores auto-discovery.
            return {
                "status": "SKIPPED_NOT_AVAILABLE",
                "job_type": job.job_type,
                "provider": "whoscored",
                "action": "scrape_match_context",
                "match_id": step.get("match_id") or job.scope_key,
                "reason": "match_all_data_detail_is_fotmob_only",
            }
        if step.get("execution_status") == "SKIPPED_NOT_AVAILABLE" and "whoscored_match_id" in step.get("missing", []):
            # Auto-discover WhoScored match URL via LiveScores page
            return _execute_whoscored_match_context_auto_discover(db, step, job)
        if step.get("execution_status"):
            return {
                "status": step.get("execution_status"),
                "job_type": job.job_type,
                "provider": "whoscored",
                "action": "scrape_match_context",
                "match_id": step.get("match_id") or job.scope_key,
                "reason": step.get("reason"),
                "missing": step.get("missing", []),
            }
        return scrape_whoscored_match_context_for_match(
            db,
            step.get("match_id") or job.scope_key,
            mode=job.mode,
            whoscored_url=step.get("whoscored_url"),
        )
    if step.get("provider") == "whoscored" and step.get("action") == "scrape_team_stats":
        return {
            "status": step.get("execution_status", "SKIPPED_NOT_AVAILABLE"),
            "job_type": job.job_type,
            "provider": step.get("provider"),
            "action": step.get("action"),
            "match_id": step.get("match_id") or job.scope_key,
            "side": step.get("side"),
            "reason": "MATCH_TEAM_STATS_STAGE_NOT_RESOLVED",
        }
    if step.get("provider") == "fotmob" and step.get("action") == "save_form_h2h":
        return _execute_save_form_h2h(db, step, job)
    if step.get("provider") == "1xbet" and step.get("action") == "fetch_odds":
        return _execute_fetch_odds(db, step, job)
    return {
        "status": step.get("execution_status", "SKIPPED_NOT_IMPLEMENTED"),
        "job_type": job.job_type,
        "provider": step.get("provider"),
        "action": step.get("action"),
        "reason": "execution_not_implemented_for_dashboard_mvp",
    }


def _execute_save_form_h2h(db, step: dict[str, Any], job: ScrapeJob) -> dict[str, Any]:
    """Baca h2h+form dari FotMobMatchLineupRaw.raw_json yg sudah ada → persist ke
    MatchLineup.h2h_data, HeadToHead, MatchRecentForm. Tidak butuh Playwright tambahan."""
    import json as _json
    from datetime import date as _date, datetime as _dt

    match_id = step.get("match_id") or job.scope_key
    provider = "fotmob"
    action = "save_form_h2h"
    base = {"provider": provider, "action": action, "match_id": str(match_id)}

    raw_row = (
        db.query(FotMobMatchLineupRaw)
        .filter(FotMobMatchLineupRaw.match_id == str(match_id))
        .order_by(FotMobMatchLineupRaw.scraped_at.desc())
        .first()
    )
    if not raw_row or not isinstance(raw_row.raw_json, dict):
        return {**base, "status": "SKIPPED_NOT_AVAILABLE", "reason": "no_fotmob_lineup_raw"}

    h2h = raw_row.raw_json.get("h2h") or {}
    home_form = h2h.get("home_form") or []
    away_form = h2h.get("away_form") or []
    events = h2h.get("events") or []

    if not home_form and not away_form and not events:
        return {**base, "status": "SKIPPED_NOT_AVAILABLE", "reason": "empty_form_in_raw", "recent_form_rows_inserted": 0, "previous_meetings_rows_inserted": 0}

    # ── 1. MatchLineup.h2h_data ──
    lineup = db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()
    if lineup:
        lineup.h2h_data = _json.dumps(h2h, ensure_ascii=False)

    # ── 2. HeadToHead + MatchPreviousMeeting (keyed by match_id) ──
    # MatchPreviousMeeting dibaca /h2h by match_id → tak butuh name-match yg GAGAL
    # utk nama FotMob ('Brommapojkarna') vs ESPN ('IF Brommapojkarna'). HeadToHead
    # (global, name-keyed) tetap diisi utk prediction_service. Idempotent: hapus
    # baris fotmob lama match ini dulu.
    db.query(MatchPreviousMeeting).filter(
        MatchPreviousMeeting.match_id == str(match_id),
        MatchPreviousMeeting.source == "fotmob",
    ).delete()
    h2h_inserted = 0
    pm_inserted = 0
    for ev in events:
        home_t = ev.get("home_team", "")
        away_t = ev.get("away_team", "")
        if not home_t or not away_t:
            continue
        date_str = ev.get("match_date")
        match_date_val = None
        if date_str:
            try:
                match_date_val = _dt.strptime(date_str[:10], "%Y-%m-%d")
            except ValueError:
                pass
        exists = db.query(HeadToHead).filter(
            HeadToHead.home_team == home_t,
            HeadToHead.away_team == away_t,
            HeadToHead.match_date == match_date_val,
        ).first()
        if not exists:
            db.add(HeadToHead(
                home_team=home_t, away_team=away_t,
                match_date=match_date_val,
                home_score=ev.get("home_score"),
                away_score=ev.get("away_score"),
                competition=ev.get("competition"),
            ))
            h2h_inserted += 1
        db.add(MatchPreviousMeeting(
            match_id=str(match_id), source="fotmob", meeting_order=pm_inserted,
            meeting_date=match_date_val, competition_name=ev.get("competition"),
            home_team_name=home_t, away_team_name=away_t,
            home_score=ev.get("home_score"), away_score=ev.get("away_score"),
            raw_json=ev,
        ))
        pm_inserted += 1

    # ── 3. MatchRecentForm per tim ──
    home_canonical_id = step.get("home_canonical_team_id")
    away_canonical_id = step.get("away_canonical_team_id")
    form_inserted = 0

    def _upsert_form(canonical_id, side, form_entries):
        nonlocal form_inserted
        if not canonical_id:
            return
        for i, entry in enumerate(form_entries[:5]):
            date_str = entry.get("match_date")
            form_date = None
            if date_str:
                try:
                    form_date = _dt.strptime(date_str[:10], "%Y-%m-%d").date()
                except ValueError:
                    pass
            home_t = entry.get("home_team", "")
            away_t = entry.get("away_team", "")
            home_sc = entry.get("home_score")
            away_sc = entry.get("away_score")
            # FotMob always puts the featured team as home_team in form entries
            # regardless of actual venue — so we always read team_score from home_sc.
            team_score = home_sc
            opp_score = away_sc
            opponent_name = away_t
            if team_score is not None and opp_score is not None:
                if team_score > opp_score:
                    result = "W"
                elif team_score < opp_score:
                    result = "L"
                else:
                    result = "D"
            else:
                result = None
            existing = (
                db.query(MatchRecentForm)
                .filter(
                    MatchRecentForm.match_id == str(match_id),
                    MatchRecentForm.canonical_team_id == canonical_id,
                    MatchRecentForm.form_order == i,
                )
                .first()
            )
            if existing:
                existing.form_match_date = form_date
                existing.opponent_name = opponent_name
                existing.team_score = team_score
                existing.opponent_score = opp_score
                existing.result = result
                existing.source = "fotmob"
            else:
                db.add(MatchRecentForm(
                    match_id=str(match_id),
                    canonical_team_id=canonical_id,
                    source="fotmob",
                    context_side=side,
                    form_order=i,
                    form_match_date=form_date,
                    opponent_name=opponent_name,
                    team_score=team_score,
                    opponent_score=opp_score,
                    result=result,
                    is_home=True,
                    raw_json=entry,
                ))
                form_inserted += 1

    _upsert_form(home_canonical_id, "home", home_form)
    _upsert_form(away_canonical_id, "away", away_form)

    db.commit()
    return {
        **base,
        "status": "SUCCESS",
        "home_form_count": len(home_form),
        "away_form_count": len(away_form),
        "h2h_events_count": len(events),
        "recent_form_rows_inserted": form_inserted,
        "previous_meetings_rows_inserted": pm_inserted,
        "headtohead_rows_inserted": h2h_inserted,
        "home_recent_form_count": len(home_form),
        "away_recent_form_count": len(away_form),
    }


def _execute_fetch_odds(db, step: dict[str, Any], job: ScrapeJob) -> dict[str, Any]:
    """Fetch odds dari 1xBet via fetch_and_save_odds (resolves by team name+date)."""
    from backend.services.odds_service import fetch_and_save_odds

    match_id = step.get("match_id") or job.scope_key
    base = {"provider": "1xbet", "action": "fetch_odds", "match_id": str(match_id)}
    try:
        saved = fetch_and_save_odds(int(match_id), db)
        if saved == 0:
            return {**base, "status": "SKIPPED_NOT_AVAILABLE", "reason": "no_markets_returned", "odds_saved": 0}
        return {**base, "status": "SUCCESS", "odds_saved": saved}
    except Exception as exc:
        return {**base, "status": "FAILED", "error": str(exc), "odds_saved": 0}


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
            "provider_fetch_attempted": False,
            "provider_fetch_success": False,
            "used_cache": True,
            "skipped_reason": "SKIPPED_CACHE_HIT",
        }

    try:
        from backend.tools.whoscored_stats_scrape_batch import build_collect_spec, run_stage, stage_audit

        before = _stage_write_snapshot(db, step)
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
        after = _stage_write_snapshot(db, step)
        write_delta = _write_delta(before, after)
        if result.get("status") == "SKIPPED_NOT_AVAILABLE" or audit.status == "SKIPPED_NOT_AVAILABLE":
            return {
                "status": "SKIPPED_NOT_AVAILABLE",
                "stage_id": step.get("stage_id"),
                "provider_fetch_attempted": True,
                "provider_fetch_success": False,
                "used_cache": False,
                "skipped_reason": "TEAMSTATISTICS_ENDPOINT_NOT_EXPOSED",
                "audit": audit.__dict__,
                **write_delta,
            }
        if result.get("ok"):
            return {
                "status": "SUCCESS",
                "stage_id": step.get("stage_id"),
                "provider_fetch_attempted": True,
                "provider_fetch_success": True,
                "used_cache": False,
                "reason": "PROVIDER_FETCH_SUCCESS",
                "audit": audit.__dict__,
                **write_delta,
            }
        return {
            "status": "FAILED",
            "stage_id": step.get("stage_id"),
            "provider_fetch_attempted": True,
            "provider_fetch_success": False,
            "used_cache": False,
            "reason": "PROVIDER_FETCH_FAILED",
            "error": result.get("error"),
            **write_delta,
        }
    except Exception as exc:  # pragma: no cover - live network path
        db.rollback()
        return {
            "status": "FAILED",
            "stage_id": step.get("stage_id"),
            "provider_fetch_attempted": True,
            "provider_fetch_success": False,
            "used_cache": False,
            "reason": "PROVIDER_FETCH_FAILED",
            "error": str(exc),
        }


def _stage_has_stats(db, step: dict[str, Any]) -> bool:
    if not step.get("stage_id"):
        return False
    count = db.query(func.count(WhoScoredTeamStatsCanonical.id)).filter(
        WhoScoredTeamStatsCanonical.provider == "whoscored",
        WhoScoredTeamStatsCanonical.stage_id == str(step.get("stage_id")),
    ).scalar() or 0
    return int(count) > 0


def _stage_write_snapshot(db, step: dict[str, Any]) -> dict[str, Any]:
    stage_id = str(step.get("stage_id")) if step.get("stage_id") is not None else None
    season_id = str(step.get("season_id")) if step.get("season_id") is not None else None
    raw_q = db.query(WhoScoredTeamStatsRaw).filter(WhoScoredTeamStatsRaw.stage_id == stage_id)
    canonical_q = db.query(WhoScoredTeamStatsCanonical).filter(WhoScoredTeamStatsCanonical.stage_id == stage_id)
    if season_id:
        raw_q = raw_q.filter(WhoScoredTeamStatsRaw.season_id == season_id)
        canonical_q = canonical_q.filter(WhoScoredTeamStatsCanonical.season_id == season_id)
    return {
        "raw_count": raw_q.count(),
        "canonical_count": canonical_q.count(),
        "raw_max_scraped_at": raw_q.with_entities(func.max(WhoScoredTeamStatsRaw.scraped_at)).scalar(),
        "canonical_max_updated_at": canonical_q.with_entities(func.max(WhoScoredTeamStatsCanonical.updated_at)).scalar(),
    }


def _write_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    raw_inserted = max(int(after["raw_count"] or 0) - int(before["raw_count"] or 0), 0)
    canonical_inserted = max(int(after["canonical_count"] or 0) - int(before["canonical_count"] or 0), 0)
    raw_changed = 0
    canonical_changed = 0
    if before.get("raw_max_scraped_at") and after.get("raw_max_scraped_at"):
        raw_changed = int(after["raw_count"] or 0) if after["raw_max_scraped_at"] > before["raw_max_scraped_at"] else 0
    elif after.get("raw_max_scraped_at") and not before.get("raw_max_scraped_at"):
        raw_changed = int(after["raw_count"] or 0)
    if before.get("canonical_max_updated_at") and after.get("canonical_max_updated_at"):
        canonical_changed = (
            int(after["canonical_count"] or 0)
            if after["canonical_max_updated_at"] > before["canonical_max_updated_at"]
            else 0
        )
    elif after.get("canonical_max_updated_at") and not before.get("canonical_max_updated_at"):
        canonical_changed = int(after["canonical_count"] or 0)
    return {
        "raw_rows_inserted": raw_inserted,
        "raw_rows_updated": max(raw_changed - raw_inserted, 0),
        "canonical_rows_inserted": canonical_inserted,
        "canonical_rows_updated": max(canonical_changed - canonical_inserted, 0),
        "raw_max_scraped_at_before": str(before.get("raw_max_scraped_at")) if before.get("raw_max_scraped_at") else None,
        "raw_max_scraped_at_after": str(after.get("raw_max_scraped_at")) if after.get("raw_max_scraped_at") else None,
        "canonical_max_updated_at_before": (
            str(before.get("canonical_max_updated_at")) if before.get("canonical_max_updated_at") else None
        ),
        "canonical_max_updated_at_after": (
            str(after.get("canonical_max_updated_at")) if after.get("canonical_max_updated_at") else None
        ),
    }


def _finish_from_counts(service: ScrapeJobService, job_id: int, results: list[dict[str, Any]]) -> dict[str, Any]:
    failed = [item for item in results if _is_failed_status(str(item.get("status")))]
    success = [item for item in results if item.get("status") == "SUCCESS"]
    partial = [item for item in results if item.get("status") == "PARTIAL_SUCCESS"]
    skipped = [item for item in results if str(item.get("status", "")).startswith("SKIPPED")]
    result = {**_summarize_results(results), "items": results}
    if failed and not success and not skipped and not partial:
        service.mark_scrape_job_failed(job_id, result=result, error_summary=f"{len(failed)} item(s) failed")
        return {"status": "FAILED", **result}
    if failed or partial or (success and skipped):
        service.mark_scrape_job_partial(job_id, result=result, error_summary=f"{len(failed)} item(s) failed")
        return {"status": "PARTIAL_SUCCESS", **result}
    if skipped and any(item.get("status") == "SKIPPED_NOT_IMPLEMENTED" for item in skipped):
        service.mark_scrape_job_partial(job_id, result=result, error_summary="SKIPPED_NOT_IMPLEMENTED")
        return {"status": "PARTIAL_SUCCESS", **result}
    service.mark_scrape_job_success(job_id, result=result)
    return {"status": "SUCCESS", **result}


def _summarize_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    skipped_reasons = [
        item.get("skipped_reason") or item.get("status")
        for item in results
        if str(item.get("status", "")).startswith("SKIPPED")
    ]
    sources = sorted({str(item.get("source")) for item in results if item.get("source")})
    warnings: list[str] = []
    raw_rows_inserted = sum(int(item.get("raw_rows_inserted") or 0) for item in results)
    raw_rows_updated = sum(int(item.get("raw_rows_updated") or 0) for item in results)
    canonical_rows_inserted = sum(int(item.get("canonical_rows_inserted") or 0) for item in results)
    canonical_rows_updated = sum(int(item.get("canonical_rows_updated") or 0) for item in results)
    lineup_team_rows_inserted = sum(int(item.get("lineup_team_rows_inserted") or 0) for item in results)
    lineup_team_rows_updated = sum(int(item.get("lineup_team_rows_updated") or 0) for item in results)
    lineup_player_rows_inserted = sum(int(item.get("lineup_player_rows_inserted") or 0) for item in results)
    lineup_player_rows_updated = sum(int(item.get("lineup_player_rows_updated") or 0) for item in results)
    player_stats_rows_inserted = sum(int(item.get("player_stats_rows_inserted") or 0) for item in results)
    player_stats_rows_updated = sum(int(item.get("player_stats_rows_updated") or 0) for item in results)
    recent_form_rows_inserted = sum(int(item.get("recent_form_rows_inserted") or 0) for item in results)
    recent_form_rows_updated = sum(int(item.get("recent_form_rows_updated") or 0) for item in results)
    previous_meetings_rows_inserted = sum(int(item.get("previous_meetings_rows_inserted") or 0) for item in results)
    previous_meetings_rows_updated = sum(int(item.get("previous_meetings_rows_updated") or 0) for item in results)
    manager_assignments_upserted = sum(int(item.get("manager_assignments_upserted") or item.get("assignments_upserted") or 0) for item in results)
    manager_profiles_inserted = sum(int(item.get("manager_profiles_inserted") or 0) for item in results)
    manager_profiles_updated = sum(int(item.get("manager_profiles_updated") or 0) for item in results)
    player_stats_items = [
        item for item in results
        if item.get("provider") == "fotmob" and item.get("action") == "scrape_player_stats"
    ]
    lineup_items = [
        item for item in results
        if item.get("provider") == "fotmob" and item.get("action") == "scrape_lineup"
    ]
    players_found = (
        sum(int(item.get("players_found") or 0) for item in player_stats_items)
        if player_stats_items
        else sum(int(item.get("players_found") or 0) for item in lineup_items or results)
    )
    starters_found = sum(int(item.get("starters_found") or 0) for item in results)
    substitutes_found = sum(int(item.get("substitutes_found") or 0) for item in results)
    players_with_rating = sum(int(item.get("players_with_rating") or 0) for item in results)
    players_with_minutes = sum(int(item.get("players_with_minutes") or 0) for item in results)
    players_without_lineup = sum(int(item.get("players_without_lineup") or 0) for item in results)
    home_recent_form_count = max([int(item.get("home_recent_form_count") or 0) for item in results] or [0])
    away_recent_form_count = max([int(item.get("away_recent_form_count") or 0) for item in results] or [0])
    previous_meetings_count = max([int(item.get("previous_meetings_count") or item.get("h2h_count") or 0) for item in results] or [0])
    managers_found = max([int(item.get("managers_found") or 0) for item in results] or [0])
    managers_with_profile_id = max([int(item.get("managers_with_profile_id") or 0) for item in results] or [0])
    odds_saved = sum(int(item.get("odds_saved") or 0) for item in results)
    provider_fetch_attempted = any(bool(item.get("provider_fetch_attempted")) for item in results)
    provider_fetch_success = any(bool(item.get("provider_fetch_success")) for item in results)
    used_cache = any(bool(item.get("used_cache")) for item in results)
    has_raw_counters = any("raw_rows_inserted" in item or "raw_rows_updated" in item for item in results)
    has_canonical_counters = any(
        "canonical_rows_inserted" in item or "canonical_rows_updated" in item for item in results
    )
    if provider_fetch_success and has_raw_counters and not (raw_rows_inserted or raw_rows_updated):
        warnings.append("RAW_WRITE_PROOF_MISSING")
    if provider_fetch_success and has_canonical_counters and not (canonical_rows_inserted or canonical_rows_updated):
        warnings.append("CANONICAL_WRITE_PROOF_MISSING")
    for item in results:
        warnings.extend(item.get("warnings") or [])
    summary = {
        "provider_fetch_attempted": provider_fetch_attempted,
        "provider_fetch_success": provider_fetch_success,
        "used_cache": used_cache,
        "raw_rows_inserted": raw_rows_inserted,
        "raw_rows_updated": raw_rows_updated,
        "canonical_rows_inserted": canonical_rows_inserted,
        "canonical_rows_updated": canonical_rows_updated,
        "lineup_team_rows_inserted": lineup_team_rows_inserted,
        "lineup_team_rows_updated": lineup_team_rows_updated,
        "lineup_player_rows_inserted": lineup_player_rows_inserted,
        "lineup_player_rows_updated": lineup_player_rows_updated,
        "player_stats_rows_inserted": player_stats_rows_inserted,
        "player_stats_rows_updated": player_stats_rows_updated,
        "recent_form_rows_inserted": recent_form_rows_inserted,
        "recent_form_rows_updated": recent_form_rows_updated,
        "previous_meetings_rows_inserted": previous_meetings_rows_inserted,
        "previous_meetings_rows_updated": previous_meetings_rows_updated,
        "manager_assignments_upserted": manager_assignments_upserted,
        "manager_profiles_inserted": manager_profiles_inserted,
        "manager_profiles_updated": manager_profiles_updated,
        "players_found": players_found,
        "starters_found": starters_found,
        "substitutes_found": substitutes_found,
        "players_with_rating": players_with_rating,
        "players_with_minutes": players_with_minutes,
        "players_without_lineup": players_without_lineup,
        "home_recent_form_count": home_recent_form_count,
        "away_recent_form_count": away_recent_form_count,
        "previous_meetings_count": previous_meetings_count,
        "managers_found": managers_found,
        "managers_with_profile_id": managers_with_profile_id,
        "odds_saved": odds_saved,
        "skipped_reasons": skipped_reasons,
        "warnings": sorted(set(warnings)),
    }
    if len(sources) == 1:
        summary["source"] = sources[0]
    elif sources:
        summary["sources"] = sources
    for prefix in ("raw_max_scraped_at", "canonical_max_updated_at"):
        befores = [item.get(f"{prefix}_before") for item in results if item.get(f"{prefix}_before")]
        afters = [item.get(f"{prefix}_after") for item in results if item.get(f"{prefix}_after")]
        summary[f"{prefix}_before"] = max(befores) if befores else None
        summary[f"{prefix}_after"] = max(afters) if afters else None
    return summary


def _is_failed_status(status: str) -> bool:
    return status in {"FAILED", "TEAM_MAPPING_REQUIRED", "MATCH_PROVIDER_MAPPING_REQUIRED", "MATCH_NOT_FOUND", "MATCH_LINEUP_REQUIRED"}
