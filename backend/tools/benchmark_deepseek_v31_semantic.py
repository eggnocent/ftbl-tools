"""Benchmark V3.1 atomic semantic claims over archived PIT Evidence V2.

This is an engineering-only provider benchmark.  It registers the new identity
as SHADOW, never participates in assignment, and never writes a prediction or
market mutation.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from typing import Any, Mapping

from dotenv import load_dotenv

load_dotenv()

from backend.core.deepseek_semantic_candidate import (
    ACTIVE_V2_TREATMENT_ID,
    FAILED_V3_TREATMENT_ID,
    benchmark_summary_v31,
    load_semantic_candidate_config,
)
from backend.models.database import EvaluationTreatment, SessionLocal
from backend.services.deepseek_evaluation_service import register_treatment
from backend.services.llm_service import _candidate_semantic_assessment_v31
from backend.tools.benchmark_deepseek_v3_latency import _archived_rows, _archived_v2_result


def _validity(assessment: Mapping[str, Any], source: Mapping[str, Any]) -> dict[str, Any]:
    diagnostic = dict(assessment.get("invalid_payload_diagnostic") or {})
    raw = dict(assessment.get("raw") or {}) if not diagnostic else diagnostic
    status = str(assessment.get("validation_status") or "UNKNOWN")
    expected_ids = set(source["prompt_evidence_ids"])
    claims = [claim for claim in raw.get("claims") or [] if isinstance(claim, dict)]
    claimed_ids = {
        str(evidence_id)
        for claim in claims
        for evidence_id in claim.get("evidence_ids") or []
    }
    top_fields = {
        "subject_id", "evidence_snapshot_id", "assessment", "target_outcome",
        "reason_codes", "claims", "analysis",
    }
    claim_fields = {"claim_type", "subject", "evidence_ids", "direction", "summary"}
    raw_top_fields = set(diagnostic.get("field_names") or raw)
    claim_shapes_valid = all(
        set(claim.get("field_names") or claim) == claim_fields for claim in claims
    )
    # A VALID result has already passed the exact provider shape in
    # validate_atomic_claim_assessment; that function intentionally enriches
    # the returned copy with canonical_claims/conflict metadata afterwards.
    # For invalid-but-parseable responses the diagnostic preserves the exact
    # physical provider field names, so shape can still be assessed honestly.
    schema_valid = status == "VALID" or bool(
        diagnostic
        and raw_top_fields == top_fields
        and isinstance(raw.get("reason_codes"), list)
        and isinstance(raw.get("claims"), list)
        and (not claims or claim_shapes_valid)
        and diagnostic.get("analysis_present") is True
    )
    semantic_valid = bool(
        schema_valid and status == "VALID"
        and raw.get("assessment") in {"support", "oppose", "neutral", "unavailable"}
        and raw.get("target_outcome") == source["candidate"]["selection"]
        and raw.get("evidence_snapshot_id") == source["archived_snapshot_id"]
    )
    return {
        "schema_valid": schema_valid,
        "semantic_valid": semantic_valid,
        "evidence_refs_valid": bool(schema_valid and claimed_ids <= expected_ids),
        "claimed_evidence_ids": sorted(claimed_ids),
        "odds_leakage": not bool(source["odds_hidden"]),
        "pit_valid": True,
    }


def _result_row(
    *, source: Mapping[str, Any], assessment: Mapping[str, Any],
    trial_index: int, treatment_id: str,
) -> dict[str, Any]:
    raw = dict(assessment.get("invalid_payload_diagnostic") or assessment.get("raw") or {})
    runtime = dict(assessment.get("provider_runtime") or {})
    request = dict(runtime.get("physical_request") or {})
    return {
        "arm": "V3.1", "trial_index": trial_index,
        "archived_snapshot_id": source["archived_snapshot_id"],
        "archived_row_id": source["row_id"], "match_id": source["match_id"],
        "treatment_id": treatment_id,
        "status": assessment.get("validation_status"),
        "assessment": raw.get("assessment"), "target_outcome": raw.get("target_outcome"),
        "reason_codes": list(raw.get("reason_codes") or []),
        "physical_max_tokens": request.get("max_tokens"),
        "thinking_type": request.get("thinking_type"),
        "temperature": request.get("temperature"), "top_p": request.get("top_p"),
        "response_format": request.get("response_format"),
        "tools_enabled": request.get("tools_enabled"),
        "validation_detail": runtime.get("detail"),
        "latency_ms": runtime.get("latency_ms"),
        "input_tokens": runtime.get("prompt_tokens"),
        "completion_tokens": runtime.get("completion_tokens"),
        "reasoning_tokens": runtime.get("reasoning_tokens"),
        "finish_reason": runtime.get("finish_reason"),
        "visible_content_chars": runtime.get("visible_content_chars"),
        "provider": runtime.get("provider"), "actual_model": runtime.get("response_model"),
        "model_fingerprint": runtime.get("system_fingerprint"),
        "production_effect": False, "research_only": True,
        **_validity(assessment, source),
    }


def run_benchmark(*, snapshot_limit: int, trials_per_snapshot: int) -> dict[str, Any]:
    config = load_semantic_candidate_config()
    treatment = config["treatment"]
    db = SessionLocal()
    try:
        v2 = db.query(EvaluationTreatment).filter_by(
            treatment_id=ACTIVE_V2_TREATMENT_ID,
        ).one_or_none()
        v3 = db.query(EvaluationTreatment).filter_by(
            treatment_id=FAILED_V3_TREATMENT_ID,
        ).one_or_none()
        candidate = register_treatment(db, treatment["identity"])
        if candidate.state != "SHADOW" or candidate.approved_treatment_id is not None:
            raise ValueError("V31_RESEARCH_CANDIDATE_NOT_SHADOW")
        db.commit()
        sources = _archived_rows(db, limit=snapshot_limit)
        if not sources:
            raise ValueError("NO_PIT_VALID_ARCHIVED_V2_EVIDENCE_SNAPSHOT")
        rows: list[dict[str, Any]] = []
        v2_rows = [_archived_v2_result(source) for source in sources]
        for source in sources:
            for trial in range(1, trials_per_snapshot + 1):
                assessment = _candidate_semantic_assessment_v31(
                    candidate=source["candidate"], evidence_snapshot=source["snapshot"],
                    use_case="1x2_context", model="deepseek-v4-flash", priority="P3",
                    config=config,
                )
                rows.append(_result_row(
                    source=source, assessment=assessment, trial_index=trial,
                    treatment_id=treatment["treatment_id"],
                ))
        summary = benchmark_summary_v31(
            rows, v2_rows=v2_rows,
            minimum_unique_snapshots=int(config["minimum_unique_snapshots"]),
            minimum_valid_pairs=int(config["minimum_valid_pairs"]),
        )
        return {
            "benchmark_version": "deepseek_v3_1_semantic_benchmark_v1",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "research_only": True, "production_effect": False,
            "active_v2": {
                "treatment_id": ACTIVE_V2_TREATMENT_ID,
                "state": v2.state if v2 else "UNREGISTERED",
                "unchanged": True,
            },
            "failed_v3": {
                "treatment_id": FAILED_V3_TREATMENT_ID,
                "state": v3.state if v3 else "UNREGISTERED",
                "unchanged": True,
                "reference_schema_valid_rate": 1.0,
                "reference_semantic_valid_rate": 0.0,
                "reference_trial_n": 3,
            },
            "v3_1_candidate": {
                "treatment_id": treatment["treatment_id"],
                "state": candidate.state,
                "production_assignment_allowed": False,
                "approval": None,
            },
            "physical_request_contract": {
                "provider": "deepseek", "model": "deepseek-v4-flash",
                "thinking_type": "disabled", "reasoning_effort_policy": "disabled",
                "physical_max_tokens": 512, "temperature": 0.1, "top_p": 0.9,
                "response_format": "json_object", "stream": False, "tools_enabled": False,
                "thinking_headroom_applied": False,
            },
            "snapshot_inventory": {
                "usable_unique_snapshots": len(sources),
                "snapshot_ids": [source["archived_snapshot_id"] for source in sources],
                "cross_match_generalization_limited": len(sources) < int(config["minimum_unique_snapshots"]),
            },
            "summary": summary, "results": rows, "archived_v2_results": v2_rows,
            "pricing": {"status": "COST_PRICING_UNKNOWN", "estimated_cost": None},
            "recommendation": summary["recommendation"],
            "recommendation_reasons": summary["recommendation_reasons"],
        }
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot-limit", type=int, default=5)
    parser.add_argument("--trials-per-snapshot", type=int, default=5)
    args = parser.parse_args()
    print(json.dumps(run_benchmark(
        snapshot_limit=max(1, args.snapshot_limit),
        trials_per_snapshot=max(1, args.trials_per_snapshot),
    ), indent=2, sort_keys=True, default=str))


if __name__ == "__main__":
    main()
