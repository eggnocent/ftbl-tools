"""Research-only V3 DeepSeek latency candidate.

The module owns generation-policy identity and benchmark summarisation.  It is
intentionally absent from the production canary assignment path: loading this
file cannot authorize or publish an influenced prediction.
"""
from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from statistics import median
from typing import Any, Iterable, Mapping

from backend.core.eval.deepseek_case5 import canonical_treatment
from backend.core.llm_bounded_influence import BOUNDED_ADJUSTMENT_POLICY_VERSION


V3_CONFIG_VERSION = "deepseek_latency_candidate_v3"
V3_RUNTIME_AUTHORIZATION = "RESEARCH_SHADOW_ONLY"
V3_POLICY_EFFECT = "RESEARCH_BENCHMARK_NONE"
ACTIVE_V2_TREATMENT_ID = "477744fd11ccb7fcc15f72a9f3f9b8dce81922a52318142b5bd0ca5ebae14494"


def _identity(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Create a material identity including every effective generation knob."""
    extensions = {
        "requested_model": str(spec["requested_model"]),
        "actual_model": str(spec["actual_model"]),
        "claim_registry_version": str(spec["claim_registry_version"]),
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


def load_latency_candidate_config(*, path: str | Path = "config/deepseek_latency_candidate_v3.json") -> dict[str, Any]:
    config = json.loads(Path(path).read_text())
    if config.get("config_version") != V3_CONFIG_VERSION:
        raise ValueError("INVALID_V3_LATENCY_CANDIDATE_CONFIG_VERSION")
    if config.get("runtime_authorization") != V3_RUNTIME_AUTHORIZATION:
        raise ValueError("V3_RESEARCH_ONLY_AUTHORIZATION_REQUIRED")
    if config.get("production_assignment_allowed") is not False:
        raise ValueError("V3_PRODUCTION_ASSIGNMENT_FORBIDDEN")
    spec = dict(config.get("treatment") or {})
    required = {
        "provider", "requested_model", "actual_model", "model_fingerprint", "prompt_version",
        "schema_version", "policy_version", "claim_registry_version", "evidence_contract_version",
        "feature_snapshot_version", "market_policy_version", "bounded_adjustment_policy_version",
        "corroborative_only_max_probability_delta", "global_max_probability_delta",
        "evidence_min_items", "evidence_min_semantic_categories", "deployment_scope",
        "runtime_policy_identity", "policy_effect", "evidence_mode", "odds_mode", "thinking_mode",
        "reasoning_effort_policy", "physical_token_policy_version", "physical_max_tokens",
        "temperature", "top_p", "structured_output_mode", "created_at",
    }
    missing = sorted(field for field in required if spec.get(field) in (None, ""))
    if missing:
        raise ValueError("INCOMPLETE_V3_LATENCY_CANDIDATE:" + ",".join(missing))
    if spec["provider"] != "deepseek" or spec["actual_model"] != "deepseek-v4-flash":
        raise ValueError("INVALID_V3_PROVIDER_MODEL")
    if spec["bounded_adjustment_policy_version"] != BOUNDED_ADJUSTMENT_POLICY_VERSION:
        raise ValueError("BOUNDED_ADJUSTMENT_POLICY_VERSION_MISMATCH")
    if spec["evidence_contract_version"] != "grounded_context_evidence_v2" \
            or spec["evidence_mode"] != "grounded_context_v2" or spec["odds_mode"] != "blinded":
        raise ValueError("V3_MUST_PRESERVE_EVIDENCE_V2_CONTRACT")
    if spec["thinking_mode"] is not False or spec["reasoning_effort_policy"] != "disabled":
        raise ValueError("V3_NONTHINKING_REQUIRED")
    if spec["structured_output_mode"] != "json_object":
        raise ValueError("V3_JSON_OBJECT_REQUIRED")
    if spec["policy_effect"] != V3_POLICY_EFFECT or spec["deployment_scope"] != "PRIVATE_ANALYTICS":
        raise ValueError("V3_RESEARCH_SCOPE_POLICY_MISMATCH")
    global_cap = float(spec["global_max_probability_delta"])
    corroborative_cap = float(spec["corroborative_only_max_probability_delta"])
    if global_cap != 0.01 or corroborative_cap != 0.005:
        raise ValueError("V3_BOUNDED_POLICY_DRIFT")
    cap = int(spec["physical_max_tokens"])
    candidate_caps = [int(item) for item in config.get("candidate_caps") or []]
    if cap not in candidate_caps or any(item <= 0 for item in candidate_caps):
        raise ValueError("V3_PHYSICAL_CAP_NOT_BENCHMARK_CANDIDATE")
    identity = _identity(spec)
    if identity["treatment_id"] == ACTIVE_V2_TREATMENT_ID:
        raise ValueError("V3_REUSED_ACTIVE_V2_TREATMENT")
    if spec.get("treatment_id") and spec["treatment_id"] != identity["treatment_id"]:
        raise ValueError("V3_TREATMENT_ID_MISMATCH")
    config["candidate_caps"] = candidate_caps
    config["treatment"] = {**spec, "treatment_id": identity["treatment_id"], "identity": identity}
    return config


def candidate_identity_for_cap(config: Mapping[str, Any], cap: int) -> dict[str, Any]:
    """Return the distinct research identity for one physical cap trial."""
    spec = {key: value for key, value in dict(config["treatment"]).items()
            if key not in {"identity", "treatment_id"}}
    spec["physical_max_tokens"] = int(cap)
    return _identity(spec)


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * q
    low, high = math.floor(rank), math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _arm_metrics(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    latencies = [float(row["latency_ms"]) for row in rows if row.get("latency_ms") is not None]
    completion = [float(row["completion_tokens"]) for row in rows if row.get("completion_tokens") is not None]
    reasoning = [float(row["reasoning_tokens"]) for row in rows if row.get("reasoning_tokens") is not None]
    return {
        "n": len(rows),
        "latency_ms": {
            "median": median(latencies) if latencies else None,
            "p90": _percentile(latencies, 0.90),
            "p95": _percentile(latencies, 0.95) if len(latencies) >= 3 else None,
            "min": min(latencies) if latencies else None,
            "max": max(latencies) if latencies else None,
            "p95_sample_sufficient": len(latencies) >= 3,
        },
        "completion_tokens_median": median(completion) if completion else None,
        "reasoning_tokens_median": median(reasoning) if reasoning else None,
        "schema_valid_rate": sum(row.get("schema_valid") is True for row in rows) / len(rows) if rows else None,
        "semantic_valid_rate": sum(row.get("semantic_valid") is True for row in rows) / len(rows) if rows else None,
        "evidence_refs_valid_rate": sum(row.get("evidence_refs_valid") is True for row in rows) / len(rows) if rows else None,
        "unavailable_rate": sum(row.get("assessment") == "unavailable" for row in rows) / len(rows) if rows else None,
        "truncations": sum(row.get("finish_reason") == "length" for row in rows),
        "status_counts": dict(sorted(Counter(str(row.get("status") or "UNKNOWN") for row in rows).items())),
    }


def candidate_cap_report(rows: Iterable[Mapping[str, Any]], *, required_trials: int) -> dict[str, Any]:
    by_cap: dict[int, list[Mapping[str, Any]]] = {}
    for row in rows:
        if row.get("arm") != "V3" or row.get("physical_max_tokens") is None:
            continue
        by_cap.setdefault(int(row["physical_max_tokens"]), []).append(row)
    reports: dict[str, Any] = {}
    chosen: int | None = None
    for cap in sorted(by_cap):
        cap_rows = by_cap[cap]
        valid = [
            row for row in cap_rows
            if row.get("schema_valid") is True
            and row.get("semantic_valid") is True
            and row.get("evidence_refs_valid") is True
            and row.get("finish_reason") != "length"
        ]
        acceptable = len(cap_rows) >= required_trials and len(valid) == len(cap_rows)
        reports[str(cap)] = {
            **_arm_metrics(cap_rows),
            "valid_trials": len(valid),
            "required_trials": required_trials,
            "technically_acceptable": acceptable,
        }
        if acceptable and chosen is None:
            chosen = cap
    return {"chosen_cap": chosen, "caps": reports}


def research_benchmark_summary(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows = [dict(row) for row in rows]
    if any(row.get("production_effect") is not False for row in rows):
        raise ValueError("BENCHMARK_PRODUCTION_EFFECT_FORBIDDEN")
    v2 = [row for row in rows if row.get("arm") == "V2_EQUIVALENT"]
    v3 = [row for row in rows if row.get("arm") == "V3"]
    # Pair by snapshot and trial when possible.  If trial is absent, a singleton
    # per arm still yields one honest comparison instead of a Cartesian product.
    comparable_v2 = [row for row in v2 if row.get("status") == "VALID"]
    comparable_v3 = [row for row in v3 if row.get("status") == "VALID"]
    v2_index = {(row.get("archived_snapshot_id"), row.get("trial_index", 0)): row for row in comparable_v2}
    v3_index = {(row.get("archived_snapshot_id"), row.get("trial_index", 0)): row for row in comparable_v3}
    keys = sorted(set(v2_index) & set(v3_index), key=str)
    assess = [v2_index[key].get("assessment") == v3_index[key].get("assessment") for key in keys]
    target = [v2_index[key].get("target_outcome") == v3_index[key].get("target_outcome") for key in keys]
    direction = [
        (v2_index[key].get("assessment"), v2_index[key].get("target_outcome"))
        == (v3_index[key].get("assessment"), v3_index[key].get("target_outcome"))
        for key in keys
    ]
    return {
        "research_only": True,
        "production_mutations": 0,
        "unique_archived_snapshots": len({row.get("archived_snapshot_id") for row in rows if row.get("archived_snapshot_id")}),
        "arms": {"V2_EQUIVALENT": _arm_metrics(v2), "V3": _arm_metrics(v3)},
        "agreement": {
            "paired_n": len(keys),
            "assessment_rate": sum(assess) / len(assess) if assess else None,
            "target_outcome_rate": sum(target) / len(target) if target else None,
            "support_opposition_direction_rate": sum(direction) / len(direction) if direction else None,
            "neutral_disagreements": sum(
                (v2_index[key].get("assessment") == "neutral")
                != (v3_index[key].get("assessment") == "neutral") for key in keys
            ),
        },
    }
