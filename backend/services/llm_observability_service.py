"""Case 6 persistence, reporting, and Case 5 cost-quality join.

All writes are append-only audits.  This module deliberately has no imports
from prediction selection, market economics, or promotion transitions.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from backend.core.llm_observability import aggregate_attempts, operational_report, safe_metadata
from backend.models.database import LLMLogicalCallAudit, LLMPredictionObservabilityAudit, LLMProviderAttemptAudit, LLMMarketCandidateSnapshot


def _dt(value: Any) -> datetime:
    if isinstance(value, datetime): return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)


def _total(rows: list[Mapping[str, Any]], key: str) -> int | None:
    values = [int(row[key]) for row in rows if isinstance(row.get(key), int)]
    return sum(values) if values else None


def persist_budget_observability(db, *, budget_snapshot: Mapping[str, Any] | None,
                                 treatment_identity: Mapping[str, Any] | None,
                                 preserve_prediction_treatment: bool = False) -> None:
    """Persist/reconcile an observational prediction budget; no decision state mutates.

    Attempts and logical calls are append-only.  The one prediction aggregate is
    intentionally reconciled because an asynchronous consensus probe completes
    after the canonical response has already been published.
    """
    if not budget_snapshot or not budget_snapshot.get("prediction_id"): return
    prediction_id = str(budget_snapshot["prediction_id"])
    treatment_id = (treatment_identity or {}).get("treatment_id")
    from backend.core.deepseek_compliance import compliance_audit_snapshot
    compliance = compliance_audit_snapshot(treatment_id=treatment_id)
    attempts = list(budget_snapshot.get("attempts") or [])
    for attempt in attempts:
        if not attempt.get("attempt_id") or db.query(LLMProviderAttemptAudit.id).filter_by(attempt_id=attempt["attempt_id"]).first():
            continue
        _attempt_treatment_id = attempt.get("treatment_id") or treatment_id
        db.add(LLMProviderAttemptAudit(
            attempt_id=attempt["attempt_id"], logical_call_id=str(attempt["logical_id"]), prediction_id=prediction_id,
            match_id=budget_snapshot.get("match_id"), treatment_id=_attempt_treatment_id, purpose=str(attempt.get("purpose") or "legacy_fallback"),
            provider=attempt.get("provider"), requested_model=attempt.get("requested_model"), actual_model=attempt.get("provider_model"),
            model_fingerprint=attempt.get("provider_fingerprint"), started_at=_dt(attempt["started_at"]),
            completed_at=_dt(attempt["completed_at"]) if attempt.get("completed_at") else None,
            latency_ms=attempt.get("latency_ms"), status=str(attempt.get("status") or "UNKNOWN"), http_status=attempt.get("http_status"),
            input_tokens=attempt.get("input_tokens"), output_tokens=attempt.get("output_tokens"), reasoning_tokens=attempt.get("reasoning_tokens"),
            cached_input_tokens=attempt.get("cached_input_tokens"), cache_hit=attempt.get("cache_hit"), estimated_cost=attempt.get("estimated_cost"),
            currency=str(attempt.get("currency") or "USD"), pricing_version=attempt.get("pricing_version"), pricing_status=attempt.get("pricing_status"),
            retry_index=max(0, int(attempt.get("provider_attempt") or 1) - 1), error_class=attempt.get("error_class"),
            metadata_json=safe_metadata({key: attempt.get(key) for key in (
                "priority", "price_snapshot", "cache_miss_tokens", "prompt_chars", "prompt_bytes",
                "evidence_item_count_sent", "raw_evidence_count", "derived_evidence_count", "context_only_count",
                "candidate_count", "evidence_snapshot_id", "candidate_evaluation_id",
                "transport_protocol", "late_response", "late_by_ms",
            )} | {"compliance": compliance}),
        ))
    for logical in budget_snapshot.get("logical_calls") or []:
        if db.query(LLMLogicalCallAudit.id).filter_by(logical_call_id=logical["logical_call_id"]).first(): continue
        _logical_treatment_id = (logical.get("metadata") or {}).get("treatment_id") or treatment_id
        db.add(LLMLogicalCallAudit(
            logical_call_id=logical["logical_call_id"], prediction_id=prediction_id, match_id=budget_snapshot.get("match_id"),
            treatment_id=_logical_treatment_id, purpose=logical["purpose"], started_at=_dt(logical["started_at"]),
            completed_at=_dt(logical["completed_at"]) if logical.get("completed_at") else None,
            total_attempts=logical["total_attempts"], retry_count=logical["retry_count"], total_latency_ms=logical.get("total_latency_ms"),
            end_to_end_latency_ms=logical.get("end_to_end_latency_ms"), total_input_tokens=logical.get("total_input_tokens"),
            total_output_tokens=logical.get("total_output_tokens"), total_reasoning_tokens=logical.get("total_reasoning_tokens"),
            total_estimated_cost=logical.get("total_estimated_cost"), final_status=logical["final_status"],
            budget_outcome=logical.get("budget_outcome"), metadata_json=safe_metadata({"priority": logical.get("priority"),
                                                                                          **dict(logical.get("metadata") or {}), "compliance": compliance}),
        ))
    aggregate = aggregate_attempts(attempts)
    errors = aggregate["error_breakdown"]
    _research_purposes = {"consensus_probe", "v32_shadow_mirror"}
    production_attempts = [row for row in attempts if row.get("purpose") not in _research_purposes]
    probe_attempts = [row for row in attempts if row.get("purpose") in _research_purposes]
    production_cost = aggregate_attempts(production_attempts).get("total_estimated_cost")
    probe_cost = aggregate_attempts(probe_attempts).get("total_estimated_cost")
    aggregate_json = safe_metadata({
        **dict(budget_snapshot), "compliance": compliance,
        "cost_isolation": {
            "production_support_cost": production_cost,
            "research_probe_cost": probe_cost,
            "production_support_attempts": len(production_attempts),
            "research_probe_attempts": len(probe_attempts),
        },
    })
    values = {
        "match_id": budget_snapshot.get("match_id"), "treatment_id": treatment_id,
        "total_logical_calls": len(budget_snapshot.get("logical_calls") or []), "total_provider_attempts": len(attempts),
        "total_input_tokens": aggregate["total_input_tokens"], "total_output_tokens": aggregate["total_output_tokens"],
        "total_reasoning_tokens": aggregate["total_reasoning_tokens"], "total_estimated_cost": aggregate["total_estimated_cost"],
        "llm_wall_clock_ms": budget_snapshot.get("cumulative_latency_ms"),
        "provider_failures": sum(v for key, v in errors.items() if str(key).startswith("PROVIDER_")),
        "schema_failures": errors.get("SCHEMA_INVALID", 0), "evidence_failures": errors.get("EVIDENCE_INVALID", 0),
        "budget_skips": budget_snapshot.get("budget_exhausted_count", 0), "probe_skips": budget_snapshot.get("skipped_experiment_count", 0),
        "deferred_operations": budget_snapshot.get("deadline_aborted_count", 0),
        "cost_soft_limit_exceeded": bool(budget_snapshot.get("cost_soft_limit_exceeded")), "aggregate_json": aggregate_json,
    }
    summary = db.query(LLMPredictionObservabilityAudit).filter_by(prediction_id=prediction_id).one_or_none()
    if summary is None:
        db.add(LLMPredictionObservabilityAudit(prediction_id=prediction_id, **values))
    else:
        if preserve_prediction_treatment:
            values.pop("treatment_id", None)
        for key, value in values.items():
            setattr(summary, key, value)


def observability_dashboard(db) -> dict[str, Any]:
    attempts = [{"attempt_id": row.attempt_id, "treatment_id": row.treatment_id, "purpose": row.purpose,
                 "provider_model": f"{row.provider or 'unknown'}:{row.actual_model or row.requested_model or 'unknown'}",
                 "status": row.status, "latency_ms": row.latency_ms, "estimated_cost": row.estimated_cost,
                 "input_tokens": row.input_tokens, "output_tokens": row.output_tokens, "reasoning_tokens": row.reasoning_tokens,
                 "cached_input_tokens": row.cached_input_tokens, "error_class": row.error_class}
                for row in db.query(LLMProviderAttemptAudit).all()]
    logical = [{"logical_call_id": row.logical_call_id, "purpose": row.purpose, "latency_ms": row.end_to_end_latency_ms,
                "status": row.final_status} for row in db.query(LLMLogicalCallAudit).all()]
    predictions = [{"prediction_id": row.prediction_id, "llm_wall_clock_ms": row.llm_wall_clock_ms,
                    "total_estimated_cost": row.total_estimated_cost} for row in db.query(LLMPredictionObservabilityAudit).all()]
    report = operational_report(attempts, logical, predictions)
    candidates = db.query(LLMMarketCandidateSnapshot).all()
    statuses = [str(row.validation_status or "UNKNOWN") for row in candidates]
    n = len(statuses)
    referenced = 0; valid_claims = 0; sent = 0
    for row in candidates:
        assessment, evidence = row.assessment_json or {}, row.evidence_snapshot_json or {}
        claims = assessment.get("claims") or []
        referenced += sum(len(claim.get("evidence_ids") or []) for claim in claims if isinstance(claim, dict))
        valid_claims += len(claims) if row.validation_status == "VALID" else 0
        sent += len(evidence.get("items") or evidence.get("evidence_items") or [])
    report["assessment_quality"] = {
        "n": n,
        "unsupported_claim_rate": sum(status in {"EVIDENCE_INSUFFICIENT", "EVIDENCE_CLAIM_MISMATCH"} for status in statuses) / n if n else None,
        "invalid_evidence_rate": sum(status in {"EVIDENCE_INVALID", "EVIDENCE_LOOKAHEAD_VIOLATION"} for status in statuses) / n if n else None,
        "lookahead_violation_rate": sum(status == "EVIDENCE_LOOKAHEAD_VIOLATION" for status in statuses) / n if n else None,
        "candidate_mismatch_rate": sum(status == "LLM_MARKET_MUTATION_VIOLATION" for status in statuses) / n if n else None,
        "unavailable_assessment_rate": sum(status not in {"VALID"} for status in statuses) / n if n else None,
        "evidence_items_sent": sent, "evidence_referenced_by_model": referenced, "valid_claims_produced": valid_claims,
        "evidence_reference_rate": referenced / sent if sent else None,
        "note": "evidence reference rate is descriptive and is not a predictive-quality claim",
    }
    return report


def cost_quality_join(*, case5_reports: Mapping[str, Mapping[str, Any]], dashboard: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Descriptive Case 5/6 join; intentionally no composite or promotion output."""
    by_treatment = dashboard.get("by_treatment") or {}
    rows = []
    for treatment_id, report in case5_reports.items():
        ops = by_treatment.get(treatment_id, {})
        predictive = report.get("predictive") or {}; economic = report.get("economic") or {}
        rows.append({"treatment_id": treatment_id, "incremental_log_loss_delta": report.get("incremental_log_loss_delta"),
                     "observed_roi": economic.get("roi"), "cost_per_1000_predictions": (ops.get("total_estimated_cost") or 0) * 1000 / max(1, report.get("integrity", {}).get("eligible_rows", 0)),
                     "p95_attempt_latency_ms": (ops.get("attempt_latency") or {}).get("p95"),
                     "provider_failure_rate": 1 - (ops.get("provider_success_rate") or 1),
                     "predictive_log_loss": predictive.get("log_loss"), "note": "descriptive trade-off only; no composite score or promotion decision"})
    return rows


def retention_policy() -> dict[str, Any]:
    return {"raw_attempt_retention_days": int(__import__("os").getenv("LLM_RAW_ATTEMPT_RETENTION_DAYS", "90")),
            "long_lived": ["llm_prediction_observability_audits", "llm_logical_call_audits", "treatment_promotion_decisions"],
            "action": "report eligible raw records; deletion requires a separately approved retention job"}
