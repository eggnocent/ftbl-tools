"""Research-only V3.1 candidate with atomic semantic claim production."""
from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from statistics import median
from typing import Any, Iterable, Mapping

from backend.core.eval.deepseek_case5 import canonical_treatment
from backend.core.llm_bounded_influence import BOUNDED_ADJUSTMENT_POLICY_VERSION
from backend.core.llm_evidence import ATOMIC_CLAIM_CONTRACT_VERSION, CLAIM_REGISTRY_VERSION


V31_CONFIG_VERSION = "deepseek_semantic_candidate_v3_1"
V31_RUNTIME_AUTHORIZATION = "RESEARCH_SHADOW_ONLY"
V31_POLICY_EFFECT = "RESEARCH_BENCHMARK_NONE"
ACTIVE_V2_TREATMENT_ID = "477744fd11ccb7fcc15f72a9f3f9b8dce81922a52318142b5bd0ca5ebae14494"
FAILED_V3_TREATMENT_ID = "7895ec8de54981b717d0af4a3a98c93ec36642f7b4497259222ecff6c15dd66a"


def _identity(spec: Mapping[str, Any]) -> dict[str, Any]:
    extensions = {
        "requested_model": str(spec["requested_model"]),
        "actual_model": str(spec["actual_model"]),
        "claim_registry_version": str(spec["claim_registry_version"]),
        "claim_contract_version": str(spec["claim_contract_version"]),
        "evidence_contract_version": str(spec["evidence_contract_version"]),
        "bounded_adjustment_policy_version": str(spec["bounded_adjustment_policy_version"]),
        "corroborative_only_max_probability_delta": float(spec["corroborative_only_max_probability_delta"]),
        "global_max_probability_delta": float(spec["global_max_probability_delta"]),
        "evidence_min_items": int(spec["evidence_min_items"]),
        "evidence_min_semantic_categories": int(spec["evidence_min_semantic_categories"]),
        "deployment_scope": str(spec["deployment_scope"]),
        "runtime_policy_identity": str(spec["runtime_policy_identity"]),
        "policy_effect": str(spec["policy_effect"]),
        "reasoning_effort_policy": str(spec["reasoning_effort_policy"]),
        "physical_token_policy_version": str(spec["physical_token_policy_version"]),
        "physical_max_tokens": int(spec["physical_max_tokens"]),
        "temperature": float(spec["temperature"]),
        "top_p": float(spec["top_p"]),
        "structured_output_mode": str(spec["structured_output_mode"]),
        "production_assignment_allowed": False,
        "research_only": True,
    }
    policy_version = "|".join((
        str(spec["policy_version"]),
        f"claim_registry={spec['claim_registry_version']}",
        f"claim_contract={spec['claim_contract_version']}",
        f"evidence_contract={spec['evidence_contract_version']}",
        f"token_policy={spec['physical_token_policy_version']}",
    ))
    market_policy_version = (
        f"{spec['market_policy_version']}|{spec['bounded_adjustment_policy_version']}"
        f"|max_delta={float(spec['global_max_probability_delta']):.6f}"
        f"|corroborative_only_max_delta={float(spec['corroborative_only_max_probability_delta']):.6f}"
    )
    return canonical_treatment(
        provider=str(spec["provider"]), model=str(spec["actual_model"]),
        model_fingerprint=str(spec.get("model_fingerprint") or "unknown"),
        prompt_version=str(spec["prompt_version"]), schema_version=str(spec["schema_version"]),
        policy_version=policy_version, evidence_mode=str(spec["evidence_mode"]),
        odds_mode=str(spec["odds_mode"]), thinking_mode=bool(spec["thinking_mode"]),
        feature_snapshot_version=str(spec["feature_snapshot_version"]),
        market_policy_version=market_policy_version, material_extensions=extensions,
        created_at=spec.get("created_at"),
    )


def load_semantic_candidate_config(
    *, path: str | Path = "config/deepseek_semantic_candidate_v3_1.json",
) -> dict[str, Any]:
    config = json.loads(Path(path).read_text())
    if config.get("config_version") != V31_CONFIG_VERSION:
        raise ValueError("INVALID_V31_SEMANTIC_CANDIDATE_CONFIG_VERSION")
    if config.get("runtime_authorization") != V31_RUNTIME_AUTHORIZATION \
            or config.get("production_assignment_allowed") is not False:
        raise ValueError("V31_RESEARCH_SHADOW_ONLY_REQUIRED")
    spec = dict(config.get("treatment") or {})
    required = {
        "provider", "requested_model", "actual_model", "model_fingerprint", "prompt_version",
        "schema_version", "policy_version", "claim_registry_version", "claim_contract_version",
        "evidence_contract_version", "feature_snapshot_version", "market_policy_version",
        "bounded_adjustment_policy_version", "corroborative_only_max_probability_delta",
        "global_max_probability_delta", "evidence_min_items", "evidence_min_semantic_categories",
        "deployment_scope", "runtime_policy_identity", "policy_effect", "evidence_mode", "odds_mode",
        "thinking_mode", "reasoning_effort_policy", "physical_token_policy_version",
        "physical_max_tokens", "temperature", "top_p", "structured_output_mode", "created_at",
    }
    missing = sorted(field for field in required if spec.get(field) in (None, ""))
    if missing:
        raise ValueError("INCOMPLETE_V31_SEMANTIC_CANDIDATE:" + ",".join(missing))
    if spec["provider"] != "deepseek" or spec["actual_model"] != "deepseek-v4-flash":
        raise ValueError("INVALID_V31_PROVIDER_MODEL")
    if spec["claim_registry_version"] != CLAIM_REGISTRY_VERSION \
            or spec["claim_contract_version"] != ATOMIC_CLAIM_CONTRACT_VERSION:
        raise ValueError("V31_CLAIM_CONTRACT_VERSION_MISMATCH")
    if spec["bounded_adjustment_policy_version"] != BOUNDED_ADJUSTMENT_POLICY_VERSION:
        raise ValueError("BOUNDED_ADJUSTMENT_POLICY_VERSION_MISMATCH")
    if spec["evidence_contract_version"] != "grounded_context_evidence_v2" \
            or spec["evidence_mode"] != "grounded_context_v2" or spec["odds_mode"] != "blinded":
        raise ValueError("V31_MUST_PRESERVE_EVIDENCE_V2")
    if spec["thinking_mode"] is not False or spec["reasoning_effort_policy"] != "disabled":
        raise ValueError("V31_NONTHINKING_REQUIRED")
    if int(spec["physical_max_tokens"]) != 512 or spec["physical_token_policy_version"] != "critical_context_nonthinking_v1":
        raise ValueError("V31_PHYSICAL_TOKEN_POLICY_DRIFT")
    if float(spec["temperature"]) != 0.1 or float(spec["top_p"]) != 0.9 \
            or spec["structured_output_mode"] != "json_object":
        raise ValueError("V31_GENERATION_POLICY_DRIFT")
    if float(spec["global_max_probability_delta"]) != 0.01 \
            or float(spec["corroborative_only_max_probability_delta"]) != 0.005:
        raise ValueError("V31_BOUNDED_POLICY_DRIFT")
    if spec["deployment_scope"] != "PRIVATE_ANALYTICS" or spec["policy_effect"] != V31_POLICY_EFFECT:
        raise ValueError("V31_RESEARCH_SCOPE_POLICY_MISMATCH")
    identity = _identity(spec)
    if identity["treatment_id"] in {ACTIVE_V2_TREATMENT_ID, FAILED_V3_TREATMENT_ID}:
        raise ValueError("V31_REUSED_EXISTING_TREATMENT")
    if spec.get("treatment_id") and spec["treatment_id"] != identity["treatment_id"]:
        raise ValueError("V31_TREATMENT_ID_MISMATCH")
    config["treatment"] = {**spec, "treatment_id": identity["treatment_id"], "identity": identity}
    return config


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    values = sorted(float(value) for value in values)
    if len(values) == 1:
        return values[0]
    rank = (len(values) - 1) * q
    low, high = math.floor(rank), math.ceil(rank)
    return values[low] if low == high else values[low] + (values[high] - values[low]) * (rank - low)


def benchmark_summary_v31(
    rows: Iterable[Mapping[str, Any]], *, v2_rows: Iterable[Mapping[str, Any]],
    minimum_unique_snapshots: int = 3, minimum_valid_pairs: int = 3,
) -> dict[str, Any]:
    """Summarise technical stability without turning benchmark data into rollout."""
    rows = [dict(row) for row in rows]
    v2_rows = [dict(row) for row in v2_rows]
    if any(row.get("production_effect") is not False for row in [*rows, *v2_rows]):
        raise ValueError("BENCHMARK_PRODUCTION_EFFECT_FORBIDDEN")
    n = len(rows)
    schema_rate = sum(row.get("schema_valid") is True for row in rows) / n if n else None
    semantic_rate = sum(row.get("semantic_valid") is True for row in rows) / n if n else None
    evidence_rate = sum(row.get("evidence_refs_valid") is True for row in rows) / n if n else None
    mismatch_rate = sum(row.get("status") in {
        "EVIDENCE_CLAIM_MISMATCH", "EVIDENCE_CLAIM_SUBJECT_MISMATCH",
    } for row in rows) / n if n else None
    truncations = sum(row.get("finish_reason") == "length" for row in rows)
    odds_leaks = sum(row.get("odds_leakage") is True for row in rows)
    pit_invalid = sum(row.get("pit_valid") is not True for row in rows)
    latencies = [float(row["latency_ms"]) for row in rows if row.get("latency_ms") is not None]
    completions = [float(row["completion_tokens"]) for row in rows if row.get("completion_tokens") is not None]
    unique_snapshots = len({row.get("archived_snapshot_id") for row in rows if row.get("archived_snapshot_id")})
    valid_v31 = [row for row in rows if row.get("status") == "VALID" and row.get("semantic_valid") is True]
    v2_by_snapshot = {
        row.get("archived_snapshot_id"): row for row in v2_rows if row.get("status") == "VALID"
    }
    pairs = [(v2_by_snapshot[row.get("archived_snapshot_id")], row) for row in valid_v31
             if row.get("archived_snapshot_id") in v2_by_snapshot]
    assessment_agreement = (
        sum(left.get("assessment") == right.get("assessment") for left, right in pairs) / len(pairs)
        if pairs else None
    )
    target_agreement = (
        sum(left.get("target_outcome") == right.get("target_outcome") for left, right in pairs) / len(pairs)
        if pairs else None
    )
    v2_latencies = [float(row["latency_ms"]) for row in v2_rows if row.get("latency_ms") is not None]
    latency_materially_below = bool(
        latencies and v2_latencies and median(latencies) <= median(v2_latencies) * 0.75
    )
    reasons = []
    checks = (
        ("TRUNCATION_DETECTED", truncations == 0),
        ("SCHEMA_VALIDITY_BELOW_90_PERCENT", schema_rate is not None and schema_rate >= 0.90),
        ("SEMANTIC_VALIDITY_BELOW_80_PERCENT", semantic_rate is not None and semantic_rate >= 0.80),
        ("EVIDENCE_ALLOWLIST_BELOW_95_PERCENT", evidence_rate is not None and evidence_rate >= 0.95),
        ("ODDS_LEAKAGE_DETECTED", odds_leaks == 0),
        ("PIT_INTEGRITY_INVALID", pit_invalid == 0),
        ("LATENCY_NOT_MATERIALLY_BELOW_V2", latency_materially_below),
        ("VALID_PAIRED_CASES_BELOW_MINIMUM", len(pairs) >= minimum_valid_pairs),
        (f"ARCHIVED_SNAPSHOT_DIVERSITY_BELOW_{minimum_unique_snapshots}", unique_snapshots >= minimum_unique_snapshots),
    )
    for failure_code, passed in checks:
        if not passed:
            reasons.append(failure_code)
    return {
        "n": n,
        "unique_archived_snapshots": unique_snapshots,
        "schema_valid_rate": schema_rate,
        "semantic_valid_rate": semantic_rate,
        "evidence_refs_valid_rate": evidence_rate,
        "evidence_mismatch_rate": mismatch_rate,
        "truncations": truncations,
        "odds_leakage_count": odds_leaks,
        "pit_invalid_count": pit_invalid,
        "status_counts": dict(sorted(Counter(str(row.get("status") or "UNKNOWN") for row in rows).items())),
        "latency_ms": {
            "median": median(latencies) if latencies else None,
            "p90": _percentile(latencies, 0.90),
            "p95": _percentile(latencies, 0.95) if len(latencies) >= 3 else None,
            "min": min(latencies) if latencies else None,
            "max": max(latencies) if latencies else None,
        },
        "completion_tokens": {
            "median": median(completions) if completions else None,
            "min": min(completions) if completions else None,
            "max": max(completions) if completions else None,
        },
        "valid_pair_n": len(pairs),
        "assessment_agreement": assessment_agreement,
        "target_outcome_agreement": target_agreement,
        "latency_materially_below_v2": latency_materially_below,
        "production_effect": False,
        "recommendation": "V3_1_ELIGIBLE_FOR_CANARY_REVIEW" if not reasons else "KEEP_V2",
        "recommendation_reasons": reasons,
    }
