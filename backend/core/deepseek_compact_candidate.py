"""Research-only V3.2 compact-output treatment family."""
from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from statistics import median
from typing import Any, Iterable, Mapping

from backend.core.eval.deepseek_case5 import canonical_treatment
from backend.core.llm_bounded_influence import BOUNDED_ADJUSTMENT_POLICY_VERSION
from backend.core.llm_evidence import (
    CLAIM_REGISTRY_VERSION,
    COMPACT_ATOMIC_CLAIM_CONTRACT_VERSION,
)


V32_CONFIG_VERSION = "deepseek_compact_candidate_v3_2"
V32_RUNTIME_AUTHORIZATION = "RESEARCH_SHADOW_ONLY"
V32_POLICY_EFFECT = "RESEARCH_BENCHMARK_NONE"
ACTIVE_V2_TREATMENT_ID = "477744fd11ccb7fcc15f72a9f3f9b8dce81922a52318142b5bd0ca5ebae14494"
FAILED_V3_TREATMENT_ID = "7895ec8de54981b717d0af4a3a98c93ec36642f7b4497259222ecff6c15dd66a"
FAILED_V31_TREATMENT_ID = "75b8e5478c4273d8f5d5ac2c3a4f315a8c1ab933193d0649d1977855d54dafc9"
HISTORICAL_TREATMENT_IDS = frozenset({
    ACTIVE_V2_TREATMENT_ID, FAILED_V3_TREATMENT_ID, FAILED_V31_TREATMENT_ID,
})


def _identity(spec: Mapping[str, Any], physical_max_tokens: int) -> dict[str, Any]:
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
        "physical_max_tokens": int(physical_max_tokens),
        "temperature": float(spec["temperature"]),
        "top_p": float(spec["top_p"]),
        "structured_output_mode": str(spec["structured_output_mode"]),
        "max_claim_count": int(spec["max_claim_count"]),
        "compact_output_policy_version": str(spec["compact_output_policy_version"]),
        "production_assignment_allowed": False,
        "research_only": True,
    }
    policy_version = "|".join((
        str(spec["policy_version"]),
        f"claim_registry={spec['claim_registry_version']}",
        f"claim_contract={spec['claim_contract_version']}",
        f"evidence_contract={spec['evidence_contract_version']}",
        f"compact_output={spec['compact_output_policy_version']}",
        f"token_policy={spec['physical_token_policy_version']}",
        f"physical_max_tokens={int(physical_max_tokens)}",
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


def load_compact_candidate_config(
    *, path: str | Path = "config/deepseek_compact_candidate_v3_2.json",
) -> dict[str, Any]:
    config = json.loads(Path(path).read_text())
    if config.get("config_version") != V32_CONFIG_VERSION:
        raise ValueError("INVALID_V32_COMPACT_CANDIDATE_CONFIG_VERSION")
    if config.get("runtime_authorization") != V32_RUNTIME_AUTHORIZATION \
            or config.get("production_assignment_allowed") is not False:
        raise ValueError("V32_RESEARCH_SHADOW_ONLY_REQUIRED")
    caps = config.get("candidate_caps")
    if caps != [512, 640, 768, 1024] or len(caps) != len(set(caps)):
        raise ValueError("V32_CANDIDATE_CAPS_INVALID")
    spec = dict(config.get("treatment_template") or {})
    required = {
        "provider", "requested_model", "actual_model", "model_fingerprint", "prompt_version",
        "schema_version", "policy_version", "claim_registry_version", "claim_contract_version",
        "evidence_contract_version", "feature_snapshot_version", "market_policy_version",
        "bounded_adjustment_policy_version", "corroborative_only_max_probability_delta",
        "global_max_probability_delta", "evidence_min_items", "evidence_min_semantic_categories",
        "deployment_scope", "runtime_policy_identity", "policy_effect", "evidence_mode", "odds_mode",
        "thinking_mode", "reasoning_effort_policy", "physical_token_policy_version",
        "temperature", "top_p", "structured_output_mode", "max_claim_count",
        "compact_output_policy_version", "created_at",
    }
    missing = sorted(field for field in required if spec.get(field) in (None, ""))
    if missing:
        raise ValueError("INCOMPLETE_V32_COMPACT_CANDIDATE:" + ",".join(missing))
    if spec["provider"] != "deepseek" or spec["actual_model"] != "deepseek-v4-flash":
        raise ValueError("INVALID_V32_PROVIDER_MODEL")
    if spec["claim_registry_version"] != CLAIM_REGISTRY_VERSION \
            or spec["claim_contract_version"] != COMPACT_ATOMIC_CLAIM_CONTRACT_VERSION:
        raise ValueError("V32_CLAIM_CONTRACT_VERSION_MISMATCH")
    if spec["evidence_contract_version"] != "grounded_context_evidence_v2" \
            or spec["evidence_mode"] != "grounded_context_v2" or spec["odds_mode"] != "blinded":
        raise ValueError("V32_MUST_PRESERVE_EVIDENCE_V2")
    if spec["thinking_mode"] is not False or spec["reasoning_effort_policy"] != "disabled":
        raise ValueError("V32_NONTHINKING_REQUIRED")
    if spec["bounded_adjustment_policy_version"] != BOUNDED_ADJUSTMENT_POLICY_VERSION \
            or float(spec["global_max_probability_delta"]) != 0.01 \
            or float(spec["corroborative_only_max_probability_delta"]) != 0.005:
        raise ValueError("V32_BOUNDED_POLICY_DRIFT")
    if float(spec["temperature"]) != 0.1 or float(spec["top_p"]) != 0.9 \
            or spec["structured_output_mode"] != "json_object":
        raise ValueError("V32_GENERATION_POLICY_DRIFT")
    if int(spec["max_claim_count"]) != 3 \
            or spec["compact_output_policy_version"] != "compact_atomic_output_v1":
        raise ValueError("V32_COMPACT_OUTPUT_POLICY_DRIFT")
    if spec["deployment_scope"] != "PRIVATE_ANALYTICS" or spec["policy_effect"] != V32_POLICY_EFFECT:
        raise ValueError("V32_RESEARCH_SCOPE_POLICY_MISMATCH")
    config["treatment_template"] = spec
    config["treatment_identities"] = {
        str(cap): _identity(spec, cap) for cap in caps
    }
    if any(identity["treatment_id"] in HISTORICAL_TREATMENT_IDS
           for identity in config["treatment_identities"].values()):
        raise ValueError("V32_REUSED_HISTORICAL_TREATMENT")
    return config


def candidate_identity_for_cap(config: Mapping[str, Any], cap: int) -> dict[str, Any]:
    if int(cap) not in [int(value) for value in config.get("candidate_caps") or []]:
        raise ValueError("V32_UNREGISTERED_PHYSICAL_CAP")
    configured = (config.get("treatment_identities") or {}).get(str(int(cap)))
    identity = dict(configured or _identity(config["treatment_template"], int(cap)))
    if int((identity.get("material_extensions") or {}).get("physical_max_tokens") or 0) != int(cap):
        raise ValueError("V32_PHYSICAL_CAP_IDENTITY_MISMATCH")
    return identity


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    if len(values) == 1:
        return values[0]
    rank = (len(values) - 1) * q
    low, high = math.floor(rank), math.ceil(rank)
    return values[low] if low == high else values[low] + (values[high] - values[low]) * (rank - low)


def _distribution(values: list[float]) -> dict[str, float | None]:
    return {
        "median": median(values) if values else None,
        "p90": _percentile(values, 0.90),
        "p95": _percentile(values, 0.95),
        "min": min(values) if values else None,
        "max": max(values) if values else None,
    }


def classify_benchmark_response(
    *, finish_reason: str | None, schema_valid: bool,
    semantic_valid: bool, evidence_valid: bool,
) -> str:
    """Normalize physical/contract failures without repairing model output."""
    if finish_reason == "length":
        return "LENGTH_TRUNCATED"
    if not schema_valid:
        return "JSON_INVALID"
    if not semantic_valid or not evidence_valid:
        return "SEMANTIC_INVALID"
    return "VALID"


def compact_cap_report(
    rows: Iterable[Mapping[str, Any]], *, required_trials_per_cap: int,
) -> dict[str, Any]:
    """Choose the smallest technically reliable cap; never authorize rollout."""
    rows = [dict(row) for row in rows]
    if any(row.get("production_effect") is not False for row in rows):
        raise ValueError("BENCHMARK_PRODUCTION_EFFECT_FORBIDDEN")
    reports: dict[str, Any] = {}
    chosen_cap: int | None = None
    for cap in (512, 640, 768, 1024):
        selected = [row for row in rows if int(row.get("physical_max_tokens") or 0) == cap]
        n = len(selected)
        truncations = sum(row.get("classification") == "LENGTH_TRUNCATED" for row in selected)
        schema_n = sum(row.get("schema_valid") is True for row in selected)
        semantic_n = sum(row.get("semantic_valid") is True for row in selected)
        evidence_n = sum(row.get("evidence_valid") is True for row in selected)
        mismatch_n = sum(row.get("classification") == "SEMANTIC_INVALID" for row in selected)
        odds_n = sum(row.get("odds_leakage") is True for row in selected)
        pit_n = sum(row.get("pit_valid") is not True for row in selected)
        latencies = [float(row["latency_ms"]) for row in selected if row.get("latency_ms") is not None]
        visible = [float(row["visible_tokens"]) for row in selected if row.get("visible_tokens") is not None]
        acceptable = bool(
            n >= required_trials_per_cap and truncations == 0 and odds_n == 0 and pit_n == 0
            and schema_n / n >= 0.95 and semantic_n / n >= 0.95 and evidence_n / n >= 0.95
        ) if n else False
        reports[str(cap)] = {
            "n": n, "status_counts": dict(sorted(Counter(
                str(row.get("classification") or "UNKNOWN") for row in selected
            ).items())),
            "truncation_count": truncations,
            "schema_valid_count": schema_n, "schema_valid_rate": schema_n / n if n else None,
            "semantic_valid_count": semantic_n, "semantic_valid_rate": semantic_n / n if n else None,
            "evidence_valid_count": evidence_n, "evidence_valid_rate": evidence_n / n if n else None,
            "evidence_mismatch_count": mismatch_n,
            "odds_leakage_count": odds_n, "pit_invalid_count": pit_n,
            "visible_tokens": _distribution(visible), "latency_ms": _distribution(latencies),
            "technically_acceptable": acceptable,
        }
        if acceptable and chosen_cap is None:
            chosen_cap = cap
    return {"caps": reports, "chosen_cap": chosen_cap, "production_effect": False}
