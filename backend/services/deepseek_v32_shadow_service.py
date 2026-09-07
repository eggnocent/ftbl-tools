"""Persistence boundary for asynchronous V3.2-512 shadow mirror research."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from sqlalchemy.exc import IntegrityError

from backend.core.deepseek_compact_candidate import classify_benchmark_response
from backend.core.deepseek_v32_shadow_mirror import (
    V32_SHADOW_MIRROR_COLLECTION_VERSION,
    V32_SHADOW_MIRROR_TREATMENT_ID,
    evidence_snapshot_hash,
    load_v32_shadow_mirror_config,
    mirror_eligibility,
    shadow_observation_id as _canonical_shadow_observation_id,
)
from backend.core.llm_evidence import compact_semantic_evidence
from backend.models.database import EvaluationTreatment, LLMV32ShadowObservation


logger = logging.getLogger(__name__)
_MIRROR_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, int(os.getenv("LLM_V32_SHADOW_MIRROR_WORKERS", "1"))),
    thread_name_prefix="deepseek-v32-shadow",
)

_PROVIDER_FAILURES = {
    "PROVIDER_TIMEOUT", "PROVIDER_RATE_LIMIT", "PROVIDER_5XX", "PROVIDER_AUTH",
    "PROVIDER_CONNECTION", "CIRCUIT_OPEN", "LLM_DEADLINE_EXCEEDED",
    "LLM_GLOBAL_BUDGET_EXHAUSTED", "PROBE_SKIPPED_BUDGET", "PROVIDER_RETRY_EXHAUSTED",
}
_POLICY_SKIP_STATUSES = {
    "V32_RESEARCH_SHADOW_ONLY_REQUIRED",
    "V32_SHADOW_MIRROR_TREATMENT_MISMATCH",
}


def shadow_observation_id_for_prediction(prediction_id: str) -> str:
    return _canonical_shadow_observation_id(prediction_id)


# Public alias used by callers/tests; the canonical implementation lives in core.
shadow_observation_id = shadow_observation_id_for_prediction


def _runtime_ready(treatment: EvaluationTreatment | None, expected_identity: Mapping[str, Any]) -> str | None:
    if treatment is None:
        return "UNKNOWN_UNREGISTERED_TREATMENT"
    if treatment.identity_json != dict(expected_identity):
        return "TREATMENT_IDENTITY_MISMATCH"
    if treatment.state != "SHADOW" or treatment.approved_treatment_id is not None:
        return "V32_SHADOW_STATE_REQUIRED"
    if treatment.promotion_decision != "NO_CHANGE":
        return "V32_PROMOTION_DECISION_MUST_BE_NO_CHANGE"
    if treatment.kill_switch_active:
        return "KILL_SWITCH_ACTIVE"
    return None


def _budget_skip_reason(budget, config: Mapping[str, Any]) -> str | None:
    if budget is None:
        return None
    if (
        getattr(budget, "temporal_status", None) == "KICKOFF_DEADLINE_EXPIRED"
        or getattr(budget, "status", None) == "KICKOFF_DEADLINE_EXPIRED"
    ):
        return "KICKOFF_DEADLINE_EXPIRED"
    if getattr(budget, "status", "ACTIVE") != "ACTIVE":
        return str(getattr(budget, "status", None) or "BUDGET_UNAVAILABLE")
    now = datetime.now(timezone.utc)
    deadline = (budget.deadline_for(purpose='v32_shadow_mirror')
                if callable(getattr(budget, 'deadline_for', None)) else budget.absolute_deadline)
    remaining_s = (deadline - now).total_seconds()
    required_headroom = max(
        float(config.get("minimum_safe_remaining_seconds") or 0.0),
        float(getattr(budget.config, "estimated_request_s", 0.0)),
    )
    if remaining_s < required_headroom:
        return "PROBE_SKIPPED_DEADLINE_HEADROOM"
    cfg = budget.config
    if (cfg.max_total_calls - budget.calls_started) <= cfg.canonical_reserved_slots:
        return "PROBE_SKIPPED_BUDGET"
    if (cfg.max_logical_calls - budget.logical_calls_started) <= 1:
        return "PROBE_SKIPPED_BUDGET"
    return None


def _default_assessment_runner(request: Mapping[str, Any], *, budget=None, config=None) -> dict[str, Any]:
    from backend.services.llm_service import _candidate_compact_assessment_v32
    from backend.core.deepseek_compact_candidate import load_compact_candidate_config, candidate_identity_for_cap
    generation_config = load_compact_candidate_config()
    mirror_config = config or load_v32_shadow_mirror_config()
    if candidate_identity_for_cap(generation_config, 512)["treatment_id"] != mirror_config.get("treatment_id"):
        raise ValueError("V32_SHADOW_MIRROR_TREATMENT_MISMATCH")
    return _candidate_compact_assessment_v32(
        candidate=copy.deepcopy(dict(request["candidate"])),
        evidence_snapshot=copy.deepcopy(dict(request["evidence_snapshot"])),
        use_case="1x2_context", model="deepseek-v4-flash", physical_max_tokens=512,
        budget=budget, priority="P3", config=generation_config, purpose="v32_shadow_mirror",
    )


def _response_contract(assessment: Mapping[str, Any], snapshot: Mapping[str, Any]) -> dict[str, Any]:
    status = str(assessment.get("validation_status") or "UNKNOWN")
    payload = assessment.get("provider_payload")
    diagnostic = dict(assessment.get("invalid_payload_diagnostic") or {})
    schema_valid = status == "VALID"
    semantic_valid = status == "VALID"
    expected_ids = set(snapshot.get("prompt_evidence_ids") or [])
    if isinstance(payload, dict):
        claims = [claim for claim in payload.get("claims") or [] if isinstance(claim, dict)]
        schema_valid = set(payload) == {"assessment", "target_outcome", "claims"} and all(
            set(claim) == {"claim_type", "subject", "evidence_ids", "direction"}
            for claim in claims
        ) and len(claims) <= 3
    else:
        claims = [claim for claim in diagnostic.get("claims") or [] if isinstance(claim, dict)]
        schema_valid = bool(diagnostic and set(diagnostic.get("field_names") or []) == {
            "assessment", "target_outcome", "claims",
        })
    claimed_ids = {
        str(evidence_id) for claim in claims for evidence_id in claim.get("evidence_ids") or []
    }
    evidence_valid = bool(schema_valid and claimed_ids <= expected_ids)
    prompt_items = compact_semantic_evidence(dict(snapshot), use_case="1x2_context")
    odds_leakage = any(
        item.get("semantic") == "odds_quote" or str(item.get("evidence_id") or "").startswith("odds.")
        for item in prompt_items
    )
    return {
        "schema_valid": schema_valid,
        "semantic_valid": semantic_valid and evidence_valid,
        "evidence_valid": evidence_valid,
        "claimed_evidence_ids": sorted(claimed_ids),
        "odds_leakage": odds_leakage,
        "claims": claims,
    }


def _provider_failure(status: str) -> bool:
    return status in _PROVIDER_FAILURES or status.startswith("PROVIDER_")


def collect_v32_shadow_observation(
    db, *, request: Mapping[str, Any], budget=None,
    assessment_runner: Callable[..., dict[str, Any]] | None = None,
    config: Mapping[str, Any] | None = None,
) -> LLMV32ShadowObservation:
    """Collect one mirror observation without reading or writing production output.

    The production result is intentionally ignored.  A deep copy is accepted in
    the request only so integration tests can prove it is unchanged.
    """
    config = dict(config or load_v32_shadow_mirror_config())
    expected_identity = dict(config["treatment_identity"])
    treatment_id = str(config["treatment_id"])
    if treatment_id != V32_SHADOW_MIRROR_TREATMENT_ID:
        raise ValueError("V32_SHADOW_MIRROR_TREATMENT_MISMATCH")
    prediction_id = str(request.get("prediction_id") or "")
    match_id = int(request["match_id"])
    observation_id = shadow_observation_id_for_prediction(prediction_id)
    existing = db.query(LLMV32ShadowObservation).filter_by(observation_id=observation_id).one_or_none()
    if existing is not None:
        return existing

    snapshot = copy.deepcopy(dict(request.get("evidence_snapshot") or {}))
    eligibility = mirror_eligibility(snapshot or None, config=config)
    candidate = dict(request.get("candidate") or {})
    candidate_blocker = None
    if candidate.get("subject_id") in (None, "") or candidate.get("selection") not in {"Home", "Draw", "Away"}:
        candidate_blocker = "CANDIDATE_UNAVAILABLE"
    runtime_blocker = _runtime_ready(
        db.query(EvaluationTreatment).filter_by(treatment_id=treatment_id).one_or_none(),
        expected_identity,
    )
    budget_blocker = _budget_skip_reason(budget, config)
    # Temporal expiry wins over evidence/candidate diagnostics: the provider was
    # intentionally not eligible, rather than failing an attempted treatment.
    blocker = runtime_blocker or budget_blocker or (None if eligibility.get("eligible") else eligibility.get("reason")) \
        or candidate_blocker
    row = LLMV32ShadowObservation(
        observation_id=observation_id, prediction_id=prediction_id, match_id=match_id,
        treatment_id=treatment_id, collection_version=str(config["collection_version"]),
        evidence_snapshot_id=snapshot.get("evidence_snapshot_id"),
        evidence_snapshot_hash=evidence_snapshot_hash(snapshot) if snapshot else None,
        eligible=bool(eligibility.get("eligible") and runtime_blocker is None),
        status="STARTED", production_assignment=str(request.get("production_assignment") or "CONTROL"),
        production_effect="NONE", shadow_only=True, pit_valid=(eligibility.get("pit") or {}).get("pit_valid"),
        physical_max_tokens=512,
        evidence_json={
            "evidence_snapshot_id": snapshot.get("evidence_snapshot_id"),
            "roles": {str(item.get("evidence_id")): item.get("model_usage_role") for item in snapshot.get("items") or []},
            "categories": (eligibility.get("composition") or {}).get("evidence_categories") or [],
            "composition": eligibility.get("composition") or {},
            "prompt_evidence_ids": list(snapshot.get("prompt_evidence_ids") or []),
        },
        v2_pair_json=copy.deepcopy(dict(request.get("v2_assessment") or {})) or None,
    )
    if row.v2_pair_json is not None:
        row.v2_pair_json = {
            **row.v2_pair_json,
            "v2_valid": row.v2_pair_json.get("validation_status") == "VALID",
        }
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.query(LLMV32ShadowObservation).filter_by(observation_id=observation_id).one()
        return existing

    if blocker:
        row.skip_reason = str(blocker)
        row.status = "SKIPPED_TEMPORAL_DEADLINE" if str(blocker) == "KICKOFF_DEADLINE_EXPIRED" else "SKIPPED_BUDGET" if str(blocker).startswith("PROBE_SKIPPED") else "SKIPPED_EVIDENCE" \
            if not eligibility.get("eligible") else "SKIPPED_GOVERNANCE"
        row.completed_at = datetime.utcnow()
        db.commit()
        return row

    runner = assessment_runner or _default_assessment_runner
    try:
        assessment = runner(copy.deepcopy(dict(request)), budget=budget, config=config)
    except Exception as exc:  # mirror exceptions are data, never production failures
        error_code = str(exc).split(":", 1)[0]
        assessment = {
            "validation_status": error_code if error_code in _POLICY_SKIP_STATUSES else "PROVIDER_RUNTIME_ERROR",
            "raw": {"assessment": "unavailable", "claims": []},
            "provider_runtime": {"status": error_code if error_code in _POLICY_SKIP_STATUSES else "PROVIDER_RUNTIME_ERROR", "detail": str(exc)[:500]},
            "treatment_id": treatment_id, "production_effect": False,
        }
    status = str(assessment.get("validation_status") or "UNKNOWN")
    runtime = dict(assessment.get("provider_runtime") or {})
    physical = dict(runtime.get("physical_request") or {})
    contract = _response_contract(assessment, snapshot)
    finish_reason = runtime.get("finish_reason")
    classification = classify_benchmark_response(
        finish_reason=finish_reason, schema_valid=contract["schema_valid"],
        semantic_valid=contract["semantic_valid"], evidence_valid=contract["evidence_valid"],
    )
    if status in _POLICY_SKIP_STATUSES:
        classification = "SKIPPED_GOVERNANCE"
    elif status in {"PROBE_SKIPPED_BUDGET", "LLM_GLOBAL_BUDGET_EXHAUSTED", "LLM_STAGE_DEADLINE_EXCEEDED"}:
        classification = "SKIPPED_BUDGET"
    elif _provider_failure(status):
        classification = "PROVIDER_FAILURE"
    actual_physical_cap = int(physical.get("max_tokens") or 512)
    if actual_physical_cap != 512:
        classification = "GENERATION_POLICY_MISMATCH"
    payload = assessment.get("provider_payload")
    raw = dict(assessment.get("raw") or {})
    row.status = classification
    if classification in {"SKIPPED_GOVERNANCE", "SKIPPED_BUDGET"}:
        row.skip_reason = status
    row.finish_reason = finish_reason
    row.assessment = raw.get("assessment")
    row.target_outcome = raw.get("target_outcome")
    row.claim_count = len(contract["claims"])
    _contract_observed = classification not in {"PROVIDER_FAILURE", "SKIPPED_BUDGET", "SKIPPED_GOVERNANCE"}
    row.schema_valid = contract["schema_valid"] if _contract_observed else None
    row.semantic_valid = contract["semantic_valid"] if _contract_observed else None
    row.evidence_valid = contract["evidence_valid"] if _contract_observed else None
    row.odds_leakage = contract["odds_leakage"]
    _hash_payload = payload if isinstance(payload, dict) else (
        assessment.get("invalid_payload_diagnostic") or None
    )
    row.response_hash = hashlib.sha256(json.dumps(
        _hash_payload, sort_keys=True, separators=(",", ":"), default=str,
    ).encode("utf-8")).hexdigest() if _hash_payload is not None else None
    row.completion_tokens = runtime.get("completion_tokens")
    row.latency_ms = runtime.get("latency_ms")
    row.provider = runtime.get("provider") or (assessment.get("runtime_identity") or {}).get("provider")
    row.model = runtime.get("response_model") or (assessment.get("runtime_identity") or {}).get("actual_model")
    row.model_fingerprint = runtime.get("system_fingerprint")
    row.physical_max_tokens = actual_physical_cap
    row.claims_json = {
        "claims": contract["claims"], "claimed_evidence_ids": contract["claimed_evidence_ids"],
    }
    row.provider_runtime_json = runtime
    row.error_detail = runtime.get("detail")
    row.completed_at = datetime.utcnow()
    db.commit()
    return row


def schedule_v32_shadow_observation(
    *, request: Mapping[str, Any], budget=None,
    assessment_runner: Callable[..., dict[str, Any]] | None = None,
    config: Mapping[str, Any] | None = None,
) -> Future:
    """Schedule lower-priority research only after the caller has published.

    A separate session is mandatory: request-scoped SQLAlchemy sessions are not
    thread-safe.  Completion also reconciles the shared attempt ledger while
    preserving the production treatment stored on the prediction aggregate.
    """
    frozen_request = copy.deepcopy(dict(request))
    frozen_config = copy.deepcopy(dict(config or load_v32_shadow_mirror_config()))

    def _run():
        from backend.models.database import SessionLocal
        db = SessionLocal()
        try:
            row = collect_v32_shadow_observation(
                db, request=frozen_request, budget=budget,
                assessment_runner=assessment_runner, config=frozen_config,
            )
            if budget is not None:
                from backend.services.llm_observability_service import persist_budget_observability
                persist_budget_observability(
                    db, budget_snapshot=budget.snapshot(),
                    treatment_identity=frozen_config["treatment_identity"],
                    preserve_prediction_treatment=True,
                )
                db.commit()
            logger.info(
                "[V3.2-Shadow] prediction_id=%s match_id=%s status=%s production_effect=NONE",
                frozen_request.get("prediction_id"), frozen_request.get("match_id"), row.status,
            )
            return row.observation_id
        except Exception:
            db.rollback()
            logger.exception(
                "[V3.2-Shadow] asynchronous mirror failed (production already published) prediction_id=%s",
                frozen_request.get("prediction_id"),
            )
            return None
        finally:
            db.close()

    return _MIRROR_EXECUTOR.submit(_run)
