"""Fail-closed production early-canary adapter for bounded LLM influence."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from backend.core.deepseek_compliance import startup_validation
from backend.core.eval.deepseek_case5 import (
    Case5GovernanceConfig,
    canonical_treatment,
    deterministic_canary_assignment,
)
from backend.core.llm_bounded_influence import (
    BOUNDED_ADJUSTMENT_POLICY_VERSION,
    run_bounded_influence,
)


PRODUCTION_CANARY_MODE = "production_early_canary"
PRODUCTION_CANARY_CONFIG_VERSION = "production_early_canary_v1"
PRODUCTION_CANARY_CONFIG_VERSION_V2 = "production_early_canary_evidence_v2"
PRODUCTION_CANARY_CONFIG_VERSIONS = frozenset({
    PRODUCTION_CANARY_CONFIG_VERSION, PRODUCTION_CANARY_CONFIG_VERSION_V2,
})
PRODUCTION_CANARY_POLICY_EFFECT = "BOUNDED_PROBABILITY_ADJUSTMENT"
_PRODUCTION_SCOPES = frozenset({"PRIVATE_ANALYTICS", "PUBLIC_ANALYTICS", "PUBLIC_BETTING_RELATED"})


def _audit_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def production_canary_runtime_summary(
    *, assignment: Mapping[str, Any] | None, diagnostic: Mapping[str, Any] | None,
    context_assessment: Mapping[str, Any] | None, budget_snapshot: Mapping[str, Any] | None,
    legacy_probe: str, legacy_probe_reason: str | None,
) -> dict[str, Any]:
    """One operational answer for assignment, effect, fallback, and LLM timing."""
    assignment, diagnostic = dict(assignment or {}), dict(diagnostic or {})
    context_assessment, budget_snapshot = dict(context_assessment or {}), dict(budget_snapshot or {})
    attempts = list(budget_snapshot.get("attempts") or [])
    # Budget snapshots keep the raw runtime purpose while DB observability
    # normalizes it to the public taxonomy.  Accept both forms so the live
    # summary cannot silently lose critical latency before persistence.
    critical = [
        row for row in attempts
        if row.get("purpose") in {"1x2_context", "1x2_context_assessment"}
    ]
    research = [row for row in attempts if row.get("priority") in {"P2", "P3"}]
    created = _audit_dt(budget_snapshot.get("created_at"))
    deadline = _audit_dt(budget_snapshot.get("absolute_deadline"))
    critical_started = _audit_dt(critical[0].get("started_at")) if critical else None
    temporal_status = str(budget_snapshot.get("temporal_status") or "ELIGIBLE")
    # A deadline in the past is an ineligible temporal observation, not a
    # negative provider budget.  Preserve lateness separately for diagnosis.
    total_window_ms = max(0, round((deadline - created).total_seconds() * 1000)) if created and deadline else None
    preprocessing_ms = round((critical_started - created).total_seconds() * 1000) if created and critical_started else None
    # The critical call is never the final selector, so its enforced deadline is
    # `absolute_deadline - final_selection_reserve_s` — not the absolute one.  The
    # authoritative value is recorded on the attempt itself (`deadline_at`); this
    # summary must not re-derive the rule.  Reporting against `absolute_deadline`
    # is what made the 2026-09-20 run self-contradictory: it printed
    # `provider_time_available_ms=76981` while the call was cut at 46981 ms and
    # labelled `LLM_STAGE_DEADLINE_EXCEEDED`, so nothing in the line explained the
    # classification.  Hand-built/legacy snapshots have no `deadline_at`, so fall
    # back to the absolute deadline (the previous behaviour) instead of None.
    provider_deadline = (_audit_dt(critical[0].get("deadline_at")) if critical else None) or deadline
    provider_time_available_ms = max(0, round((provider_deadline - critical_started).total_seconds() * 1000)) if provider_deadline and critical_started else (
        max(0, int(budget_snapshot.get("remaining_ms") or 0)) if deadline else None
    )
    applied_delta = diagnostic.get("applied_delta")
    mutation = diagnostic.get("status") == "CANARY_APPLIED" and isinstance(applied_delta, (int, float)) and abs(applied_delta) > 1e-12
    provider_status = critical[-1].get("status") if critical else "NOT_CALLED"
    treatment_exposure = diagnostic.get("treatment_exposure")
    exposure_reason = diagnostic.get("exposure_reason")
    # Evidence can invalidate the treatment after the critical provider call
    # has already completed.  Older fallback branches left the diagnostic at
    # NOT_ATTEMPTED; derive the exposure from the physical provider audit so
    # telemetry cannot claim that a successful call never happened.
    if (
        provider_status not in {"NOT_CALLED", "NOT_ATTEMPTED"}
        and treatment_exposure == "NOT_ATTEMPTED"
        and temporal_status != "KICKOFF_DEADLINE_EXPIRED"
    ):
        treatment_exposure = "ATTEMPTED_NO_MUTATION"
        exposure_reason = exposure_reason or "EVIDENCE_INSUFFICIENT"
    return {
        "assignment": assignment.get("assigned_arm") or diagnostic.get("assigned_arm") or "CONTROL",
        "treatment_id": assignment.get("treatment_id") or diagnostic.get("treatment_id"),
        "signal_status": context_assessment.get("validation_status") or "NOT_REQUESTED",
        "provider_status": provider_status,
        "mutation_applied": bool(mutation),
        "delta": applied_delta,
        "fallback_reason": diagnostic.get("reason"),
        "legacy_probe": legacy_probe,
        "legacy_probe_reason": legacy_probe_reason,
        "llm_critical_latency_ms": sum(int(row.get("latency_ms") or 0) for row in critical) or None,
        "llm_research_latency_ms": sum(int(row.get("latency_ms") or 0) for row in research) or None,
        "total_prediction_window_ms": total_window_ms,
        "preprocessing_duration_ms": preprocessing_ms,
        "provider_time_available_ms": provider_time_available_ms,
        "actual_provider_latency_ms": critical[-1].get("latency_ms") if critical else None,
        "temporal_status": temporal_status,
        "deadline_lateness_ms": max(0, int(budget_snapshot.get("deadline_lateness_ms") or 0)),
        "treatment_eligible": diagnostic.get("treatment_eligible", temporal_status == "ELIGIBLE"),
        "treatment_exposure": treatment_exposure,
        "exposure_reason": exposure_reason,
    }


def validate_canary_probability_delta(value: str | float | None = None) -> float:
    raw = value if value is not None else os.getenv("LLM_CANARY_MAX_PROBABILITY_DELTA", "0.01")
    try:
        delta = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("INVALID_LLM_CANARY_MAX_PROBABILITY_DELTA") from exc
    if not 0.0 < delta <= 0.01:
        raise ValueError("INVALID_LLM_CANARY_MAX_PROBABILITY_DELTA")
    return delta


def _identity(spec: Mapping[str, Any]) -> dict[str, Any]:
    policy_version = "|".join((
        str(spec["policy_version"]),
        f"claim_registry={spec['claim_registry_version']}",
        f"evidence_contract={spec['evidence_contract_version']}",
    ))
    extensions = {
        "requested_model": str(spec["requested_model"]),
        "actual_model": str(spec["actual_model"]),
        "claim_registry_version": str(spec["claim_registry_version"]),
        "evidence_contract_version": str(spec["evidence_contract_version"]),
        "bounded_adjustment_policy_version": str(spec["bounded_adjustment_policy_version"]),
        "deployment_scope": str(spec["deployment_scope"]),
        "runtime_policy_identity": str(spec["runtime_policy_identity"]),
        "policy_effect": str(spec["policy_effect"]),
    }
    if spec.get("evidence_mode") == "grounded_context_v2":
        extensions.update({
            "corroborative_only_max_probability_delta": float(spec["corroborative_only_max_probability_delta"]),
            "evidence_min_items": int(spec["evidence_min_items"]),
            "evidence_min_semantic_categories": int(spec["evidence_min_semantic_categories"]),
            "assignment_version": str(spec["assignment_version"]),
            "assignment_salt": str(spec["assignment_salt"]),
        })
    market_policy_version = (
        f"{spec['market_policy_version']}|{spec['bounded_adjustment_policy_version']}|max_delta=0.010000"
    )
    if spec.get("evidence_mode") == "grounded_context_v2":
        market_policy_version += (
            f"|corroborative_only_max_delta={float(spec['corroborative_only_max_probability_delta']):.6f}"
        )
    return canonical_treatment(
        provider=str(spec["provider"]), model=str(spec["actual_model"]),
        model_fingerprint=str(spec.get("model_fingerprint") or "unknown"),
        prompt_version=str(spec["prompt_version"]), schema_version=str(spec["schema_version"]),
        policy_version=policy_version, evidence_mode=str(spec["evidence_mode"]),
        odds_mode=str(spec["odds_mode"]), thinking_mode=spec["thinking_mode"],
        feature_snapshot_version=str(spec["feature_snapshot_version"]),
        market_policy_version=market_policy_version,
        material_extensions=extensions, created_at=spec.get("created_at"),
    )


def load_production_canary_config(*, path: str | Path | None = None) -> dict[str, Any]:
    path = path or os.getenv(
        "LLM_PRODUCTION_CANARY_TREATMENT_CONFIG",
        "config/deepseek_production_early_canary.json",
    )
    config = json.loads(Path(path).read_text())
    config_version = config.get("config_version")
    if config_version not in PRODUCTION_CANARY_CONFIG_VERSIONS:
        raise ValueError("INVALID_PRODUCTION_CANARY_CONFIG_VERSION")
    spec = dict(config.get("treatment") or {})
    required = {
        "provider", "requested_model", "actual_model", "model_fingerprint", "prompt_version",
        "schema_version", "policy_version", "claim_registry_version", "evidence_contract_version",
        "feature_snapshot_version", "market_policy_version", "bounded_adjustment_policy_version",
        "deployment_scope", "runtime_policy_identity", "policy_effect", "evidence_mode", "odds_mode",
        "thinking_mode", "created_at",
    }
    missing = sorted(field for field in required if spec.get(field) in (None, ""))
    if spec.get("evidence_mode") == "grounded_context_v2":
        v2_required = {
            "corroborative_only_max_probability_delta", "evidence_min_items",
            "evidence_min_semantic_categories", "assignment_version", "assignment_salt",
        }
        missing.extend(sorted(field for field in v2_required if spec.get(field) in (None, "")))
    if missing:
        raise ValueError("INCOMPLETE_PRODUCTION_CANARY_TREATMENT:" + ",".join(missing))
    if spec["bounded_adjustment_policy_version"] != BOUNDED_ADJUSTMENT_POLICY_VERSION:
        raise ValueError("BOUNDED_ADJUSTMENT_POLICY_VERSION_MISMATCH")
    if spec["deployment_scope"] not in _PRODUCTION_SCOPES:
        raise ValueError("INVALID_PRODUCTION_CANARY_DEPLOYMENT_SCOPE")
    if spec["policy_effect"] != PRODUCTION_CANARY_POLICY_EFFECT:
        raise ValueError("INVALID_PRODUCTION_CANARY_POLICY_EFFECT")
    identity = _identity(spec)
    if spec.get("treatment_id") and spec["treatment_id"] != identity["treatment_id"]:
        raise ValueError("PRODUCTION_CANARY_TREATMENT_ID_MISMATCH")
    config["treatment"] = {**spec, "treatment_id": identity["treatment_id"], "identity": identity}
    config["max_probability_delta"] = validate_canary_probability_delta(config.get("max_probability_delta"))
    if spec.get("evidence_mode") == "grounded_context_v2":
        corroborative_cap = float(spec["corroborative_only_max_probability_delta"])
        if not 0.0 < corroborative_cap <= config["max_probability_delta"]:
            raise ValueError("INVALID_CORROBORATIVE_ONLY_MAX_PROBABILITY_DELTA")
        if int(spec["evidence_min_items"]) < 2 or int(spec["evidence_min_semantic_categories"]) < 2:
            raise ValueError("INVALID_GROUNDED_CONTEXT_V2_SUFFICIENCY")
        config["corroborative_only_max_probability_delta"] = corroborative_cap
        config["evidence_min_items"] = int(spec["evidence_min_items"])
        config["evidence_min_semantic_categories"] = int(spec["evidence_min_semantic_categories"])
    return config


def deterministic_production_assignment(cohort_key: str | int, *, percent: float,
                                        assignment_version: str, salt: str,
                                        treatment_identity: Mapping[str, Any] | None = None) -> dict[str, Any]:
    identity = dict(treatment_identity or load_production_canary_config()["treatment"]["identity"])
    assignment = deterministic_canary_assignment(
        cohort_key, percent, salt=salt, assignment_version=assignment_version,
    )
    return {
        **assignment,
        "assigned_arm": "CANARY" if assignment["assigned"] else "CONTROL",
        "assignment_salt": salt,
        "assignment_hash": hashlib.sha256(
            f"{assignment_version}:{salt}:{cohort_key}".encode("utf-8")
        ).hexdigest(),
        "treatment_id": identity["treatment_id"],
        "treatment": identity,
        "canary_percent": float(percent),
    }


def production_canary_assignment(db, *, cohort_key: str | int,
                                 config: Mapping[str, Any] | None = None,
                                 compliance_result: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Authorize and assign only an exact active Case-5 production treatment."""
    config = dict(config or load_production_canary_config())
    identity = config["treatment"]["identity"]
    base = {
        "assigned": False, "assigned_arm": "CONTROL", "treatment_id": identity["treatment_id"],
        "treatment": identity, "max_probability_delta": config["max_probability_delta"],
        "policy_effect": "NONE", "mode": PRODUCTION_CANARY_MODE,
        "corroborative_only_max_probability_delta": config.get("corroborative_only_max_probability_delta"),
        "evidence_min_items": config.get("evidence_min_items"),
        "evidence_min_semantic_categories": config.get("evidence_min_semantic_categories"),
    }
    if os.getenv("LLM_INFLUENCE_MODE", "off").strip().lower() != PRODUCTION_CANARY_MODE:
        return {**base, "reason": "PRODUCTION_CANARY_DISABLED"}
    compliance = dict(compliance_result or startup_validation())
    if compliance.get("deployment_scope") not in _PRODUCTION_SCOPES:
        return {**base, "reason": "PRODUCTION_SCOPE_REQUIRED", "compliance": compliance}
    if compliance.get("deployment_scope") != identity["material_extensions"]["deployment_scope"]:
        return {**base, "reason": "TREATMENT_RUNTIME_IDENTITY_MISMATCH", "compliance": compliance}
    if not compliance.get("deepseek_policy_effect_allowed") or compliance.get("statuses"):
        return {**base, "reason": (compliance.get("statuses") or ["COMPLIANCE_SCOPE_NOT_APPROVED"])[0],
                "compliance": compliance}
    if compliance.get("execution_capability_status") != "DISABLED" or compliance.get("real_money_execution"):
        return {**base, "reason": "EXECUTION_BOUNDARY_VIOLATION", "compliance": compliance}

    from backend.models.database import EvaluationTreatment
    from backend.services.deepseek_evaluation_service import resolve_policy_effect

    treatment = db.query(EvaluationTreatment).filter_by(treatment_id=identity["treatment_id"]).one_or_none()
    effect = resolve_policy_effect(treatment, identity)
    if effect.get("policy_effect") != "TREATMENT_ALLOWED":
        return {**base, "reason": effect.get("reason") or "CASE5_POLICY_BLOCKED",
                "case5": effect, "compliance": compliance}

    # FULL preserves the same bounded Python adjustment policy, but removes
    # deterministic cohort sampling. Identity, compliance, and kill-switch
    # checks above remain mandatory for every request.
    if treatment.state == "FULL":
        assignment = deterministic_production_assignment(
            cohort_key, percent=100.0,
            assignment_version="case5_full_v1",
            salt="case5_full_v1", treatment_identity=identity,
        )
        return {
            **base, **assignment,
            "reason": None,
            "rollout_state": "FULL",
            "policy_effect": PRODUCTION_CANARY_POLICY_EFFECT,
            "case5": effect, "compliance": compliance,
        }

    governance = Case5GovernanceConfig.from_env()
    approved_assignment = dict(effect.get("canary_assignment") or {})
    expected_assignment = {
        "percent": float(governance.early_canary_percent),
        "assignment_version": governance.canary_assignment_version,
        "assignment_salt": governance.canary_assignment_salt,
    }
    for field, value in expected_assignment.items():
        observed = approved_assignment.get(field)
        if observed is None and field == "percent":
            observed = approved_assignment.get("canary_percent")
        if str(observed) != str(value):
            return {**base, "reason": "CANARY_ASSIGNMENT_APPROVAL_MISMATCH", "case5": effect,
                    "compliance": compliance}
    assignment = deterministic_production_assignment(
        cohort_key, percent=governance.early_canary_percent,
        assignment_version=governance.canary_assignment_version,
        salt=governance.canary_assignment_salt, treatment_identity=identity,
    )
    return {
        **base, **assignment,
        "reason": None if assignment["assigned"] else "CONTROL_COHORT",
        "rollout_state": "CANARY",
        "policy_effect": PRODUCTION_CANARY_POLICY_EFFECT if assignment["assigned"] else "NONE",
        "case5": effect, "compliance": compliance,
    }


def unavailable_production_canary(*, assignment: Mapping[str, Any], control_result: Mapping[str, Any],
                                  reason: str, detail: str | None = None,
                                  context_assessment: Mapping[str, Any] | None = None) -> dict[str, Any]:
    raw_p1x2 = ((control_result.get("poisson_probs") or {}).get("p1x2") or {})
    control_probabilities = None
    if raw_p1x2:
        try:
            from backend.core.llm_bounded_influence import as_hda
            control_probabilities = as_hda(raw_p1x2)
        except (TypeError, ValueError):
            control_probabilities = None
    context = dict(context_assessment or {})
    runtime = dict(context.get("provider_runtime") or {})
    provider_status = context.get("provider_status") or runtime.get("status")
    telemetry = {}
    if context_assessment is not None:
        provider_status = str(provider_status or "NOT_CALLED")
        attempted = provider_status not in {"NOT_CALLED", "NOT_ATTEMPTED"}
        telemetry = {
            "provider_status": provider_status,
            "treatment_eligible": True,
            "treatment_exposure": "ATTEMPTED_NO_MUTATION" if attempted else "NOT_ATTEMPTED",
            "exposure_reason": "EVIDENCE_INSUFFICIENT"
            if str(reason).startswith("EVIDENCE_INSUFFICIENT") else reason,
        }
    return {
        "status": "CANARY_UNAVAILABLE" if assignment.get("assigned_arm") == "CANARY" else "CONTROL_PYTHON_ONLY",
        "reason": reason, "detail": detail,
        "assigned_arm": assignment.get("assigned_arm", "CONTROL"),
        "assignment": {key: assignment.get(key) for key in (
            "treatment_id", "assigned_arm", "bucket", "assignment_version", "assignment_salt",
            "assignment_hash", "canary_percent",
        )},
        "treatment_id": assignment.get("treatment_id"),
        "control": {
            "probabilities": control_probabilities,
            "best_bet": copy.deepcopy(control_result.get("best_bet")),
            "stake": 1.0 if control_result.get("best_bet") else 0.0,
            "stake_policy": "flat_unit_existing_policy_v1",
        },
        "published_result": copy.deepcopy(dict(control_result)),
        "prediction_authority": "PYTHON", "llm_treatment_status": "UNAVAILABLE",
        "llm_effect": "NONE", "real_money_execution": False,
        **telemetry,
    }


def run_production_canary(*, assignment: Mapping[str, Any], observed_identity: Mapping[str, Any],
                          context_assessment: Mapping[str, Any], poisson_data: Mapping[str, Any],
                          selection_kwargs: Mapping[str, Any], control_result: Mapping[str, Any],
                          market_odds: Mapping[str, Any] | None) -> dict[str, Any]:
    temporal_status = str(
        context_assessment.get("temporal_status") or context_assessment.get("validation_status") or ""
    )
    if temporal_status == "KICKOFF_DEADLINE_EXPIRED":
        output = unavailable_production_canary(
            assignment=assignment, control_result=control_result,
            reason="KICKOFF_DEADLINE_EXPIRED",
        )
        is_canary = assignment.get("assigned_arm") == "CANARY" and assignment.get("assigned")
        output.update({
            "status": "CANARY_NOT_ELIGIBLE_TEMPORAL" if is_canary else "CONTROL_NOT_ELIGIBLE_TEMPORAL",
            "llm_treatment_status": "NOT_ELIGIBLE_TEMPORAL" if is_canary else "CONTROL_NOT_CALLED",
            "treatment_eligible": False,
            "treatment_exposure": "NOT_ATTEMPTED",
            "exposure_reason": "KICKOFF_DEADLINE_EXPIRED",
            "provider_status": "NOT_ATTEMPTED",
            "signal_status": "KICKOFF_DEADLINE_EXPIRED",
        })
        return output
    if assignment.get("assigned_arm") != "CANARY" or not assignment.get("assigned"):
        control_with_probabilities = copy.deepcopy(dict(control_result))
        control_with_probabilities.setdefault("poisson_probs", copy.deepcopy(dict(poisson_data)))
        output = unavailable_production_canary(
            assignment=assignment, control_result=control_with_probabilities,
            reason=assignment.get("reason") or "CONTROL_COHORT",
        )
        output.update({
            "status": "CONTROL_PYTHON_ONLY", "llm_treatment_status": "NOT_ASSIGNED",
            "published_result": copy.deepcopy(dict(control_result)),
            "treatment_eligible": True, "treatment_exposure": "NOT_ATTEMPTED",
            "exposure_reason": "CONTROL_NOT_CALLED",
        })
        return output
    expected_identity = assignment.get("treatment") or {}
    global_cap = float(assignment["max_probability_delta"])
    composition = dict(context_assessment.get("evidence_composition") or {})
    effective_cap = global_cap
    if expected_identity.get("evidence_mode") == "grounded_context_v2":
        if not composition:
            return unavailable_production_canary(
                assignment=assignment, control_result=control_result,
                reason="EVIDENCE_COMPOSITION_MISSING", context_assessment=context_assessment,
            )
        if composition.get("provider_eligible") is not True:
            return unavailable_production_canary(
                assignment=assignment, control_result=control_result,
                reason=str(composition.get("reason") or "EVIDENCE_INSUFFICIENT"),
                context_assessment=context_assessment,
            )
        if int(composition.get("novel_evidence_count") or 0) <= 0:
            effective_cap = min(
                global_cap,
                float(assignment.get("corroborative_only_max_probability_delta") or 0.0),
            )
            if effective_cap <= 0.0:
                return unavailable_production_canary(
                    assignment=assignment, control_result=control_result,
                    reason="CORROBORATIVE_ONLY_CAP_UNAVAILABLE", context_assessment=context_assessment,
                )
    try:
        result = run_bounded_influence(
            expected_identity=expected_identity,
            observed_identity=observed_identity,
            context_assessment=context_assessment,
            poisson_data=poisson_data,
            selection_kwargs=selection_kwargs,
            control_result=control_result,
            market_odds=market_odds,
            max_probability_delta=effective_cap,
        )
    except Exception as exc:
        fallback_control = copy.deepcopy(dict(control_result))
        fallback_control.setdefault("poisson_probs", copy.deepcopy(dict(poisson_data)))
        output = unavailable_production_canary(
            assignment=assignment, control_result=fallback_control,
            reason=str(exc) or "CANARY_RECOMPUTE_FAILED", context_assessment=context_assessment,
        )
        output["published_result"] = copy.deepcopy(dict(control_result))
        output.update({
            "signal_status": context_assessment.get("validation_status"),
            "provider_status": context_assessment.get("provider_status") or (context_assessment.get("provider_runtime") or {}).get("status") or "UNAVAILABLE",
            "treatment_identity": copy.deepcopy(dict(expected_identity)),
            "evidence_composition": composition or None,
        })
        return output
    result.update({
        "global_max_probability_delta": global_cap,
        "mutation_cap_basis": composition.get("mutation_cap_basis") or "LEGACY_EVIDENCE_POLICY",
        "novel_evidence_count": int(composition.get("novel_evidence_count") or 0),
        "corroborative_evidence_count": int(composition.get("corroborative_evidence_count") or 0),
        "evidence_categories": list(composition.get("evidence_categories") or []),
        "evidence_regime": composition.get("evidence_regime") or "legacy_evidence_policy",
    })
    return {
        "status": "CANARY_APPLIED", "reason": None,
        "assigned_arm": "CANARY",
        "assignment": {key: assignment.get(key) for key in (
            "treatment_id", "assigned_arm", "bucket", "assignment_version", "assignment_salt",
            "assignment_hash", "canary_percent",
        )},
        "treatment_id": assignment.get("treatment_id"),
        "prediction_authority": "PYTHON_WITH_BOUNDED_LLM_SIGNAL",
        "llm_treatment_status": "AVAILABLE", "llm_effect": PRODUCTION_CANARY_POLICY_EFFECT,
        "signal_status": context_assessment.get("validation_status"),
        "provider_status": context_assessment.get("provider_status") or "SUCCESS",
        "treatment_identity": copy.deepcopy(dict(expected_identity)),
        "evidence_composition": composition or None,
        "real_money_execution": False,
        **result,
        "published_result": copy.deepcopy(result["treatment_market_result"]),
    }


def canary_assignment_id(*, cohort_key: int | str, treatment_id: str,
                         assignment_version: str, assignment_salt: str) -> str:
    encoded = json.dumps({
        "cohort_key": cohort_key, "treatment_id": treatment_id,
        "assignment_version": assignment_version, "assignment_salt": assignment_salt,
    }, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def canary_observation_id(*, prediction_id: str, treatment_id: str,
                          assignment_version: str) -> str:
    if not str(prediction_id or "").strip():
        raise ValueError("PREDICTION_ID_REQUIRED_FOR_CANARY_OBSERVATION")
    encoded = json.dumps({
        "prediction_id": str(prediction_id), "treatment_id": treatment_id,
        "assignment_version": assignment_version,
    }, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def canary_snapshot_id(*, match_id: int | str, treatment_id: str, assignment_version: str) -> str:
    """Legacy assignment-snapshot id retained only for historical readers."""
    encoded = json.dumps({
        "match_id": match_id, "treatment_id": treatment_id,
        "assignment_version": assignment_version,
    }, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
