"""Read-only daily integrity/coverage report for frozen shadow collection."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import date, datetime
from typing import Any, Iterable, Mapping

from backend.core.llm_observability import percentile
from backend.core.shadow_collection import load_collection_config
from backend.models.database import (
    LLMMarketCandidateSnapshot, LLMPolicyCounterfactualSnapshot,
    LLMPredictionObservabilityAudit, Match, SessionLocal,
)


def _health(rows: Iterable[Mapping[str, Any]], attempts: Iterable[Mapping[str, Any]], *, treatment_id: str) -> dict[str, Any]:
    rows, attempts = list(rows), list(attempts)
    assigned = [row for row in rows if (row.get("shadow_collection") or {}).get("assigned")]
    exclusion = Counter(str(row.get("exclusion_reason") or "UNKNOWN") for row in assigned if not row.get("evaluation_eligible"))
    statuses = Counter(str((row.get("shadow_collection") or {}).get("llm_status") or "UNAVAILABLE") for row in assigned)
    settled = sum(bool(row.get("settled")) for row in assigned)
    contamination: dict[str, list[str]] = {}
    fields = ("provider", "model", "model_fingerprint", "prompt_version", "schema_version", "policy_version",
              "evidence_mode", "odds_mode", "thinking_mode", "feature_snapshot_version", "market_policy_version")
    for field in fields:
        values = sorted({str((row.get("observed_treatment_identity") or {}).get(field)) for row in assigned
                         if (row.get("observed_treatment_identity") or {}).get(field) not in (None, "")})
        if len(values) > 1:
            contamination[field] = values
    attempt_costs = [row.get("total_estimated_cost") for row in attempts]
    latency = [row.get("llm_wall_clock_ms") for row in attempts]
    return {
        "report_type": "SHADOW_COLLECTION_HEALTH", "treatment_id": treatment_id,
        "promotion_claim": False,
        "assigned_predictions": len(assigned), "pit_eligible": sum(bool(row.get("evaluation_eligible")) for row in assigned),
        "pit_excluded": sum(not bool(row.get("evaluation_eligible")) for row in assigned),
        "exclusion_reasons": dict(exclusion),
        "llm_successful": statuses.get("AVAILABLE", 0), "llm_unavailable": sum(v for k, v in statuses.items() if k != "AVAILABLE"),
        "provider_failure": sum(v for k, v in statuses.items() if k in {"UNAVAILABLE", "CIRCUIT_OPEN"}),
        "schema_failure": statuses.get("SCHEMA_INVALID", 0), "evidence_invalid": sum(v for k, v in exclusion.items() if k.startswith("EVIDENCE_")),
        "treatment_counts": {treatment_id: len(assigned)}, "settled_count": settled,
        "pending_settlement_count": len(assigned) - settled,
        "shadow_purity_violations": sum(str(row.get("integrity_status")) == "SHADOW_PURITY_VIOLATION" for row in assigned),
        "cost": {"known_total": round(sum(float(v) for v in attempt_costs if isinstance(v, (int, float))), 10) if any(isinstance(v, (int, float)) for v in attempt_costs) else None,
                 "unknown_prediction_count": sum(v is None for v in attempt_costs)},
        "p95_latency_ms": percentile(latency, .95),
        "treatment_contamination": {"status": "TREATMENT_CONTAMINATION_DETECTED" if contamination else "VALID", "fields": contamination},
    }


def _missingness(rows: Iterable[Mapping[str, Any]], candidates: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows, candidates = list(rows), list(candidates); n = len(rows)
    def rate(count: int) -> float | None: return round(count / n, 8) if n else None
    evidence_missing = lineup_missing = odds_missing = 0
    for row in rows:
        evidence = row.get("evidence_snapshot") or {}
        items = evidence.get("items") or []
        evidence_missing += int(not items)
        lineup_items = [item for item in items if str(item.get("path", "")).startswith("lineup.")]
        lineup_missing += int(not lineup_items or any(not item.get("observed_at") for item in lineup_items))
        odds_items = [item for item in items if item.get("semantic_type") == "odds_quote"]
        odds_missing += int(not odds_items or any(item.get("availability_status") != "available" for item in odds_items))
    candidate_missing = sum(not row.get("candidate_economics") for row in rows)
    outcome_missing = sum(not row.get("settled") for row in rows)
    closing_missing = sum(not row.get("closing_quote") for row in candidates)
    return {"n_assigned": n, "evidence_categories_missing_rate": rate(evidence_missing),
            "lineup_provenance_missing_rate": rate(lineup_missing),
            "teamstats_pit_provenance_unknown_rate": rate(sum(row.get("teamstats_pit_status") == "PIT_PROVENANCE_UNKNOWN" for row in rows)),
            "odds_snapshot_missing_rate": rate(odds_missing), "candidate_economics_missing_rate": rate(candidate_missing),
            "outcome_settlement_missing_rate": rate(outcome_missing),
            "closing_quote_missing_rate": round(closing_missing / len(candidates), 8) if candidates else None,
            "closing_line_policy": "unavailable unless stored from a point-in-time reliable closing source"}


def report(treatment_id: str | None = None, *, day: date | None = None) -> dict[str, Any]:
    """Return one UTC-day operational report; never a promotion report."""
    config = load_collection_config(); treatment_id = treatment_id or config["primary_treatment"]["treatment_id"]
    day = day or datetime.utcnow().date()
    db = SessionLocal()
    try:
        rows = []
        query = db.query(LLMPolicyCounterfactualSnapshot, Match).join(Match, Match.id == LLMPolicyCounterfactualSnapshot.match_id)
        for snapshot, match in query:
            if snapshot.generated_at.date() != day:
                continue
            integrity = snapshot.integrity_json or {}; collection = integrity.get("shadow_collection") or {}
            if (snapshot.treatment_identity_json or {}).get("treatment_id") != treatment_id: continue
            context = (snapshot.evidence_context_json or {}).get("assessment") or {}
            rows.append({"shadow_collection": collection, "evaluation_eligible": bool(snapshot.eligible) and integrity.get("evaluation_eligible") is True,
                         "exclusion_reason": snapshot.exclusion_reason or integrity.get("shadow_collection_exclusion"),
                         "settled": match.status == "finished" and match.home_score is not None and match.away_score is not None,
                         "observed_treatment_identity": collection.get("observed_treatment_identity"),
                         "integrity_status": integrity.get("status"), "teamstats_pit_status": integrity.get("pit_provenance_status"),
                         "evidence_snapshot": context.get("evidence_snapshot") or {}, "candidate_economics": bool(snapshot.entry_odds),})
        aggregates = [{"total_estimated_cost": row.total_estimated_cost, "llm_wall_clock_ms": row.llm_wall_clock_ms}
                      for row in db.query(LLMPredictionObservabilityAudit).filter_by(treatment_id=treatment_id)
                      if row.created_at.date() == day]
        # JSON equality is backend-specific, so filter immutable treatment IDs
        # after retrieval rather than relying on dialect-specific JSON operators.
        candidates = [{"closing_quote": bool((row.assessment_json or {}).get("clv_closing_odds") or (row.assessment_json or {}).get("clv_closing_line"))}
                      for row in db.query(LLMMarketCandidateSnapshot)
                      if (row.treatment_identity_json or {}).get("treatment_id") == treatment_id]
        return {"generated_at": datetime.utcnow().isoformat() + "Z", "reporting_date": day.isoformat(),
                "health": _health(rows, aggregates, treatment_id=treatment_id),
                "data_completeness": _missingness(rows, candidates), "interim_restrictions": "No promotion, ROI, or tuning decision may be made from this report."}
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Read-only DeepSeek shadow collection health report")
    parser.add_argument("--treatment-id")
    parser.add_argument("--date", help="UTC report date (YYYY-MM-DD); defaults to today")
    args = parser.parse_args()
    print(json.dumps(report(args.treatment_id, day=date.fromisoformat(args.date) if args.date else None), indent=2, default=str))
