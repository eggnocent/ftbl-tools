"""Benchmark V3.2 compact treatments without production publication."""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from dotenv import load_dotenv

load_dotenv()

from backend.core.deepseek_compact_candidate import (
    ACTIVE_V2_TREATMENT_ID,
    FAILED_V3_TREATMENT_ID,
    FAILED_V31_TREATMENT_ID,
    candidate_identity_for_cap,
    classify_benchmark_response,
    compact_cap_report,
    load_compact_candidate_config,
)
from backend.core.llm_evidence import compact_semantic_evidence, evidence_sufficiency
from backend.models.database import EvaluationTreatment, LLMPolicyCounterfactualSnapshot, SessionLocal
from backend.services.deepseek_evaluation_service import register_treatment
from backend.services.llm_service import _candidate_compact_assessment_v32
from backend.tools.benchmark_deepseek_v3_latency import _archived_v2_result


def _repository_snapshot_references() -> set[str]:
    """Find archived snapshot references; reports are not treated as payloads."""
    references: set[str] = set()
    for path in Path("reports").glob("*.json"):
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue

        def visit(value: Any, key: str | None = None) -> None:
            if isinstance(value, dict):
                for child_key, child in value.items():
                    visit(child, child_key)
            elif isinstance(value, list):
                for child in value:
                    visit(child, key)
            elif key in {"archived_snapshot_id", "snapshot_ids"} and isinstance(value, str):
                references.add(value)

        visit(payload)
    return references


def _archived_inventory(db) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows = (
        db.query(LLMPolicyCounterfactualSnapshot)
        .order_by(LLMPolicyCounterfactualSnapshot.generated_at.desc())
        .all()
    )
    inventory = {
        "counterfactual_rows": len(rows), "embedded_evidence_snapshot_rows": 0,
        "pit_valid_rows": 0, "evaluation_eligible_rows": 0,
        "evidence_v2_eligible_rows": 0,
    }
    sources: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        integrity = dict(row.integrity_json or {})
        pit_valid = bool(
            integrity.get("snapshot_point_in_time_valid") is True
            and integrity.get("lookahead_violation") is not True
        )
        if pit_valid:
            inventory["pit_valid_rows"] += 1
        if integrity.get("evaluation_eligible") is True:
            inventory["evaluation_eligible_rows"] += 1
        assessment = dict((row.evidence_context_json or {}).get("assessment") or {})
        snapshot = dict(assessment.get("evidence_snapshot") or {})
        snapshot_id = snapshot.get("evidence_snapshot_id")
        if not snapshot_id:
            continue
        inventory["embedded_evidence_snapshot_rows"] += 1
        if not pit_valid or integrity.get("evaluation_eligible") is not True:
            continue
        if snapshot.get("mode") != "grounded_context_v2" or snapshot.get("odds_mode") != "blinded":
            continue
        composition = evidence_sufficiency(
            snapshot, use_case="1x2_context", min_items=2, min_semantic_categories=2,
        )
        if composition.get("provider_eligible") is not True:
            continue
        inventory["evidence_v2_eligible_rows"] += 1
        if str(snapshot_id) in seen:
            continue
        raw = dict(assessment.get("raw") or {})
        target = raw.get("target_outcome") or (row.baseline_json or {}).get("prediction")
        if target not in {"Home", "Draw", "Away"}:
            continue
        prompt_items = compact_semantic_evidence(snapshot, use_case="1x2_context")
        source = {
            "row_id": row.id, "match_id": row.match_id,
            "archived_snapshot_id": str(snapshot_id), "snapshot": snapshot,
            "candidate": {
                "subject_id": raw.get("subject_id") or f"archived:{row.id}:1x2_context",
                "market": "1x2_context", "selection": target,
                "python_probabilities": {
                    "home": (row.baseline_json or {}).get("home_prob"),
                    "draw": (row.baseline_json or {}).get("draw_prob"),
                    "away": (row.baseline_json or {}).get("away_prob"),
                },
                "evidence_snapshot_id": str(snapshot_id),
            },
            "archived_assessment": assessment,
            "archived_treatment_id": (row.treatment_identity_json or {}).get("treatment_id"),
            "prompt_evidence_ids": sorted(str(item["evidence_id"]) for item in prompt_items),
            "odds_hidden": all(item.get("role") != "ECONOMIC_HIDDEN" for item in prompt_items),
            "pit_valid": True,
        }
        sources.append(source)
        seen.add(str(snapshot_id))
    repository_refs = _repository_snapshot_references()
    inventory.update({
        "unique_evidence_v2_snapshots": len(sources),
        "unique_matches": len({source["match_id"] for source in sources}),
        "repository_snapshot_references": len(repository_refs),
        "repository_benchmarkable_snapshot_payloads": 0,
        "all_unique_snapshot_ids": sorted({
            *repository_refs, *(source["archived_snapshot_id"] for source in sources),
        }),
    })
    return sources, inventory


def _validity(assessment: Mapping[str, Any], source: Mapping[str, Any]) -> dict[str, Any]:
    status = str(assessment.get("validation_status") or "UNKNOWN")
    diagnostic = dict(assessment.get("invalid_payload_diagnostic") or {})
    provider_payload = dict(assessment.get("provider_payload") or {})
    raw = provider_payload if status == "VALID" else diagnostic
    expected_ids = set(source["prompt_evidence_ids"])
    claims = [claim for claim in raw.get("claims") or [] if isinstance(claim, dict)]
    claimed_ids = {
        str(evidence_id) for claim in claims for evidence_id in claim.get("evidence_ids") or []
    }
    top_fields = {"assessment", "target_outcome", "claims"}
    claim_fields = {"claim_type", "subject", "evidence_ids", "direction"}
    schema_valid = status == "VALID" or bool(
        diagnostic
        and set(diagnostic.get("field_names") or []) == top_fields
        and all(set(claim.get("field_names") or claim) == claim_fields for claim in claims)
    )
    evidence_valid = bool(schema_valid and claimed_ids <= expected_ids)
    semantic_valid = bool(
        status == "VALID" and schema_valid and evidence_valid
        and raw.get("target_outcome") == source["candidate"]["selection"]
    )
    return {
        "schema_valid": schema_valid, "semantic_valid": semantic_valid,
        "evidence_valid": evidence_valid, "claimed_evidence_ids": sorted(claimed_ids),
        "odds_leakage": not bool(source["odds_hidden"]),
        "pit_valid": bool(source["pit_valid"]),
    }


def _result_row(
    *, source: Mapping[str, Any], assessment: Mapping[str, Any],
    cap: int, trial_index: int, treatment_id: str,
) -> dict[str, Any]:
    runtime = dict(assessment.get("provider_runtime") or {})
    request = dict(runtime.get("physical_request") or {})
    raw = dict(assessment.get("provider_payload") or {})
    validity = _validity(assessment, source)
    finish_reason = runtime.get("finish_reason")
    classification = classify_benchmark_response(
        finish_reason=finish_reason,
        schema_valid=validity["schema_valid"],
        semantic_valid=validity["semantic_valid"],
        evidence_valid=validity["evidence_valid"],
    )
    completion_tokens = runtime.get("completion_tokens")
    return {
        "arm": "V3.2", "trial_index": trial_index,
        "archived_snapshot_id": source["archived_snapshot_id"],
        "archived_row_id": source["row_id"], "match_id": source["match_id"],
        "treatment_id": treatment_id, "physical_max_tokens": request.get("max_tokens", cap),
        "status": assessment.get("validation_status"), "classification": classification,
        "assessment": raw.get("assessment"), "target_outcome": raw.get("target_outcome"),
        "finish_reason": finish_reason,
        "input_tokens": runtime.get("prompt_tokens"),
        "completion_tokens": completion_tokens,
        # For non-thinking V3.2 provider completion usage is the only available
        # visible-token measure; no hidden reasoning-token field was emitted.
        "visible_tokens": completion_tokens,
        "reasoning_tokens": runtime.get("reasoning_tokens"),
        "visible_content_chars": runtime.get("visible_content_chars"),
        "latency_ms": runtime.get("latency_ms"),
        "thinking_type": request.get("thinking_type"),
        "temperature": request.get("temperature"), "top_p": request.get("top_p"),
        "response_format": request.get("response_format"),
        "tools_enabled": request.get("tools_enabled"),
        "provider": runtime.get("provider"), "actual_model": runtime.get("response_model"),
        "model_fingerprint": runtime.get("system_fingerprint"),
        "validation_detail": runtime.get("detail"),
        "research_only": True, "production_effect": False,
        **validity,
    }


def _agreement(rows: list[dict[str, Any]], v2_rows: list[dict[str, Any]]) -> dict[str, Any]:
    v2_by_snapshot = {
        row["archived_snapshot_id"]: row
        for row in v2_rows if row.get("status") == "VALID" and row.get("semantic_valid") is True
    }
    pairs = [
        (v2_by_snapshot[row["archived_snapshot_id"]], row)
        for row in rows
        if row.get("classification") == "VALID" and row.get("archived_snapshot_id") in v2_by_snapshot
    ]
    return {
        "valid_pair_n": len(pairs),
        "unique_snapshot_n": len({right["archived_snapshot_id"] for _, right in pairs}),
        "assessment_agreement_rate": (
            sum(left.get("assessment") == right.get("assessment") for left, right in pairs) / len(pairs)
            if pairs else None
        ),
        "target_outcome_agreement_rate": (
            sum(left.get("target_outcome") == right.get("target_outcome") for left, right in pairs) / len(pairs)
            if pairs else None
        ),
    }


def run_benchmark(*, trials_per_snapshot: int) -> dict[str, Any]:
    config = load_compact_candidate_config()
    db = SessionLocal()
    try:
        historical = {}
        for treatment_id in (
            ACTIVE_V2_TREATMENT_ID, FAILED_V3_TREATMENT_ID, FAILED_V31_TREATMENT_ID,
        ):
            row = db.query(EvaluationTreatment).filter_by(treatment_id=treatment_id).one_or_none()
            historical[treatment_id] = {
                "state": row.state if row else "UNREGISTERED",
                "approval": row.approved_treatment_id if row else None,
                "kill_switch_active": row.kill_switch_active if row else None,
                "unchanged": True,
            }
        candidate_states = {}
        for cap in config["candidate_caps"]:
            identity = candidate_identity_for_cap(config, cap)
            treatment = register_treatment(db, identity)
            if treatment.state != "SHADOW" or treatment.approved_treatment_id is not None:
                raise ValueError("V32_RESEARCH_CANDIDATE_NOT_SHADOW")
            candidate_states[str(cap)] = {
                "treatment_id": identity["treatment_id"], "state": treatment.state,
                "promotion_decision": "NO_CHANGE", "production_assignment_allowed": False,
            }
        db.commit()
        sources, inventory = _archived_inventory(db)
        if not sources:
            raise ValueError("NO_PIT_VALID_EVIDENCE_V2_SNAPSHOT")
        rows: list[dict[str, Any]] = []
        for source in sources:
            for cap in config["candidate_caps"]:
                identity = candidate_identity_for_cap(config, cap)
                for trial in range(1, trials_per_snapshot + 1):
                    assessment = _candidate_compact_assessment_v32(
                        candidate=source["candidate"], evidence_snapshot=source["snapshot"],
                        use_case="1x2_context", model="deepseek-v4-flash",
                        physical_max_tokens=cap, priority="P3", config=config,
                    )
                    rows.append(_result_row(
                        source=source, assessment=assessment, cap=cap,
                        trial_index=trial, treatment_id=identity["treatment_id"],
                    ))
        required = len(sources) * trials_per_snapshot
        cap_report = compact_cap_report(rows, required_trials_per_cap=required)
        chosen_cap = cap_report["chosen_cap"]
        v2_rows = [
            _archived_v2_result(source) for source in sources
            if source["archived_treatment_id"] == ACTIVE_V2_TREATMENT_ID
        ]
        chosen_rows = [
            row for row in rows if chosen_cap is not None and row["physical_max_tokens"] == chosen_cap
        ]
        agreement = _agreement(chosen_rows, v2_rows)
        dataset_sufficient = inventory["unique_matches"] >= int(config["minimum_unique_snapshots"])
        recommendation = (
            "V3_2_ELIGIBLE_FOR_CANARY_REVIEW"
            if chosen_cap is not None and dataset_sufficient else "KEEP_V2"
        )
        reasons = []
        if chosen_cap is None:
            reasons.append("NO_TECHNICALLY_RELIABLE_CAP")
        if not dataset_sufficient:
            reasons.append(
                f"UNIQUE_MATCHES_BELOW_{int(config['minimum_unique_snapshots'])}"
            )
        return {
            "benchmark_version": "deepseek_v3_2_compact_benchmark_v1",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "research_only": True, "production_effect": False,
            "historical_treatments": historical,
            "v3_2_candidates": candidate_states,
            "physical_request_contract": {
                "provider": "deepseek", "model": "deepseek-v4-flash",
                "thinking_type": "disabled", "reasoning_effort_policy": "disabled",
                "candidate_max_tokens": config["candidate_caps"],
                "temperature": 0.1, "top_p": 0.9, "response_format": "json_object",
                "stream": False, "tools_enabled": False, "thinking_headroom_applied": False,
            },
            "inventory": inventory, "trials_per_snapshot": trials_per_snapshot,
            "cap_report": cap_report, "agreement": agreement,
            "archived_v2_results": v2_rows, "results": rows,
            "chosen_cap": chosen_cap,
            "recommended_candidate_treatment_id": (
                candidate_states[str(chosen_cap)]["treatment_id"] if chosen_cap is not None else None
            ),
            "pricing": {"status": "COST_PRICING_UNKNOWN", "estimated_cost": None},
            "recommendation": recommendation, "recommendation_reasons": reasons,
        }
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--trials-per-snapshot", type=int, default=3)
    parser.add_argument("--summary-only", action="store_true")
    args = parser.parse_args()
    report = run_benchmark(
        trials_per_snapshot=max(1, args.trials_per_snapshot),
    )
    if args.summary_only:
        report = {key: value for key, value in report.items() if key not in {
            "results", "archived_v2_results",
        }}
    print(json.dumps(report, indent=2, sort_keys=True, default=str))


if __name__ == "__main__":
    main()
