"""Read-only operational health report for the production early canary."""
from __future__ import annotations

import argparse
import json
from statistics import mean
from typing import Any

from backend.core.production_early_canary import load_production_canary_config
from backend.models.database import (
    EvaluationTreatment,
    LLMProductionCanarySnapshot,
    LLMProviderAttemptAudit,
    SessionLocal,
)


def _percentile(values: list[float], quantile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = (len(ordered) - 1) * quantile
    lower, upper = int(index), min(int(index) + 1, len(ordered) - 1)
    weight = index - lower
    return round(ordered[lower] * (1 - weight) + ordered[upper] * weight, 3)


def _best_bet_identity(value: dict[str, Any] | None) -> tuple[Any, ...] | None:
    """Compare selector identity, not arm-specific serialization detail."""
    if not value:
        return None
    return value.get("market"), value.get("selection")


def build_health_report(db, treatment_id: str) -> dict[str, Any]:
    rows = db.query(LLMProductionCanarySnapshot).filter_by(treatment_id=treatment_id).all()
    prediction_ids = {row.prediction_id for row in rows if row.prediction_id}
    correlated_attempts = (
        db.query(LLMProviderAttemptAudit).filter(LLMProviderAttemptAudit.prediction_id.in_(prediction_ids)).all()
        if prediction_ids else []
    )
    attempts = [row for row in correlated_attempts if row.treatment_id == treatment_id]
    critical_attempts = [row for row in attempts if row.purpose == "1x2_context"]
    legacy_attempts = [row for row in correlated_attempts if row.purpose == "canonical_turn1"]
    canary = [row for row in rows if row.assigned_arm == "CANARY"]
    control = [row for row in rows if row.assigned_arm == "CONTROL"]
    temporal_expired = [
        row for row in rows
        if (row.integrity_json or {}).get("exposure_reason") == "KICKOFF_DEADLINE_EXPIRED"
        or row.fallback_reason == "KICKOFF_DEADLINE_EXPIRED"
    ]
    eligible_canary = [
        row for row in canary
        if (row.integrity_json or {}).get("treatment_eligible", True) is True
    ]
    successful = [row for row in canary if row.status == "CANARY_APPLIED"]
    fallback = [row for row in canary if row.status != "CANARY_APPLIED"]
    attempted_no_mutation = [
        row for row in canary
        if (row.integrity_json or {}).get("treatment_exposure") == "ATTEMPTED_NO_MUTATION"
    ]
    evidence_insufficient_after_provider = [
        row for row in attempted_no_mutation
        if (row.integrity_json or {}).get("exposure_reason") == "EVIDENCE_INSUFFICIENT"
    ]
    deltas = [
        abs(float((row.integrity_json or {}).get("applied_delta") or 0.0))
        for row in successful
    ]
    best_changed = 0
    for row in successful:
        base_json, treatment_json = row.control_json or {}, row.treatment_json or {}
        base = base_json.get("published_best_bet") or base_json.get("best_bet")
        treatment = treatment_json.get("published_best_bet") or treatment_json.get("best_bet")
        if _best_bet_identity(base) != _best_bet_identity(treatment):
            best_changed += 1
    treatment = db.query(EvaluationTreatment).filter_by(treatment_id=treatment_id).one_or_none()
    costs = [float(row.estimated_cost) for row in attempts if row.estimated_cost is not None]
    latencies = [float(row.latency_ms) for row in critical_attempts if row.latency_ms is not None]
    legacy_latencies = [float(row.latency_ms) for row in legacy_attempts if row.latency_ms is not None]
    reasons: dict[str, int] = {}
    for row in fallback:
        key = str(row.fallback_reason or "UNAVAILABLE")
        reasons[key] = reasons.get(key, 0) + 1
    return {
        "treatment_id": treatment_id,
        "rollout_state": treatment.state if treatment else "UNREGISTERED",
        "scientific_evaluation_status": treatment.scientific_evaluation_status if treatment else None,
        "promotion_decision": treatment.promotion_decision if treatment else None,
        "risk_label": treatment.early_promotion_risk_label if treatment else None,
        "kill_switch_active": bool(treatment.kill_switch_active) if treatment else None,
        "unique_assigned_matches": len({row.match_id for row in rows}),
        "prediction_observations": len(rows),
        "canary_observations": len(canary), "control_observations": len(control),
        "canary_assigned": len(canary), "control_assigned": len(control),
        "assigned_canary_count": len(canary),
        "eligible_canary_count": len(eligible_canary),
        "provider_attempted_count": len(critical_attempts),
        "attempted_no_mutation_count": len(attempted_no_mutation),
        "evidence_insufficient_after_provider_count": len(evidence_insufficient_after_provider),
        "treatment_applied_count": len(successful),
        "temporal_expired_count": len(temporal_expired),
        "deepseek_success": len(successful), "fallback_python": len(fallback),
        "provider_failure": sum(1 for row in attempts if row.error_class and str(row.error_class).startswith("PROVIDER_")),
        "evidence_failure": sum(value for key, value in reasons.items() if "EVIDENCE" in key),
        "probability_mutation_count": sum(1 for value in deltas if value > 0),
        "best_bet_changed_count": best_changed,
        "mean_probability_delta": round(mean(deltas), 8) if deltas else None,
        "max_probability_delta": round(max(deltas), 8) if deltas else None,
        "treatment_identity_drift": sum(value for key, value in reasons.items() if "IDENTITY" in key or "FINGERPRINT" in key),
        "integrity_violation": sum(value for key, value in reasons.items() if "INTEGRITY" in key or "NORMALIZATION" in key),
        "fallback_reasons": reasons,
        "evidence_regimes": {
            regime: sum(1 for row in rows if (row.integrity_json or {}).get("evidence_regime") == regime)
            for regime in ("corroborative_only", "novel_context_present", "neutral", "unavailable")
        },
        "provider_attempts": len(attempts),
        "current_treatment_critical_latency": {
            "treatment_id": treatment_id, "purpose": "1x2_context",
            "n": len(latencies), "p50_ms": _percentile(latencies, .50),
            "p95_ms": _percentile(latencies, .95),
            "mean_ms": round(mean(latencies), 3) if latencies else None,
        },
        "historical_legacy_latency": {
            "purpose": "canonical_turn1", "n": len(legacy_latencies),
            "p50_ms": _percentile(legacy_latencies, .50),
            "p95_ms": _percentile(legacy_latencies, .95),
            "mean_ms": round(mean(legacy_latencies), 3) if legacy_latencies else None,
        },
        "p95_provider_latency_ms": _percentile(latencies, .95),
        "total_estimated_cost_usd": round(sum(costs), 8) if costs else None,
        "cost_unknown_attempts": sum(1 for row in attempts if row.estimated_cost is None),
        "real_money_execution": False,
        "claim": "Operational canary health; not a scientific PASS or profit claim.",
    }


def report(treatment_id: str | None = None) -> dict[str, Any]:
    treatment_id = treatment_id or load_production_canary_config()["treatment"]["treatment_id"]
    db = SessionLocal()
    try:
        return build_health_report(db, treatment_id)
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Production early-canary operational health")
    parser.add_argument("--treatment-id")
    args = parser.parse_args()
    print(json.dumps(report(args.treatment_id), indent=2, default=str))
