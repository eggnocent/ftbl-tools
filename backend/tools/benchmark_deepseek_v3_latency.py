"""Run a non-publishing V2/V3 latency benchmark over archived PIT evidence.

The command prints a JSON report.  It never calls prediction persistence or the
production assignment adapter; the only database write is registering the V3
candidate as a new SHADOW treatment identity.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from typing import Any, Mapping

# Standalone tools do not inherit uvicorn's process environment.  Load the same
# local runtime configuration before importing provider modules; the report
# below never serializes credentials or raw provider payloads.
from dotenv import load_dotenv

load_dotenv()

from backend.core.deepseek_latency_candidate import (
    ACTIVE_V2_TREATMENT_ID,
    candidate_cap_report,
    candidate_identity_for_cap,
    load_latency_candidate_config,
    research_benchmark_summary,
)
from backend.core.llm_evidence import evidence_for_prompt, evidence_sufficiency
from backend.models.database import EvaluationTreatment, LLMPolicyCounterfactualSnapshot, SessionLocal
from backend.services.deepseek_evaluation_service import register_treatment
from backend.services.llm_service import _candidate_shadow_assessment


def _archived_rows(db, *, limit: int) -> list[dict[str, Any]]:
    rows = (
        db.query(LLMPolicyCounterfactualSnapshot)
        .filter(LLMPolicyCounterfactualSnapshot.eligible.is_(True))
        .order_by(LLMPolicyCounterfactualSnapshot.generated_at.desc())
        .all()
    )
    snapshots: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        identity = dict(row.treatment_identity_json or {})
        if identity.get("treatment_id") != ACTIVE_V2_TREATMENT_ID:
            continue
        integrity = dict(row.integrity_json or {})
        if integrity.get("snapshot_point_in_time_valid") is not True \
                or integrity.get("lookahead_violation") is True \
                or integrity.get("evaluation_eligible") is not True:
            continue
        assessment = dict((row.evidence_context_json or {}).get("assessment") or {})
        snapshot = dict(assessment.get("evidence_snapshot") or {})
        snapshot_id = snapshot.get("evidence_snapshot_id")
        if not snapshot_id or snapshot_id in seen:
            continue
        composition = evidence_sufficiency(
            snapshot, use_case="1x2_context", min_items=2, min_semantic_categories=2,
        )
        if composition.get("provider_eligible") is not True:
            continue
        raw = dict(assessment.get("raw") or {})
        target = raw.get("target_outcome") or (row.baseline_json or {}).get("prediction")
        probabilities = {
            "home": (row.baseline_json or {}).get("home_prob"),
            "draw": (row.baseline_json or {}).get("draw_prob"),
            "away": (row.baseline_json or {}).get("away_prob"),
        }
        candidate = {
            "subject_id": raw.get("subject_id"),
            "market": "1x2_context",
            "selection": target,
            "python_probabilities": probabilities,
            "evidence_snapshot_id": snapshot_id,
        }
        prompt_items = evidence_for_prompt(snapshot, use_case="1x2_context")
        snapshots.append({
            "row_id": row.id, "match_id": row.match_id,
            "archived_snapshot_id": snapshot_id, "snapshot": snapshot,
            "candidate": candidate, "archived_assessment": assessment,
            "prompt_evidence_ids": sorted(str(item["evidence_id"]) for item in prompt_items),
            "odds_hidden": all(item.get("model_usage_role") != "ECONOMIC_HIDDEN" for item in prompt_items),
        })
        seen.add(str(snapshot_id))
        if len(snapshots) >= limit:
            break
    return snapshots


def _validity(assessment: Mapping[str, Any], source: Mapping[str, Any]) -> dict[str, Any]:
    diagnostic = dict(assessment.get("invalid_payload_diagnostic") or {})
    raw = dict(assessment.get("raw") or {}) if not diagnostic else diagnostic
    status = assessment.get("validation_status")
    expected_ids = set(source["prompt_evidence_ids"])
    claimed_ids = {
        str(evidence_id)
        for claim in raw.get("claims") or []
        for evidence_id in claim.get("evidence_ids") or []
    }
    required_fields = {
        "subject_id", "evidence_snapshot_id", "assessment", "target_outcome",
        "reason_codes", "claims", "analysis",
    }
    schema_valid = bool(
        (status == "VALID" and all(field in raw for field in required_fields))
        or (
            diagnostic
            and set(diagnostic.get("field_names") or []) == required_fields
            and diagnostic.get("analysis_present") is True
            and isinstance(diagnostic.get("reason_codes"), list)
            and isinstance(diagnostic.get("claims"), list)
        )
    )
    semantic_valid = bool(
        schema_valid
        and status == "VALID"
        and raw.get("assessment") in {"support", "oppose", "neutral", "unavailable"}
        and raw.get("target_outcome") == source["candidate"]["selection"]
        and raw.get("evidence_snapshot_id") == source["archived_snapshot_id"]
    )
    return {
        "schema_valid": schema_valid,
        "semantic_valid": semantic_valid,
        "evidence_refs_valid": bool(schema_valid and claimed_ids <= expected_ids),
        "claimed_evidence_ids": sorted(claimed_ids),
        "odds_economics_leakage": not bool(source["odds_hidden"]),
    }


def _result_row(*, source: Mapping[str, Any], assessment: Mapping[str, Any], arm: str,
                trial_index: int, cap: int, treatment_id: str) -> dict[str, Any]:
    raw = dict(assessment.get("invalid_payload_diagnostic") or assessment.get("raw") or {})
    runtime = dict(assessment.get("provider_runtime") or {})
    request = dict(runtime.get("physical_request") or {})
    return {
        "arm": arm, "trial_index": trial_index,
        "archived_snapshot_id": source["archived_snapshot_id"],
        "archived_row_id": source["row_id"], "match_id": source["match_id"],
        "treatment_id": treatment_id,
        "status": assessment.get("validation_status"),
        "assessment": raw.get("assessment"), "target_outcome": raw.get("target_outcome"),
        "reason_codes": list(raw.get("reason_codes") or []),
        "physical_max_tokens": request.get("max_tokens", cap),
        "thinking_type": request.get("thinking_type"),
        "temperature": request.get("temperature"), "top_p": request.get("top_p"),
        "structured_output_mode": request.get("response_format"),
        "tools_enabled": request.get("tools_enabled"),
        "validation_detail": runtime.get("detail"),
        "latency_ms": runtime.get("latency_ms"),
        "input_tokens": runtime.get("prompt_tokens"),
        "completion_tokens": runtime.get("completion_tokens"),
        "reasoning_tokens": runtime.get("reasoning_tokens"),
        "cache_hit_tokens": runtime.get("cache_hit_tokens"),
        "cache_miss_tokens": runtime.get("cache_miss_tokens"),
        "finish_reason": runtime.get("finish_reason"),
        "visible_content_chars": runtime.get("visible_content_chars"),
        "visible_content_bytes": runtime.get("visible_content_bytes"),
        "provider": runtime.get("provider"), "actual_model": runtime.get("response_model"),
        "model_fingerprint": runtime.get("system_fingerprint"),
        "production_effect": False, "research_only": True,
        **_validity(assessment, source),
    }


def _archived_v2_result(source: Mapping[str, Any]) -> dict[str, Any]:
    assessment = dict(source["archived_assessment"])
    runtime = dict(assessment.get("provider_runtime") or {})
    raw = dict(assessment.get("raw") or {})
    return {
        "arm": "V2_EQUIVALENT", "trial_index": 0,
        "archived_snapshot_id": source["archived_snapshot_id"],
        "archived_row_id": source["row_id"], "match_id": source["match_id"],
        "treatment_id": ACTIVE_V2_TREATMENT_ID, "status": assessment.get("validation_status"),
        "assessment": raw.get("assessment"), "target_outcome": raw.get("target_outcome"),
        "reason_codes": list(raw.get("reason_codes") or []),
        "physical_max_tokens": 20_350, "thinking_type": "enabled",
        "temperature": 0.1, "top_p": 0.9, "structured_output_mode": "json_object",
        "tools_enabled": False, "latency_ms": runtime.get("latency_ms"),
        "input_tokens": runtime.get("prompt_tokens"),
        "completion_tokens": runtime.get("completion_tokens"),
        "reasoning_tokens": runtime.get("reasoning_tokens"),
        "cache_hit_tokens": runtime.get("cache_hit_tokens"),
        "cache_miss_tokens": runtime.get("cache_miss_tokens"),
        "finish_reason": runtime.get("finish_reason") or "unavailable_historical",
        "visible_content_chars": len(json.dumps(raw, separators=(",", ":"))),
        "visible_content_bytes": len(json.dumps(raw, separators=(",", ":")).encode("utf-8")),
        "provider": runtime.get("provider"), "actual_model": runtime.get("response_model"),
        "model_fingerprint": runtime.get("system_fingerprint"),
        "production_effect": False, "research_only": True,
        **_validity(assessment, source),
    }


def run_benchmark(*, snapshot_limit: int, v2_live_trials: int, trials_per_cap: int) -> dict[str, Any]:
    config = load_latency_candidate_config()
    db = SessionLocal()
    try:
        active_v2 = db.query(EvaluationTreatment).filter_by(treatment_id=ACTIVE_V2_TREATMENT_ID).one_or_none()
        v3 = register_treatment(db, config["treatment"]["identity"])
        # Registering is governance-only and new identities start SHADOW.  Refuse
        # to benchmark if another process somehow promoted the candidate.
        if v3.state != "SHADOW" or v3.approved_treatment_id is not None:
            raise ValueError("V3_RESEARCH_CANDIDATE_NOT_SHADOW")
        db.commit()
        sources = _archived_rows(db, limit=snapshot_limit)
        if not sources:
            raise ValueError("NO_PIT_VALID_ARCHIVED_V2_EVIDENCE_SNAPSHOT")
        results: list[dict[str, Any]] = []
        for source in sources:
            results.append(_archived_v2_result(source))
            for trial in range(1, v2_live_trials + 1):
                assessment = _candidate_shadow_assessment(
                    candidate=source["candidate"], evidence_snapshot=source["snapshot"],
                    use_case="1x2_context", model="deepseek-v4-flash", priority="P3",
                    generation_policy={
                        "temperature": 0.1, "top_p": 0.9, "physical_max_tokens": 350,
                        "allow_thinking": True, "allow_strict_tool": True,
                        "purpose": "latency_benchmark_v2_equivalent",
                        "runtime_authorization": "RESEARCH_SHADOW_ONLY",
                        "production_assignment_allowed": False,
                    },
                )
                results.append(_result_row(
                    source=source, assessment=assessment, arm="V2_EQUIVALENT",
                    trial_index=trial, cap=20_350, treatment_id=ACTIVE_V2_TREATMENT_ID,
                ))
            for cap in config["candidate_caps"]:
                cap_identity = candidate_identity_for_cap(config, cap)
                for trial in range(trials_per_cap):
                    assessment = _candidate_shadow_assessment(
                        candidate=source["candidate"], evidence_snapshot=source["snapshot"],
                        use_case="1x2_context", model="deepseek-v4-flash", priority="P3",
                        generation_policy={
                            "temperature": 0.1, "top_p": 0.9, "physical_max_tokens": cap,
                            "allow_thinking": False, "allow_strict_tool": False,
                            "purpose": "latency_benchmark_v3",
                            "runtime_authorization": "RESEARCH_SHADOW_ONLY",
                            "production_assignment_allowed": False,
                        },
                    )
                    results.append(_result_row(
                        source=source, assessment=assessment, arm="V3", trial_index=trial,
                        cap=cap, treatment_id=cap_identity["treatment_id"],
                    ))
        cap_report = candidate_cap_report(results, required_trials=trials_per_cap * len(sources))
        chosen = cap_report["chosen_cap"]
        comparison_rows = [row for row in results if row["arm"] == "V2_EQUIVALENT"
                           or (row["arm"] == "V3" and row["physical_max_tokens"] == chosen)]
        summary = research_benchmark_summary(comparison_rows)
        technically_acceptable = chosen is not None and len(sources) >= 3
        return {
            "benchmark_version": "deepseek_v3_latency_benchmark_v1",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "active_v2": {
                "treatment_id": ACTIVE_V2_TREATMENT_ID,
                "state": active_v2.state if active_v2 else "UNREGISTERED",
                "unchanged": True,
            },
            "v3_candidate": {
                "configured_treatment_id": config["treatment"]["treatment_id"],
                "state": "SHADOW", "production_assignment_allowed": False,
                "configured_cap": config["treatment"]["physical_max_tokens"],
                "chosen_cap": chosen,
                "chosen_cap_treatment_id": (
                    candidate_identity_for_cap(config, chosen)["treatment_id"] if chosen is not None else None
                ),
            },
            "archived_snapshot_inventory": {
                "usable_unique_snapshots": len(sources),
                "snapshot_ids": [source["archived_snapshot_id"] for source in sources],
                "cross_match_generalization_limited": len(sources) < 3,
            },
            "cap_report": cap_report, "summary": summary, "results": results,
            "pricing": {"status": "COST_PRICING_UNKNOWN", "estimated_cost": None},
            "recommendation": "V3_ELIGIBLE_FOR_CANARY_REVIEW" if technically_acceptable else "KEEP_V2",
            "recommendation_reasons": [reason for reason, applies in (
                ("NO_TECHNICALLY_ACCEPTABLE_CAP", chosen is None),
                ("ARCHIVED_SNAPSHOT_DIVERSITY_BELOW_3", len(sources) < 3),
            ) if applies],
            "production_effect": False,
        }
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot-limit", type=int, default=5)
    parser.add_argument("--v2-live-trials", type=int, default=2)
    parser.add_argument("--trials-per-cap", type=int, default=3)
    args = parser.parse_args()
    print(json.dumps(run_benchmark(
        snapshot_limit=max(1, args.snapshot_limit),
        v2_live_trials=max(0, args.v2_live_trials),
        trials_per_cap=max(1, args.trials_per_cap),
    ), indent=2, sort_keys=True, default=str))


if __name__ == "__main__":
    main()
