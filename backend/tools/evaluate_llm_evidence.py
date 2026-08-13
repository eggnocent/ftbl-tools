"""Read-only Case 3 evidence-integrity observability by treatment identity."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from typing import Any

from sqlalchemy import inspect

from backend.models.database import (
    LLMMarketCandidateSnapshot,
    LLMPolicyCounterfactualSnapshot,
    SessionLocal,
    engine,
)


def _record(counter: Counter, status: str, claims: list[Any]) -> None:
    counter["signals"] += 1
    counter[f"status:{status}"] += 1
    if status != "VALID":
        counter["invalid_evidence"] += 1
    if status == "EVIDENCE_LOOKAHEAD_VIOLATION":
        counter["lookahead_violations"] += 1
    if status in {"EVIDENCE_CLAIM_MISMATCH", "EVIDENCE_INSUFFICIENT", "EVIDENCE_MISSING"}:
        counter["unsupported_claims"] += 1
    if status == "EVIDENCE_INVALID":
        counter["schema_failures"] += 1
    for claim in claims or []:
        if isinstance(claim, dict) and claim.get("claim_code"):
            counter[f"claim:{claim['claim_code']}"] += 1


def evaluate() -> dict[str, Any]:
    tables = set(inspect(engine).get_table_names())
    required = {"llm_market_candidate_snapshots", "llm_policy_counterfactual_snapshots"}
    if not required.issubset(tables):
        return {"status": "SCHEMA_NOT_READY", "missing_tables": sorted(required - tables), "treatments": {}}
    db = SessionLocal()
    try:
        counters: dict[str, Counter] = defaultdict(Counter)
        for row in db.query(LLMMarketCandidateSnapshot).all():
            treatment = row.treatment_identity_json or {}
            _record(counters[str(treatment.get("treatment_id") or "unknown")], str(row.validation_status or "UNKNOWN"), (row.assessment_json or {}).get("claims"))
        for row in db.query(LLMPolicyCounterfactualSnapshot).all():
            treatment = row.treatment_identity_json or {}
            context = row.evidence_context_json or {}
            assessment = context.get("assessment") or {}
            status = (context.get("policy") or {}).get("evidence_context_status") or "EVIDENCE_MISSING"
            _record(counters[str(treatment.get("treatment_id") or "unknown")], str(status), assessment.get("raw", assessment).get("claims"))
        return {
            "status": "DESCRIPTIVE_ONLY_SHADOW",
            "treatments": {
                treatment: {
                    **dict(counter),
                    "invalid_evidence_rate": round(counter["invalid_evidence"] / counter["signals"], 8) if counter["signals"] else None,
                    "unsupported_claim_rate": round(counter["unsupported_claims"] / counter["signals"], 8) if counter["signals"] else None,
                    "lookahead_violation_rate": round(counter["lookahead_violations"] / counter["signals"], 8) if counter["signals"] else None,
                    "schema_failure_rate": round(counter["schema_failures"] / counter["signals"], 8) if counter["signals"] else None,
                }
                for treatment, counter in counters.items()
            },
        }
    finally:
        db.close()


if __name__ == "__main__":
    print(json.dumps(evaluate(), indent=2))
