import re
import os
import math
import time
import json
import copy
import hashlib
import logging
from datetime import datetime, timezone
from concurrent.futures import Future, ThreadPoolExecutor

from backend.core.config import (
    _ollama_client,
    OllamaReActError,
    _LLM_PROVIDER,
    SYSTEM_PROMPT_REACT,
    SYSTEM_PROMPT_REACT_STRUCTURED,
    SYSTEM_PROMPT,
    DEFAULT_MODEL,
    _UEFA_COMPETITIONS,
    _DOMESTIC_CUPS,
    _NT_COMPETITIONS,
)
from backend.core.math.ensemble import (
    _compute_ensemble_markets,
    compact_market_probabilities,
)
from backend.core.math.knockout import knockout_lambda_factor
from backend.core.math.poisson import _apply_l5_momentum, _first_not_none
from backend.core.prediction.offensive_efficiency import evaluate_offensive_efficiency
from backend.core.prediction.uefa_phase_policy import format_uefa_phase_prompt
from backend.core.prediction.uefa_phase_rollout import paired_uefa_lambdas
from backend.core.prediction.domestic_cup_policy import (
    build_domestic_cup_control_fallback,
    evaluate_domestic_cup_policy,
)
from backend.core.formatters.team import _format_team_section
from backend.core.formatters.lineup import _format_lineup_section, _format_player_stats_section
from backend.core.formatters.odds import _format_odds_section
from backend.core.formatters.h2h import _format_h2h
from backend.core.formatters.poisson import _format_poisson_section
from backend.core.formatters.ah_form import _format_ah_form_section
from backend.services.market_service import _python_select_markets
from backend.core.llm_provider import (
    chat_stream, chat_structured_logprobs, get_last_request_metadata, get_last_response_metadata,
    provider_identity, resolve_model,
)
from backend.core.llm_runtime_policy import (
    LLMContractError,
    LLMDeferredError,
    POLICY_VERSION,
    PROMPT_VERSION,
    SCHEMA_VERSION,
    execute_canonical,
    input_fingerprint,
    resolve_llm_failure_policy,
    validate_turn1_payload,
)
from backend.core.prediction.llm_1x2_bounded_policy import (
    POLICY_VERSION as BOUNDED_1X2_POLICY_VERSION,
    active_arm as bounded_1x2_active_arm,
    experimental_policy_weight,
    llm_signal,
    load_settings as load_bounded_1x2_settings,
    treatment_identity as bounded_1x2_treatment_identity,
)
from backend.core.bet_candidate import build_candidate, market_economic_fingerprint
from backend.core.llm_evidence import (
    CLAIM_REGISTRY_VERSION,
    GROUNDED_CONTEXT_V2,
    EvidenceValidationError,
    allowed_claim_codes,
    atomic_claim_registry,
    atomic_claim_schema,
    build_evidence_snapshot,
    compact_atomic_claim_schema,
    compact_semantic_evidence,
    evidence_for_prompt,
    evidence_sufficiency,
    validate_atomic_claim_assessment,
    validate_claim_assessment,
    validate_compact_atomic_claim_assessment,
)
from backend.core.prediction_llm_budget import (
    LLMBudgetError,
    PredictionLLMBudget,
    get_or_create_budget,
)
from backend.core.llm_observability import prompt_metadata

import ollama

logger = logging.getLogger(__name__)


def lambda_placeholder_default(home_stats: dict, away_stats: dict) -> bool:
    """True bila λ memakai placeholder `DEFAULT_1.3` (rantai xG kosong).

    Cerminan `_lam_source` di prediction_service: sisi tanpa `xg_<side>_pm`/
    `xg_per_match` → λ default. DC-ratings (MLE opponent-adjusted) adalah
    penyelamat nyata → bukan placeholder telanjang.
    """
    placeholder_sides = [
        st for side, st in (("home", home_stats), ("away", away_stats))
        if not (st.get(f"xg_{side}_pm") or st.get("xg_per_match"))
    ]
    if not placeholder_sides:
        return False
    return not all(st.get("dc_lambda") for st in placeholder_sides)


def _selector_input_snapshot(selection_kwargs: dict) -> dict:
    """Return an isolated selector input graph for a production or shadow arm.

    The selector writes derived telemetry into its input payload. Every arm
    must begin from the same pre-selector graph, so a diagnostic arm cannot
    become an implicit input to a later counterfactual.
    """
    return copy.deepcopy(selection_kwargs)


def _case5_policy_effect(treatment_identity: dict) -> dict:
    """Case 5 runtime boundary for the bounded arm.

    An environment mode/revalidated id is not a promotion authorization.  The
    treatment must also exist in the manual Case 5 registry and be in CANARY or
    FULL.  Any registry/schema failure is intentionally Python-only.
    """
    from backend.core.deepseek_compliance import compliance_policy_effect
    _compliance = compliance_policy_effect()
    if _compliance.get("policy_effect") != "TREATMENT_ALLOWED":
        return {"policy_effect": "PYTHON_ONLY", "reason": _compliance.get("reason"),
                "compliance": _compliance.get("compliance")}
    content: str | None = None
    _runtime: dict = {}
    try:
        from backend.models.database import EvaluationTreatment, SessionLocal
        from backend.services.deepseek_evaluation_service import resolve_policy_effect
        db = SessionLocal()
        try:
            row = db.query(EvaluationTreatment).filter_by(
                treatment_id=treatment_identity.get("treatment_id")
            ).one_or_none()
            return resolve_policy_effect(row, treatment_identity)
        finally:
            db.close()
    except Exception as exc:
        logger.warning("[Case5] treatment registry unavailable; fail closed to Python-only: %s", exc)
        return {"policy_effect": "PYTHON_ONLY", "reason": "CASE5_REGISTRY_UNAVAILABLE"}


_BOUNDED_1X2_ALLOWED_FIELDS = {
    "confidence", "raw_confidence", "reasoning", "selection_authority",
    "llm_signal", "experimental_policy_weight_requested",
    "experimental_policy_weight_applied", "confidence_before_llm",
    "confidence_after_llm", "llm_bounded", "llm_boost",
}


def _bounded_1x2_economic_contract(result: dict) -> dict:
    """All fields that must remain invariant between Python-base and bounded."""
    contract = copy.deepcopy(result)
    contract.pop("_ou_replay", None)  # immutable research inputs are not economic outputs
    one_x_two = contract.get("1x2")
    if isinstance(one_x_two, dict):
        for key in _BOUNDED_1X2_ALLOWED_FIELDS:
            one_x_two.pop(key, None)
    return contract


def _bounded_1x2_integrity(base: dict, bounded: dict) -> dict:
    base_contract = _bounded_1x2_economic_contract(base)
    bounded_contract = _bounded_1x2_economic_contract(bounded)
    def _digest(value: dict) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()
    violated = base_contract != bounded_contract
    return {
        "status": "BOUNDED_MUTATION_VIOLATION" if violated else "VALID",
        "allowed_mutations": sorted(_BOUNDED_1X2_ALLOWED_FIELDS),
        "economic_contract_equal": not violated,
        "python_base_contract_hash": _digest(base_contract),
        "bounded_contract_hash": _digest(bounded_contract),
    }


def _bind_shadow_collection(result: dict, assignment: dict | None) -> None:
    """Bind an assigned row to its frozen research identity, never to policy effect."""
    if not assignment or not assignment.get("assigned"):
        return
    from backend.core.shadow_collection import runtime_identity_status
    policy = result.get("llm_1x2_policy") or {}
    observed = dict(policy.get("treatment_identity") or {})
    mismatch = runtime_identity_status(assignment, observed)
    collection = dict(assignment)
    collection.update({
        "runtime_identity_status": mismatch or "VALID",
        "llm_status": result.get("llm_status", "UNAVAILABLE"),
        "evidence_status": (result.get("llm_1x2_context_assessment") or {}).get("validation_status", "UNAVAILABLE"),
        "denominator_status": "ASSIGNED",
        "observed_treatment_identity": observed,
    })
    result["shadow_collection"] = collection
    if isinstance(policy, dict):
        # The frozen identity is the cohort key.  The observed identity remains
        # retained above for contamination detection and can make the row
        # explicitly ineligible; it must not create a mixed treatment pool.
        policy["treatment_identity"] = dict(assignment["treatment"])


def _bind_paper_trading_experiment(result: dict, assignment: dict | None) -> None:
    """Make an optional paper arm explicit even when enrichment fails early."""
    if assignment is None or "paper_trading_experiment" in result:
        return
    reason = assignment.get("reason") or ("LLM_" + str(result.get("llm_status") or "UNAVAILABLE"))
    result["paper_trading_experiment"] = {
        "status": "PAPER_TREATMENT_UNAVAILABLE",
        "reason": reason,
        "policy_effect": "NONE",
        "paper_trading": True,
        "real_money_execution": False,
        "treatment_id": (assignment.get("treatment") or {}).get("treatment_id"),
    }


def _bind_production_canary_fallback(result: dict, assignment: dict | None) -> None:
    """Keep the assigned cohort auditable while publishing Python on failure."""
    if assignment is None or "production_canary" in result:
        return
    from backend.core.production_early_canary import unavailable_production_canary

    reason = assignment.get("reason") or ("LLM_" + str(result.get("llm_status") or "UNAVAILABLE"))
    result["production_canary"] = unavailable_production_canary(
        assignment=assignment, control_result=result, reason=reason,
    )


_EVIDENCE_CLAIM_SCHEMA = {
    "type": "object",
    "properties": {
        "claim_code": {"type": "string"},
        "direction": {"type": "string", "enum": ["supports", "opposes", "mixed"]},
        "evidence_ids": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["claim_code", "direction", "evidence_ids"],
    "additionalProperties": False,
}
_MARKET_CANDIDATE_SCHEMA = {"type":"object","properties":{
    "subject_id":{"type":"string"}, "evidence_snapshot_id":{"type":"string"},
    "assessment":{"type":"string","enum":["support","oppose","neutral","unavailable"]},
    "claims":{"type":"array","items":_EVIDENCE_CLAIM_SCHEMA}, "analysis":{"type":"string"}},
    "required":["subject_id","evidence_snapshot_id","assessment","claims","analysis"], "additionalProperties":False}
_EVIDENCE_SIGNAL_V2_SCHEMA = {"type":"object","properties":{
    "subject_id":{"type":"string"}, "evidence_snapshot_id":{"type":"string"},
    "assessment":{"type":"string","enum":["support","oppose","neutral","unavailable"]},
    "target_outcome":{"type":"string","enum":["Home","Draw","Away"]},
    "reason_codes":{"type":"array","items":{"type":"string"}},
    "claims":{"type":"array","items":_EVIDENCE_CLAIM_SCHEMA}, "analysis":{"type":"string"}},
    "required":["subject_id","evidence_snapshot_id","assessment","target_outcome","reason_codes","claims","analysis"],
    "additionalProperties":False}


def _parse_assessment_json(content):
    if not content or not str(content).strip():
        raise ValueError("EMPTY_LLM_RESPONSE")
    try:
        return json.loads(content)
    except (json.JSONDecodeError, TypeError) as error:
        raise ValueError("INVALID_LLM_JSON") from error


def _candidate_shadow_assessment(
    *, candidate: dict, evidence_snapshot: dict, use_case: str, model: str,
    budget: PredictionLLMBudget | None = None, priority: str | None = None,
    min_evidence_items: int = 2, min_semantic_categories: int = 2,
    generation_policy: dict | None = None,
    production_expected_thinking_mode: bool | None = None,
) -> dict:
    """Exact-candidate DeepSeek assessment; never changes Python economics."""
    _subject_id = candidate.get("candidate_evaluation_id") or candidate.get("subject_id")
    if not _subject_id:
        return {"validation_status": "EVIDENCE_INVALID", "raw": {
            "subject_id": None, "evidence_snapshot_id": evidence_snapshot.get("evidence_snapshot_id"),
            "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False,
        }}
    prompt_evidence = evidence_for_prompt(evidence_snapshot, use_case=use_case)
    is_v2 = evidence_snapshot.get("mode") == GROUNDED_CONTEXT_V2
    composition = evidence_sufficiency(
        evidence_snapshot, use_case=use_case, min_items=min_evidence_items,
        min_semantic_categories=min_semantic_categories,
    ) if is_v2 else {
        "provider_eligible": bool(prompt_evidence),
        "reason": None if prompt_evidence else "EVIDENCE_INSUFFICIENT_ITEMS",
        "grounded_evidence_count": len(prompt_evidence),
        "novel_evidence_count": sum(1 for item in prompt_evidence if item.get("model_usage_role") == "NOVEL_CONTEXT"),
        "corroborative_evidence_count": sum(1 for item in prompt_evidence if item.get("model_usage_role") == "CORROBORATIVE_MODEL_INPUT"),
        "evidence_categories": sorted({str(item.get("semantic_type")) for item in prompt_evidence}),
        "mutation_cap_basis": "LEGACY_EVIDENCE_POLICY", "evidence_regime": "legacy_evidence_policy",
    }
    if not composition["provider_eligible"]:
        return {"validation_status": "EVIDENCE_INSUFFICIENT", "raw": {
            "subject_id": _subject_id,
            "evidence_snapshot_id": evidence_snapshot["evidence_snapshot_id"],
            "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False,
        }, "evidence_composition": composition}
    _candidate_prompt = dict(candidate)
    if evidence_snapshot.get("odds_mode") == "blinded":
        for _field in ("odds", "odds_source", "odds_snapshot_at", "market_snapshot_id", "python_fair_odds", "python_expected_return", "python_edge", "python_price_edge"):
            _candidate_prompt.pop(_field, None)
    v2_contract = (
        " Each EvidenceItem includes model_usage_role. CORROBORATIVE_MODEL_INPUT is already reflected in the Python baseline; "
        "never claim Python omitted or independently gained that information. NOVEL_CONTEXT is the only potentially novel input. "
        "Return target_outcome equal to the supplied selection and reason_codes exactly matching claim_code values."
        if is_v2 else ""
    )
    prompt = (
        "Assess exactly this immutable betting candidate. Do not propose another line, odds, probability, edge, stake, or best bet. "
        "Return only registered claim_code values supported by the supplied evidence_id values. "
        "Use at most three strongest claims and keep analysis under 40 words. Do not invent facts or evidence IDs; "
        "missing data is not evidence, and probable lineup information is not confirmed. Free-text analysis has no decision authority. "
        + v2_contract + " "
        f"SUBJECT_ID={_subject_id}\n"
        f"EVIDENCE_SNAPSHOT_ID={evidence_snapshot['evidence_snapshot_id']}\n"
        f"ALLOWED_CLAIM_CODES={json.dumps(allowed_claim_codes(use_case))}\n"
        f"CANDIDATE={json.dumps(_candidate_prompt, sort_keys=True)}\n"
        f"EVIDENCE_ITEMS={json.dumps(prompt_evidence, sort_keys=True)}"
    )
    # Evidence is a bounded structured assessment.  Shadow/research keeps the
    # non-thinking default, but a production canary must execute the exact
    # registered transport contract.  In particular, never label a
    # non-thinking request as a thinking treatment (or vice versa): that would
    # make every otherwise-valid canary response fail identity validation.
    if production_expected_thinking_mode is not None and generation_policy is not None:
        raise ValueError("PRODUCTION_THINKING_MODE_WITH_RESEARCH_POLICY")
    generation = {
        "temperature": 0.1, "top_p": 0.9, "physical_max_tokens": 1024,
        "allow_thinking": bool(production_expected_thinking_mode), "allow_strict_tool": True,
        "version": "evidence_structured_bounded_v1",
        "purpose": f"{use_case}_assessment", "runtime_authorization": "PRODUCTION_DEFAULT",
    }
    if generation_policy is not None:
        generation.update(dict(generation_policy))
        if generation.get("runtime_authorization") != "RESEARCH_SHADOW_ONLY":
            raise ValueError("EXPLICIT_GENERATION_POLICY_RESEARCH_ONLY")
        if generation.get("production_assignment_allowed") is not False:
            raise ValueError("BENCHMARK_PRODUCTION_ASSIGNMENT_FORBIDDEN")
    # ``physical_max_tokens`` is a hard ceiling over both hidden reasoning and
    # visible JSON.  The 1,024-token ceiling is useful for non-thinking shadow
    # calls, but it made the registered thinking canary deterministically end
    # with ``finish_reason=length``.  Let that exact treatment use the provider
    # thinking headroom and its bounded truncation retry policy instead.
    _physical_token_cap = (
        None if production_expected_thinking_mode is True
        else (1024 if generation_policy is None else None)
    )
    try:
        call_priority = priority or ("P1" if use_case == "1x2_context" else "P2")
        (content, _), _runtime = execute_canonical(lambda: chat_structured_logprobs(
            model=model, messages=[{"role":"system","content":"Return only the required JSON."},{"role":"user","content":prompt}],
            options={"temperature":float(generation["temperature"]), "top_p":float(generation["top_p"]),
                     "num_predict":int(generation["physical_max_tokens"]), "num_ctx":2048},
            json_schema=_EVIDENCE_SIGNAL_V2_SCHEMA if is_v2 else _MARKET_CANDIDATE_SCHEMA,
            want_logprobs=False,
            allow_thinking=bool(generation["allow_thinking"]),
            physical_max_tokens=_physical_token_cap,
            allow_strict_tool=True if generation_policy is None else bool(generation["allow_strict_tool"])),
            critical=call_priority == "P0",
            budget=budget, purpose=str(generation["purpose"]), priority=call_priority,
            logical_id=f"{use_case}:{_subject_id}:{evidence_snapshot['evidence_snapshot_id']}",
            observability_metadata={**prompt_metadata([{"role": "user", "content": prompt}]),
                                     "evidence_item_count_sent": len(prompt_evidence),
                                     "raw_evidence_count": len(evidence_snapshot.get("raw_evidence_items") or []),
                                     "derived_evidence_count": len(evidence_snapshot.get("derived_evidence_items") or []),
                                     "context_only_count": len(evidence_snapshot.get("context_only_items") or []),
                                     "candidate_count": 1, "evidence_snapshot_id": evidence_snapshot.get("evidence_snapshot_id"),
                                     "candidate_evaluation_id": _subject_id})
        provider_meta = get_last_response_metadata()
        request_meta = get_last_request_metadata()
        if provider_meta.get('finish_reason') == 'length':
            raise ValueError('LLM_OUTPUT_TRUNCATED')
        # Canary output is operational evidence: print the provider's compact
        # JSON response before validation so an operator can review exactly
        # what was accepted or rejected.  Do not emit the prompt/evidence
        # payload, and keep shadow/paper collection quiet.
        if production_expected_thinking_mode is True:
            logger.info("[LLM-CanaryOutput] %s", content)
        return {
            "validation_status":"VALID",
            "raw":validate_claim_assessment(
                _parse_assessment_json(content), subject_id=_subject_id,
                evidence_snapshot=evidence_snapshot, use_case=use_case,
                target_outcome=str(candidate.get("selection") or "") if is_v2 else None,
            ),
            "evidence_composition": composition,
            "provider_runtime": {**_runtime, **provider_meta, "physical_request": request_meta,
                                 "generation_policy_version": generation.get('version') if generation_policy is None else 'research_explicit'},
            "provider_status": "SUCCESS",
            "runtime_identity": {
                "provider": provider_meta.get("provider") or provider_identity(),
                "actual_model": provider_meta.get("response_model") or resolve_model(model),
                "model": provider_meta.get("response_model") or resolve_model(model),
                "model_fingerprint": provider_meta.get("system_fingerprint"),
                "thinking_mode": (request_meta.get('thinking_type') == 'enabled'
                                  if request_meta.get('thinking_type') else bool(generation['allow_thinking'])),
            },
            "provider_latency_ms": _runtime.get("latency_ms"),
        }
    except LLMDeferredError as exc:
        output = {"validation_status":exc.status, "raw":{
            "subject_id": _subject_id,
            "evidence_snapshot_id": evidence_snapshot["evidence_snapshot_id"],
            "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False,
        }, "evidence_composition": composition,
           "provider_runtime": {"status": exc.status, "detail": exc.detail}}
        if generation_policy is not None:
            output["provider_runtime"].update({
                **get_last_response_metadata(), "physical_request": get_last_request_metadata(),
            })
        return output
    except Exception as exc:
        status = str(exc).split(":",1)[0]
        output = {"validation_status":status, "raw":{
            "subject_id": _subject_id,
            "evidence_snapshot_id": evidence_snapshot["evidence_snapshot_id"],
            "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False,
        }, "evidence_composition": composition,
            "provider_runtime": {
                **get_last_response_metadata(), "status": status,
                "physical_request": get_last_request_metadata(),
            }}
        if generation_policy is not None:
            diagnostic: dict = {}
            try:
                parsed = json.loads(content or "")
                if isinstance(parsed, dict):
                    diagnostic = {
                        "field_names": sorted(parsed),
                        "analysis_present": isinstance(parsed.get("analysis"), str),
                        "subject_id": parsed.get("subject_id"),
                        "evidence_snapshot_id": parsed.get("evidence_snapshot_id"),
                        "assessment": parsed.get("assessment"),
                        "target_outcome": parsed.get("target_outcome"),
                        "reason_codes": parsed.get("reason_codes"),
                        "claims": [
                            {key: claim.get(key) for key in ("claim_code", "direction", "evidence_ids")}
                            for claim in (parsed.get("claims") or []) if isinstance(claim, dict)
                        ],
                    }
            except (json.JSONDecodeError, TypeError):
                diagnostic = {}
            output.update({
                "provider_runtime": {
                    **_runtime, "status": status, "detail": str(exc), **get_last_response_metadata(),
                    "physical_request": get_last_request_metadata(),
                },
                "invalid_payload_diagnostic": diagnostic,
            })
        return output


def _candidate_semantic_assessment_v31(
    *, candidate: dict, evidence_snapshot: dict, use_case: str, model: str,
    budget: PredictionLLMBudget | None = None, priority: str = "P3",
    config: dict | None = None,
) -> dict:
    """Research-only V3.1 producer for atomic, semantic-compatible claims.

    It deliberately does not share the production V2 prompt/schema.  The
    immutable Evidence V2 snapshot and canonical validator are reused, while
    V3.1 changes only what the provider is asked to produce.
    """
    from backend.core.deepseek_semantic_candidate import load_semantic_candidate_config

    config = dict(config or load_semantic_candidate_config())
    if config.get("runtime_authorization") != "RESEARCH_SHADOW_ONLY" \
            or config.get("production_assignment_allowed") is not False:
        raise ValueError("V31_RESEARCH_SHADOW_ONLY_REQUIRED")
    treatment = dict(config["treatment"])
    if evidence_snapshot.get("mode") != GROUNDED_CONTEXT_V2 \
            or evidence_snapshot.get("odds_mode") != "blinded":
        return {"validation_status": "EVIDENCE_INVALID", "raw": {
            "subject_id": candidate.get("subject_id"),
            "evidence_snapshot_id": evidence_snapshot.get("evidence_snapshot_id"),
            "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False,
        }}
    subject_id = candidate.get("candidate_evaluation_id") or candidate.get("subject_id")
    if not subject_id:
        return {"validation_status": "EVIDENCE_INVALID", "raw": {
            "subject_id": None, "evidence_snapshot_id": evidence_snapshot.get("evidence_snapshot_id"),
            "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False,
        }}
    composition = evidence_sufficiency(
        evidence_snapshot, use_case=use_case,
        min_items=int(treatment["evidence_min_items"]),
        min_semantic_categories=int(treatment["evidence_min_semantic_categories"]),
    )
    semantic_evidence = compact_semantic_evidence(evidence_snapshot, use_case=use_case)
    if not composition["provider_eligible"]:
        return {"validation_status": "EVIDENCE_INSUFFICIENT", "raw": {
            "subject_id": subject_id,
            "evidence_snapshot_id": evidence_snapshot["evidence_snapshot_id"],
            "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False,
        }, "evidence_composition": composition}
    candidate_prompt = {
        key: copy.deepcopy(value) for key, value in candidate.items()
        if key not in {
            "odds", "odds_source", "odds_snapshot_at", "market_snapshot_id",
            "python_fair_odds", "python_expected_return", "python_edge", "python_price_edge",
            "fair_odds", "expected_return", "edge", "price_edge", "stake", "best_bet",
        }
    }
    registry = atomic_claim_registry(use_case)
    prompt = (
        "Return one JSON object only. Each claim is ONE atomic proposition and may reference only evidence whose semantic "
        "is allowed for that claim_type. subject must match the evidence subject; subject=match is only for match-level "
        "or two-sided comparisons of the same proposition. Never combine attack and defense in one claim. "
        "Wrong: TEAM_ATTACKING_STRENGTH(home) -> [home_xg, away_xga]. "
        "Correct: TEAM_ATTACKING_STRENGTH(home)->[home_xg] plus TEAM_DEFENSIVE_WEAKNESS(away)->[away_xga]. "
        "Synthesize across atomic claims only in assessment/analysis. reason_codes must equal the unique claim_type set. "
        "CORROBORATIVE_MODEL_INPUT is already reflected in Python; do not call it novel or claim Python omitted it. "
        "Do not output probabilities, odds, EV, edge, stake, lines, or best bet. Keep each summary <=15 words and analysis <=40 words.\n"
        f"SUBJECT_ID={subject_id}\n"
        f"EVIDENCE_SNAPSHOT_ID={evidence_snapshot['evidence_snapshot_id']}\n"
        f"CLAIM_SEMANTIC_REGISTRY={json.dumps(registry, sort_keys=True, separators=(',', ':'))}\n"
        f"CANDIDATE={json.dumps(candidate_prompt, sort_keys=True, separators=(',', ':'))}\n"
        f"EVIDENCE_ITEMS={json.dumps(semantic_evidence, sort_keys=True, separators=(',', ':'))}"
    )
    messages = [
        {"role": "system", "content": "Return only the required atomic-claim JSON."},
        {"role": "user", "content": prompt},
    ]
    content: str | None = None
    runtime: dict = {}
    try:
        (content, _), runtime = execute_canonical(
            lambda: chat_structured_logprobs(
                model=model, messages=messages,
                options={
                    "temperature": float(treatment["temperature"]),
                    "top_p": float(treatment["top_p"]),
                    "num_predict": int(treatment["physical_max_tokens"]),
                    "num_ctx": 2048,
                },
                json_schema=atomic_claim_schema(use_case), want_logprobs=False,
                allow_thinking=False, allow_strict_tool=False,
            ),
            critical=False, budget=budget, purpose="latency_benchmark_v31_semantic",
            priority=priority,
            logical_id=f"v31:{use_case}:{subject_id}:{evidence_snapshot['evidence_snapshot_id']}",
            observability_metadata={
                **prompt_metadata(messages),
                "research_only": True,
                "production_effect": False,
                "evidence_item_count_sent": len(semantic_evidence),
                "evidence_snapshot_id": evidence_snapshot["evidence_snapshot_id"],
                "candidate_evaluation_id": subject_id,
                "treatment_id": treatment["treatment_id"],
            },
        )
        provider_meta = get_last_response_metadata()
        validated = validate_atomic_claim_assessment(
            json.loads(content), subject_id=str(subject_id), evidence_snapshot=evidence_snapshot,
            use_case=use_case, target_outcome=str(candidate.get("selection") or ""),
        )
        return {
            "validation_status": "VALID", "raw": validated,
            "evidence_composition": composition,
            "provider_runtime": {
                **runtime, **provider_meta, "physical_request": get_last_request_metadata(),
            },
            "runtime_identity": {
                "provider": provider_meta.get("provider") or provider_identity(),
                "actual_model": provider_meta.get("response_model") or resolve_model(model),
                "model_fingerprint": provider_meta.get("system_fingerprint"),
            },
            "treatment_id": treatment["treatment_id"],
            "research_only": True, "production_effect": False,
        }
    except LLMDeferredError as exc:
        return {
            "validation_status": exc.status,
            "raw": {"subject_id": subject_id, "evidence_snapshot_id": evidence_snapshot["evidence_snapshot_id"],
                    "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False},
            "evidence_composition": composition,
            "provider_runtime": {"status": exc.status, "detail": exc.detail,
                                 **get_last_response_metadata(), "physical_request": get_last_request_metadata()},
            "treatment_id": treatment["treatment_id"], "research_only": True, "production_effect": False,
        }
    except Exception as exc:
        diagnostic: dict = {}
        try:
            parsed = json.loads(content or "")
            if isinstance(parsed, dict):
                diagnostic = {
                    "field_names": sorted(parsed),
                    "analysis_present": isinstance(parsed.get("analysis"), str),
                    "subject_id": parsed.get("subject_id"),
                    "evidence_snapshot_id": parsed.get("evidence_snapshot_id"),
                    "assessment": parsed.get("assessment"),
                    "target_outcome": parsed.get("target_outcome"),
                    "reason_codes": parsed.get("reason_codes"),
                    "claims": [
                        {
                            **{key: claim.get(key) for key in (
                                "claim_type", "subject", "evidence_ids", "direction", "summary",
                            )},
                            "field_names": sorted(claim),
                        }
                        for claim in (parsed.get("claims") or []) if isinstance(claim, dict)
                    ],
                }
        except (json.JSONDecodeError, TypeError):
            diagnostic = {}
        status = str(exc).split(":", 1)[0]
        return {
            "validation_status": status,
            "raw": {"subject_id": subject_id, "evidence_snapshot_id": evidence_snapshot["evidence_snapshot_id"],
                    "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False},
            "evidence_composition": composition,
            "provider_runtime": {
                **runtime, "status": status, "detail": str(exc),
                **get_last_response_metadata(), "physical_request": get_last_request_metadata(),
            },
            "invalid_payload_diagnostic": diagnostic,
            "treatment_id": treatment["treatment_id"], "research_only": True, "production_effect": False,
        }


def _candidate_compact_assessment_v32(
    *, candidate: dict, evidence_snapshot: dict, use_case: str, model: str,
    physical_max_tokens: int, budget: PredictionLLMBudget | None = None,
    priority: str = "P3", config: dict | None = None,
    purpose: str | None = None,
) -> dict:
    """Research-only V3.2 compact producer; never enters production assignment."""
    from backend.core.deepseek_compact_candidate import (
        candidate_identity_for_cap,
        load_compact_candidate_config,
    )

    config = dict(config or load_compact_candidate_config())
    if config.get("runtime_authorization") != "RESEARCH_SHADOW_ONLY" \
            or config.get("production_assignment_allowed") is not False:
        raise ValueError("V32_RESEARCH_SHADOW_ONLY_REQUIRED")
    identity = candidate_identity_for_cap(config, int(physical_max_tokens))
    policy = dict(identity["material_extensions"])
    if evidence_snapshot.get("mode") != GROUNDED_CONTEXT_V2 \
            or evidence_snapshot.get("odds_mode") != "blinded":
        return {"validation_status": "EVIDENCE_INVALID", "raw": {
            "assessment": "unavailable", "target_outcome": candidate.get("selection"), "claims": [],
        }, "treatment_id": identity["treatment_id"], "research_only": True,
            "production_effect": False}
    subject_id = candidate.get("candidate_evaluation_id") or candidate.get("subject_id")
    if not subject_id:
        return {"validation_status": "EVIDENCE_INVALID", "raw": {
            "assessment": "unavailable", "target_outcome": candidate.get("selection"), "claims": [],
        }, "treatment_id": identity["treatment_id"], "research_only": True,
            "production_effect": False}
    composition = evidence_sufficiency(
        evidence_snapshot, use_case=use_case,
        min_items=int(policy["evidence_min_items"]),
        min_semantic_categories=int(policy["evidence_min_semantic_categories"]),
    )
    semantic_evidence = compact_semantic_evidence(evidence_snapshot, use_case=use_case)
    if not composition["provider_eligible"]:
        return {"validation_status": "EVIDENCE_INSUFFICIENT", "raw": {
            "assessment": "unavailable", "target_outcome": candidate.get("selection"), "claims": [],
        }, "evidence_composition": composition, "treatment_id": identity["treatment_id"],
            "research_only": True, "production_effect": False}
    candidate_prompt = {
        key: copy.deepcopy(value) for key, value in candidate.items()
        if key not in {
            "odds", "odds_source", "odds_snapshot_at", "market_snapshot_id",
            "python_fair_odds", "python_expected_return", "python_edge", "python_price_edge",
            "fair_odds", "expected_return", "edge", "price_edge", "stake", "best_bet",
        }
    }
    registry = atomic_claim_registry(use_case)
    prompt = (
        "Return exactly one compact JSON object matching the schema; do not explain reasoning outside JSON. "
        "Choose only the strongest evidence, maximum 3 claims, and do not repeat equivalent claims. "
        "Each claim is one atomic proposition. Use only evidence whose semantic is allowed for claim_type and whose "
        "subject matches. Never combine attack and defense in one claim; synthesize only via assessment. "
        "CORROBORATIVE_MODEL_INPUT is already reflected in Python and is not novel. "
        "Do not output narrative, summaries, probabilities, odds, EV, edge, stake, lines, or best bet.\n"
        f"TARGET_OUTCOME={candidate.get('selection')}\n"
        f"CLAIM_SEMANTIC_REGISTRY={json.dumps(registry, sort_keys=True, separators=(',', ':'))}\n"
        f"CANDIDATE={json.dumps(candidate_prompt, sort_keys=True, separators=(',', ':'))}\n"
        f"EVIDENCE_ITEMS={json.dumps(semantic_evidence, sort_keys=True, separators=(',', ':'))}"
    )
    messages = [
        {"role": "system", "content": "Return only compact atomic-claim JSON."},
        {"role": "user", "content": prompt},
    ]
    content: str | None = None
    runtime: dict = {}
    try:
        (content, _), runtime = execute_canonical(
            lambda: chat_structured_logprobs(
                model=model, messages=messages,
                options={
                    "temperature": float(policy["temperature"]),
                    "top_p": float(policy["top_p"]),
                    "num_predict": int(policy["physical_max_tokens"]),
                    "num_ctx": 2048,
                },
                json_schema=compact_atomic_claim_schema(use_case), want_logprobs=False,
                allow_thinking=False, allow_strict_tool=False,
            ),
            critical=False, budget=budget,
            purpose=purpose or f"latency_benchmark_v32_compact_{int(physical_max_tokens)}",
            priority=priority,
            logical_id=(
                f"v32:{purpose or 'latency_benchmark'}:{int(physical_max_tokens)}:{use_case}:{subject_id}:"
                f"{evidence_snapshot['evidence_snapshot_id']}"
            ),
            observability_metadata={
                **prompt_metadata(messages), "research_only": True, "production_effect": False,
                "evidence_item_count_sent": len(semantic_evidence),
                "evidence_snapshot_id": evidence_snapshot["evidence_snapshot_id"],
                "candidate_evaluation_id": subject_id,
                "treatment_id": identity["treatment_id"],
            },
        )
        provider_meta = get_last_response_metadata()
        validated = validate_compact_atomic_claim_assessment(
            json.loads(content), subject_id=str(subject_id), evidence_snapshot=evidence_snapshot,
            use_case=use_case, target_outcome=str(candidate.get("selection") or ""),
        )
        return {
            "validation_status": "VALID", "raw": validated,
            "provider_payload": json.loads(content),
            "evidence_composition": composition,
            "provider_runtime": {
                **runtime, **provider_meta, "physical_request": get_last_request_metadata(),
            },
            "runtime_identity": {
                "provider": provider_meta.get("provider") or provider_identity(),
                "actual_model": provider_meta.get("response_model") or resolve_model(model),
                "model_fingerprint": provider_meta.get("system_fingerprint"),
            },
            "treatment_id": identity["treatment_id"],
            "research_only": True, "production_effect": False,
        }
    except LLMDeferredError as exc:
        return {
            "validation_status": exc.status,
            "raw": {"assessment": "unavailable", "target_outcome": candidate.get("selection"), "claims": []},
            "evidence_composition": composition,
            "provider_runtime": {
                "status": exc.status, "detail": exc.detail, **get_last_response_metadata(),
                "physical_request": get_last_request_metadata(),
            },
            "treatment_id": identity["treatment_id"],
            "research_only": True, "production_effect": False,
        }
    except Exception as exc:
        diagnostic: dict = {}
        try:
            parsed = json.loads(content or "")
            if isinstance(parsed, dict):
                diagnostic = {
                    "field_names": sorted(parsed),
                    "assessment": parsed.get("assessment"),
                    "target_outcome": parsed.get("target_outcome"),
                    "claims": [
                        {**{key: claim.get(key) for key in (
                            "claim_type", "subject", "evidence_ids", "direction",
                        )}, "field_names": sorted(claim)}
                        for claim in (parsed.get("claims") or []) if isinstance(claim, dict)
                    ],
                }
        except (json.JSONDecodeError, TypeError):
            diagnostic = {}
        status = str(exc).split(":", 1)[0]
        return {
            "validation_status": status,
            "raw": {"assessment": "unavailable", "target_outcome": candidate.get("selection"), "claims": []},
            "evidence_composition": composition,
            "provider_runtime": {
                **runtime, "status": status, "detail": str(exc),
                **get_last_response_metadata(), "physical_request": get_last_request_metadata(),
            },
            "invalid_payload_diagnostic": diagnostic,
            "treatment_id": identity["treatment_id"],
            "research_only": True, "production_effect": False,
        }


# ─── ReAct Prompt Builders ────────────────────────────────────────────────────

def _format_cup_context(cup_context: dict | None, home_team: str, away_team: str) -> str:
    """Format cup/knockout context section untuk di-inject ke Turn 1 prompt."""
    if not cup_context:
        return ""
    ct = cup_context.get("competition_type", "")
    fl = cup_context.get("first_leg")
    agg = cup_context.get("aggregate")

    lines = ["\n── CUP/KNOCKOUT CONTEXT (READ FIRST) ──"]
    if ct == "uefa":
        lines.append("⚠️ UEFA KNOCKOUT MATCH — Stats already dampened for defensive cup mentality.")
        lines.append("   • Home advantage is REDUCED vs league — teams focus on aggregate, not dominating at home.")
        lines.append("   • Goals tend to be LOWER than domestic league averages — avoid high Over lines.")
        lines.append("   • 0-0, 1-0, 1-1 are the most common knockout scorelines.")
    else:
        lines.append("⚠️ DOMESTIC CUP — Squad rotation likely. Stats may overestimate quality.")
        lines.append("   • Lower scoring than league matches on average.")

    if cup_context.get("single_match"):
        lines.append("   • SINGLE-LEG tie — do not apply first-leg conservatism or assume a return leg.")

    if fl:
        lines.append(f"\nFIRST LEG ({fl.get('date','')}): {fl['home_team']} {fl['home_score']}-{fl['away_score']} {fl['away_team']}")
        if agg:
            h1, a1 = agg["home_agg_leg1"], agg["away_agg_leg1"]
            leader = agg["leader"]
            lines.append(f"AGGREGATE after leg 1 — {home_team}: {h1} | {away_team}: {a1}")
            if leader == "home":
                lines.append(f"→ {home_team} LEADS aggregate. Likely to defend and absorb — expect conservative play from {home_team}.")
                lines.append(f"→ {away_team} MUST score — will push forward, leaving space for counters.")
                lines.append(f"→ BTTS probability HIGH (away team forced to attack). Open game with counter-attack goals likely.")
                lines.append(f"→ For O/U: lean OVER if {away_team} needs 2+ goals to overturn. Draw/loss still eliminates {away_team}.")
            elif leader == "away":
                lines.append(f"→ {away_team} LEADS aggregate. {home_team} MUST score — expect open, attack-heavy game.")
                lines.append(f"→ {away_team} may absorb and counter. BTTS and higher total goals likely.")
                lines.append(f"→ 1X2: lean HOME (forced to attack) but {away_team} win or draw may suffice to progress.")
            else:
                lines.append(f"→ LEVEL on aggregate — decisive leg. Both teams push for advantage.")
                lines.append(f"→ Could be cagey (neither wants to concede first) OR open. Lean UNDER unless clear attacking mismatch.")
    else:
        lines.append("\n→ No first leg found — likely LEG 1 or single-match cup.")
        lines.append("→ Teams play cautiously in leg 1 to protect a clean sheet. 0-0 / 1-0 / 1-1 most likely.")
        lines.append("→ AVOID Over 2.5+. BTTS probability lower than league average for leg 1 knockout games.")
        lines.append("→ Home advantage exists but smaller than league context — be conservative with Home handicap confidence.")

    lines.append("── END CUP CONTEXT ──\n")
    return "\n".join(lines)


def _format_fifa_section(home_team: str, away_team: str, fr: dict | None) -> str:
    """FIFA ranking → blok KONTEKS KUALITATIF (NT saja). Sengaja BUKAN input λ:
    riset menunjukkan FIFA rank market-dominated (pasar 91% sepakat, menang saat beda)
    + kolinear dgn DC-NT → dipakai LLM sbg konteks arah/sanity lunak, JANGAN override
    odds/momentum. Lihat memory project_nt_market_audit."""
    if not fr:
        return ""
    h, a = fr.get("home") or {}, fr.get("away") or {}
    hr, ar = h.get("rank"), a.get("rank")
    if not hr or not ar:
        return ""
    _higher = home_team if hr < ar else away_team   # rank lebih kecil = lebih tinggi
    gap = fr.get("ranking_gap")
    return (
        "\n── FIFA RANKING (konteks kekuatan global, NT) ──\n"
        f"  {home_team}: #{hr} ({h.get('points')} pts) | {away_team}: #{ar} ({a.get('points')} pts)"
        f" | selisih {abs(gap) if gap is not None else '?'} peringkat → {_higher} lebih tinggi\n"
        "  (Peringkat FIFA = kekuatan jangka panjang. Pasar BIASANYA sudah memperhitungkannya — "
        "pakai sebagai konteks arah & sanity check, JANGAN menimpa sinyal odds/momentum.)\n"
    )


def _format_player_module_section(pm: dict | None) -> str:
    """Player module → blok KONTEKS prompt: apakah XI hari ini menyimpang dari kekuatan
    NORMAL tim (delta). Tunjukkan status per-tim + apakah masuk λ."""
    if not pm:
        return ""

    def _side(rep: dict, label: str, applied: bool) -> str:
        z = rep.get("att_delta_z")
        if z is None and rep.get("status") == "SKIPPED":
            return f"  {label}: data pemain tak tersedia (SKIPPED)\n"
        tag = "≈ normal" if (z is None or -0.5 < z < 0.5) else ("DI ATAS normal" if z >= 0.5 else "DI BAWAH normal")
        s = (f"  {label} [{rep.get('status')}] XI vs baseline serang: z={z:+.2f} ({tag}); "
             f"coverage={rep.get('coverage_score')}; mult={rep.get('player_lambda_multiplier')}"
             f"{' (MASUK λ)' if applied else ' (tidak masuk λ)'}") if z is not None else \
            f"  {label} [{rep.get('status')}] coverage={rep.get('coverage_score')} (tidak masuk λ)"
        if rep.get("gk_absence_flag"):
            s += "; GK utama absen"
        if rep.get("missing_key"):
            s += f"; absen: {', '.join(rep['missing_key'][:3])}"
        return s + "\n"

    _ap = pm.get("lambda_applied") or {}
    body = _side(pm.get("home", {}), "Home", _ap.get("home")) + _side(pm.get("away", {}), "Away", _ap.get("away"))
    if not body.strip():
        return ""
    reasons = "; ".join(pm.get("player_module_reasons") or [])
    return ("\n── LINEUP DELTA (modul pemain — delta vs kekuatan NORMAL tim, capped ±5%) ──\n"
            + body
            + (f"  Ringkas: {reasons}\n" if reasons else "")
            + "  (Delta XI hari ini vs normal tim — BUKAN kekuatan absolut. Hanya tim status ACTIVE yg masuk λ.)\n")


def _build_turn1_prompt(
    home_team: str,
    away_team: str,
    home_stats: dict,
    away_stats: dict,
    h2h: list[dict],
    home_record: dict | None,
    away_record: dict | None,
    home_streaks: dict | None,
    away_streaks: dict | None,
    league: str,
    home_lineup: dict | None = None,
    away_lineup: dict | None = None,
    home_players: list[dict] | None = None,
    away_players: list[dict] | None = None,
    cup_context: dict | None = None,
    uefa_phase_policy: dict | None = None,
    home_ah_form: list[dict] | None = None,
    away_ah_form: list[dict] | None = None,
    player_module: dict | None = None,
    ws_features: dict | None = None,
    structured: bool = False,
) -> str:
    home_section   = _format_team_section(home_team, home_stats, home_record, home_streaks, "HOME")
    away_section   = _format_team_section(away_team, away_stats, away_record, away_streaks, "AWAY")
    h2h_section    = _format_h2h(home_team, away_team, h2h)
    lineup_section = _format_lineup_section(home_team, away_team, home_lineup, away_lineup)
    player_section = _format_player_stats_section(
        home_players, away_players, home_team, away_team,
        home_lineup_xg=home_stats.get("lineup_xg_projection"),
        away_lineup_xg=away_stats.get("lineup_xg_projection"),
    )
    player_module_section = _format_player_module_section(player_module)
    cup_section = _format_cup_context(cup_context, home_team, away_team)
    uefa_section = format_uefa_phase_prompt(
        uefa_phase_policy, home_team, away_team,
    )
    ah_form_section = _format_ah_form_section(home_team, away_team, home_ah_form or [], away_ah_form or [])
    # FIFA rank (NT only) — konteks lunak, di-stash di home_stats oleh prediction_service.
    fifa_section = ""
    if league and league in _NT_COMPETITIONS:
        fifa_section = _format_fifa_section(home_team, away_team, home_stats.get("fifa_ranking"))

    # WhoScored/FotMob/H2H section
    ws_section = ""
    if ws_features:
        try:
            from backend.core.formatters.whoscored import format_ws_features_section
            _is_nt = bool(league and league in _NT_COMPETITIONS)
            ws_section = format_ws_features_section(
                home_team=home_team, away_team=away_team,
                ws_data=ws_features, is_nt=_is_nt,
            )
        except Exception:
            pass

    # [D] Data completeness warning — flag tim tanpa xG/xGA data agar LLM lebih konservatif
    _missing_xg_teams = []
    if (
        home_stats.get("xg_per_match") is None
        and home_stats.get("xg_home_pm") is None
    ):
        _missing_xg_teams.append(home_team)
    if (
        away_stats.get("xg_per_match") is None
        and away_stats.get("xg_away_pm") is None
    ):
        _missing_xg_teams.append(away_team)
    if _missing_xg_teams:
        _data_warn = (
            f"\n⚠️  DATA WARNING: xG/xGA stats unavailable for {', '.join(_missing_xg_teams)}. "
            "Lambda estimates are based on avg goals only — less reliable. "
            "Apply LOWER confidence across all markets for this match.\n"
        )
        cup_section = _data_warn + cup_section

    # Context brief berita (Opsi A) — konteks lunak, di-stash prediction_service ke
    # home_stats (pola sama fifa_ranking). Terisi HANYA saat CONTEXT_BRIEF_MODE=on;
    # mode shadow men-generate & snapshot tanpa menyentuh prompt ini.
    ctx_brief_section = ""
    _ctx_text = home_stats.get("context_brief_text")
    if _ctx_text:
        ctx_brief_section = f"\n{_ctx_text}\n"

    home_form_str = (home_lineup.get("formation") or "?") if home_lineup else "?"
    away_form_str = (away_lineup.get("formation") or "?") if away_lineup else "?"
    _context_only_availability = any(
        (lineup or {}).get("availability_confidence") == "context_only"
        for lineup in (home_lineup, away_lineup)
    )
    if _context_only_availability:
        lineup_note = (
            "No confirmed starting XI or formation exists for at least one side. "
            "Treat any availability context as weak context only, not as a confirmed absence "
            "or a primary directional signal."
        )
    elif home_lineup or away_lineup:
        lineup_note = (
            f"Formations: {home_team} {home_form_str} vs {away_team} {away_form_str}. "
            "Analyze tactical matchup and key absences impact."
        )
    else:
        lineup_note = "No lineup data available yet."

    # Footer output: structured (json_schema) vs legacy (4 baris + conviction).
    # Root-cause fix konflik instruksi: footer legacy dulu cuma 3 baris TANPA conviction
    # & O/U — MENIMPA SYSTEM_PROMPT_REACT (yang minta 4 baris) → conviction/OU extraction
    # silent-fail. Kini legacy konsisten dgn system prompt; structured tanpa format baris.
    if structured:
        _footer = (
            "Fill the JSON fields. Put your full analysis (max 120 words, with specific "
            "numbers) in `analysis`, then your verdicts with conviction ratings."
        )
    else:
        _footer = """Write max 120 words using specific numbers. Then output exactly:
Overall assessment: [Home advantage / Close match / Away likely]
1X2 pick: [Home / Draw / Away] (conviction: [strong / moderate / lean])
AH side: [Home / Away] (conviction: [strong / moderate / lean])
O/U lean: [Over / Under] (conviction: [strong / moderate / lean])"""

    return f"""MATCH: {home_team} vs {away_team} | {league}
{cup_section}{uefa_section}
{home_section}

{away_section}

{lineup_section}{player_section}{player_module_section}{h2h_section}
{ws_section}
{ah_form_section}{fifa_section}{ctx_brief_section}
ANALYSIS GUIDE (use numbers from data above):
1. ATTACK/DEFENSE: Compare venue-level xG/M and xGA/M. Who is sharper / more vulnerable?
2. MOMENTUM: Off/Def momentum % — who is trending up or down in last 5?
3. H2H + FORM: Who dominates recent meetings? Any clean sheet or scoring streaks?
4. KEY FACTOR: {lineup_note} Any absences or tactical mismatch that shifts the balance?

H2H GROUNDING (mandatory): Each listed H2H row explicitly names home team, score, and away team. State only venue/result facts explicitly present in those rows. Do not move a score to another venue, invent an additional home/away meeting, or describe venue-specific dominance not supported by the listed matches. If the listed rows do not establish a venue claim, say it is unavailable.

{_footer}"""


def _extract_turn1_verdict(t1_text: str) -> str:
    """Extract 'Overall assessment: X' from Turn 1 output. Returns verdict string or ''."""
    m = re.search(r"overall\s+assessment\s*:\s*(.+?)(?:\n|$)", t1_text, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _verdict_to_1x2_pick(verdict: str) -> str | None:
    """
    Map Turn 1 'Overall assessment' to expected 1X2 direction.
    Returns 'Home', 'Away', 'Draw', or None (ambiguous).
    """
    v = verdict.lower()
    if "home" in v:
        return "Home"
    if "away" in v:
        return "Away"
    if "close" in v or "balanced" in v or "neutral" in v:
        return "Draw"
    return None


def _extract_turn1_1x2(t1_text: str) -> str:
    """Extract 1X2 pick from Turn 1. Returns 'Home'/'Away'/'Draw' or ''.
    Tries multiple patterns in priority order, falls back to Overall assessment inference.
    """
    _PATTERNS_1X2 = [
        r"1[Xx]2\s+pick\s*:\s*(\w+)",                          # primary: exact format
        r"1[Xx]2\s+(?:verdict|prediction|selection|result)\s*:\s*(\w+)",  # alt label
        r"1[Xx]2\s*[=:→\-]\s*(\w+)",                           # alt separator
        r"^1[Xx]2\s*:\s*(\w+)",                                 # line-start
    ]
    for pat in _PATTERNS_1X2:
        m = re.search(pat, t1_text, re.IGNORECASE | re.MULTILINE)
        if m:
            v = m.group(1).strip().lower()
            if v == "home":             return "Home"
            if v == "away":             return "Away"
            if v in ("draw", "x"):      return "Draw"
    # Fallback: infer dari "Overall assessment" line
    _verdict_str = _extract_turn1_verdict(t1_text)
    if _verdict_str:
        inferred = _verdict_to_1x2_pick(_verdict_str)
        if inferred:
            return inferred
    return ""


def _extract_turn1_ou(t1_text: str) -> str:
    """Extract O/U lean dari explicit verdict line Turn 1.
    Format: 'O/U lean: Over (conviction: moderate)'
    """
    _PATTERNS_OU = [
        r"[Oo]/[Uu]\s+lean\s*:\s*(Over|Under)",           # primary: exact format
        r"[Oo]/[Uu]\s*[=:→\-]\s*(Over|Under)",            # alt separator
        r"over\s*/\s*under\s+lean\s*:\s*(Over|Under)",    # verbose label
        r"over\s*/\s*under\s*[=:→\-]\s*(Over|Under)",
    ]
    for pat in _PATTERNS_OU:
        m = re.search(pat, t1_text, re.IGNORECASE)
        if m:
            return m.group(1).capitalize()
    return ""


def _extract_turn1_ou_conv(t1_text: str) -> str:
    """Extract conviction dari O/U lean verdict line.
    Format: 'O/U lean: Over (conviction: moderate)'
    Returns 'strong'|'moderate'|'lean'|''
    """
    m = re.search(
        r"[Oo]/[Uu]\s+lean\s*:\s*\w+\s*\(conviction\s*:\s*(strong|moderate|lean)\)",
        t1_text, re.IGNORECASE
    )
    if m:
        return m.group(1).lower()
    return ""


def _extract_turn1_ah(t1_text: str) -> str:
    """Extract AH side from Turn 1. Returns 'Home'/'Away' or ''."""
    _PATTERNS_AH = [
        r"AH\s+side\s*:\s*(\w+)",                              # primary: exact format
        r"AH\s*[=:→\-]\s*(\w+)",                               # alt separator
        r"asian\s+handicap\s+(?:side|pick|lean)\s*:\s*(\w+)",  # verbose label
    ]
    for pat in _PATTERNS_AH:
        m = re.search(pat, t1_text, re.IGNORECASE)
        if m:
            v = m.group(1).strip().lower()
            if v == "home":  return "Home"
            if v == "away":  return "Away"
    return ""


def _extract_turn1_conviction(t1_text: str, dimension: str) -> str:
    """Extract self-reported conviction dari verdict line.

    dimension = "1x2" atau "ah".
    Returns "strong" | "moderate" | "lean" | "" (kalau gak ada).
    Matches format: "1X2 pick: Home (conviction: strong)"
    """
    if dimension == "1x2":
        pattern = r"1[Xx]2\s+pick\s*:\s*\w+\s*\(conviction\s*:\s*(\w+)\)"
    else:  # ah
        pattern = r"AH\s+side\s*:\s*\w+\s*\(conviction\s*:\s*(\w+)\)"
    m = re.search(pattern, t1_text, re.IGNORECASE)
    if m:
        v = m.group(1).strip().lower()
        if v in ("strong", "moderate", "lean"):
            return v
    return ""


# ─── Turn 1 Structured Output (json_schema strict) ───────────────────────────
# Urutan properti PENTING: `analysis` pertama (chain-of-thought sebelum verdict —
# strict schema mempertahankan urutan properti di output), pick_1x2 setelah
# overall_assessment → token pick di-generate SETELAH analisis (logprobs informatif).
_TURN1_SCHEMA = {
    "type": "object",
    "properties": {
        "analysis":           {"type": "string"},
        "overall_assessment": {"type": "string", "enum": ["Home advantage", "Close match", "Away likely"]},
        "pick_1x2":           {"type": "string", "enum": ["Home", "Draw", "Away"]},
        "conviction_1x2":     {"type": "string", "enum": ["strong", "moderate", "lean"]},
        "ah_side":            {"type": "string", "enum": ["Home", "Away"]},
        "conviction_ah":      {"type": "string", "enum": ["strong", "moderate", "lean"]},
        "ou_lean":            {"type": "string", "enum": ["Over", "Under"]},
        "conviction_ou":      {"type": "string", "enum": ["strong", "moderate", "lean"]},
    },
    "required": ["analysis", "overall_assessment", "pick_1x2", "conviction_1x2",
                 "ah_side", "conviction_ah", "ou_lean", "conviction_ou"],
    "additionalProperties": False,
}


# ─── Self-consistency vote (SHADOW) ──────────────────────────────────────────
# Conviction Turn 1 praktis mati: jalur logprobs kolaps (`p_pick`~1.0 di hampir semua
# panggilan → `conv_src=logprobs_degenerate`), sehingga gate yang bergantung padanya
# (Home-skeptic butuh `!= "lean"`, Scenario D) sebenarnya disetir keyword-matching
# self-report. Diuji 2026-08-05: membalik urutan field schema TIDAK menolong (0/5
# non-degenerate di KEDUA urutan; reorder malah bikin pick lebih goyah) → degenerasi
# itu properti model, bukan tata letak schema.
#
# Yang TERBUKTI menghasilkan sinyal: jalankan Turn 1 N× lalu pakai sebaran vote-nya.
# Probe terkontrol N=7 schema-sama: match ambigu PECAH (share 0.57/0.71/0.86 di temp
# 0.3/0.7/1.0) sementara match timpang BULAT 1.00 di ketiga temp — diskriminatif,
# bukan noise. Bandingkan logprobs yang memberi 1.0 untuk KEDUA kelas.
#
# Temp 0.3 dipilih (bukan 0.7/1.0): sudah diskriminatif kuat DAN paling dekat ke temp
# produksi 0.1, jadi sampel mendeskripsikan perilaku yang (kira-kira) sama dengan yang
# menghasilkan pick kanonik. Di 1.0 rezimnya jelas beda — mayoritas pindah ke Draw.
# Consensus probe sengaja NON-thinking: dokumentasi DeepSeek menyatakan temperature
# tidak efektif dalam Thinking Mode. Ini bukan lagi klaim self-consistency kanonik.
_VOTE_N = int(os.getenv("TURN1_VOTE_N", "5"))
_VOTE_TEMP = float(os.getenv("TURN1_VOTE_TEMP", "0.3"))
_CONSENSUS_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, int(os.getenv("TURN1_CONSENSUS_WORKERS", "2"))),
    thread_name_prefix="deepseek-consensus",
)


def _sample_turn1_votes(
    model: str,
    messages: list[dict],
    *,
    n: int,
    temperature: float,
    want_logprobs: bool,
    budget: PredictionLLMBudget | None = None,
) -> dict:
    """Jalankan Turn 1 n× dengan schema IDENTIK → distribusi vote pick_1x2.

    `want_logprobs` SENGAJA diteruskan apa adanya dari panggilan kanonik, bukan
    di-hardcode False: di dialek DeepSeek, `want_logprobs=False` merutekan ke jalur
    strict tool-calling (endpoint /beta) yang BEDA dari json_object+hint yang dipakai
    kanonik. Sampel yang lewat jalur berbeda mengukur perilaku berbeda, dan itu
    membuat perbandingan vote-vs-kanonik tak berarti. Logprobs-nya sendiri dibuang.

    Kegagalan per-sampel ditelan (dihitung di `n_failed`), TIDAK dilempar — shadow
    tak boleh menjatuhkan prediksi produksi. Nol sampel sukses tetap menghasilkan
    baris snapshot ber-`error`, supaya rasio gagal ikut terukur alih-alih hilang.
    """
    def _one(_i: int) -> str | None:
        try:
            (content, _lp), _runtime = execute_canonical(
                lambda: chat_structured_logprobs(
                    model=model,
                    messages=messages,
                    options={"temperature": temperature, "top_p": 0.90,
                             "num_predict": 600, "num_ctx": 3072},
                    json_schema=_TURN1_SCHEMA,
                    want_logprobs=want_logprobs,
                    # Probe non-thinking supaya temperature adalah treatment yang benar.
                    # Ia dicatat sebagai consensus_probe, bukan confidence kanonik.
                    allow_thinking=False,
                ),
                critical=False,
                budget=budget, purpose="consensus_probe", priority="P3",
                logical_id=f"consensus_probe:{_i}",
            )
            pick = (json.loads(content) or {}).get("pick_1x2")
            return pick if pick in ("Home", "Draw", "Away") else None
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=max(1, n)) as ex:
        picks = list(ex.map(_one, range(n)))

    counts = {"Home": 0, "Draw": 0, "Away": 0}
    n_failed = 0
    for p in picks:
        if p is None:
            n_failed += 1
        else:
            counts[p] += 1
    return {"counts": counts, "n_failed": n_failed, "n_ok": n - n_failed,
            "n_samples": n, "temperature": temperature}


def _vote_share_for(counts: dict, canonical_pick: str | None, n_ok: int) -> float | None:
    """Proporsi sampel yang SEPAKAT dengan pick kanonik.

    Sengaja BUKAN share pemenang vote: yang kita ukur ketidakpastiannya adalah pick
    yang benar-benar dipakai produksi (temp 0.1), bukan pemenang voting — konsisten
    dengan keputusan KONVIKSI-SAJA (vote tak pernah mengganti pick).
    """
    if not canonical_pick or n_ok <= 0:
        return None
    return round(counts.get(canonical_pick, 0) / n_ok, 4)


def _run_consensus_probe(
    model: str, messages: list[dict], *, canonical_pick: str,
    canonical_conviction: str, canonical_conv_src: str, want_logprobs: bool,
    budget: PredictionLLMBudget | None = None,
) -> dict:
    """Low-priority experiment; failures become data and never touch production."""
    try:
        vote = _sample_turn1_votes(
            model=model, messages=messages, n=_VOTE_N,
            temperature=_VOTE_TEMP, want_logprobs=want_logprobs, budget=budget,
        )
        vote.update({
            "model": model,
            "canonical_pick": canonical_pick,
            "canonical_conviction": canonical_conviction,
            "canonical_conv_src": canonical_conv_src,
            "probe_kind": "nonthinking_temperature_consensus",
            "thinking": False,
        })
        vote["vote_share"] = _vote_share_for(vote["counts"], canonical_pick, vote["n_ok"])
        vote["mapped_conviction"] = (
            _p_to_conviction(vote["vote_share"]) if vote["vote_share"] is not None else None
        )
        # The probe runs asynchronously, after the synchronous prediction audit
        # has been written.  Carry a terminal budget snapshot with the probe so
        # its P3 attempts/skips remain attributable to this prediction lifecycle.
        vote["llm_budget"] = budget.snapshot() if budget is not None else None
        return vote
    except Exception as exc:
        vote = {
            "error": str(exc), "n_samples": _VOTE_N, "temperature": _VOTE_TEMP,
            "model": model,
            "canonical_pick": canonical_pick, "canonical_conviction": canonical_conviction,
            "canonical_conv_src": canonical_conv_src,
            "probe_kind": "nonthinking_temperature_consensus", "thinking": False,
        }
        vote["llm_budget"] = budget.snapshot() if budget is not None else None
        return vote


def _p_to_conviction(p: float) -> str:
    """Map p_pick empiris (dari logprobs) → vocab conviction downstream.
    Threshold env-tunable — bila top_logprobs ternyata temperature-scaled @0.1
    (semua p≈1.0), geser threshold dari data shadow llm_dir_probs, JANGAN naikkan
    temperature (mengubah perilaku pick)."""
    if p >= float(os.getenv("TURN1_CONV_STRONG", "0.70")):
        return "strong"
    if p >= float(os.getenv("TURN1_CONV_MODERATE", "0.50")):
        return "moderate"
    return "lean"


def _logprob_pick_dist(content: str, lp_content: list | None) -> dict | None:
    """Distribusi P(Home/Draw/Away) dari top_logprobs token nilai pick_1x2.

    Cari char-span nilai pick_1x2 di content (strict schema → key persis sekali),
    walk offset token (konkat token == content), ambil token pertama yang overlap
    span DAN mengandung alfabet (handle token `"Home`, quote-only, split `Aw`+`ay`
    — huruf pertama H/D/A unik). Agregasi top_logprobs token itu via prefix-match.
    Return {"home","draw","away","p_pick"} atau None (fallback self-report).
    """
    if not lp_content:
        return None
    m = re.search(r'"pick_1x2"\s*:\s*"(Home|Draw|Away)"', content)
    if not m:
        return None
    span_start, span_end = m.start(1), m.end(1)

    # Walk offset → temukan token nilai
    pos = 0
    target = None
    for tok in lp_content:
        t = getattr(tok, "token", None)
        if t is None:
            return None
        tok_start, tok_end = pos, pos + len(t)
        pos = tok_end
        if tok_end <= span_start:
            continue
        if tok_start >= span_end:
            break
        if any(c.isalpha() for c in t):
            target = tok
            break
    if target is None:
        return None

    _WORDS = ("home", "draw", "away")

    def _classify(raw: str) -> str | None:
        cleaned = raw.strip().strip('"').strip().lower()
        if not cleaned:
            return None
        for w in _WORDS:
            if cleaned.startswith(w) or w.startswith(cleaned):
                return w
        return None

    mass = {"home": 0.0, "draw": 0.0, "away": 0.0}
    entries = list(getattr(target, "top_logprobs", None) or [])
    # Pastikan token terpilih sendiri terhitung sekali (biasanya sudah ada di
    # top_logprobs; kalau tidak, tambahkan manual)
    if not any(getattr(e, "token", "") == target.token for e in entries):
        entries.append(target)
    seen: set[str] = set()
    for e in entries:
        raw = getattr(e, "token", "")
        if raw in seen:
            continue
        seen.add(raw)
        cls = _classify(raw)
        if cls is None:
            continue
        try:
            mass[cls] += math.exp(float(e.logprob))
        except (TypeError, ValueError, AttributeError):
            continue

    total = sum(mass.values())
    if total < 0.20:
        # grammar-masking aneh / token bukan awal nilai → jangan percaya
        return None
    dist = {k: round(v / total, 4) for k, v in mass.items()}
    dist["p_pick"] = dist[m.group(1).lower()]
    return dist


# ─── ReAct Orchestrator ───────────────────────────────────────────────────────

def _react_predict(
    home_team: str,
    away_team: str,
    home_stats: dict,
    away_stats: dict,
    h2h: list[dict],
    home_record: dict | None,
    away_record: dict | None,
    home_streaks: dict | None,
    away_streaks: dict | None,
    market_odds: dict | None,
    home_lineup: dict | None,
    away_lineup: dict | None,
    poisson_data: dict,
    model: str,
    league: str,
    home_players: list[dict] | None = None,
    away_players: list[dict] | None = None,
    player_module: dict | None = None,
    cup_context: dict | None = None,
    uefa_phase_policy: dict | None = None,
    home_ah_form: list[dict] | None = None,
    away_ah_form: list[dict] | None = None,
    log_queue=None,
    use_llm_turn1: bool = True,
    match_league: str | None = None,
    league_ha_ratio: float | None = None,
    home_btts_rate: float | None = None,
    away_btts_rate: float | None = None,
    ws_features: dict | None = None,
    vote_shadow: bool = False,
    match_id: int | None = None,
    prediction_as_of: str | None = None,
    historical_evidence_strict: bool = False,
    llm_budget: PredictionLLMBudget | None = None,
    shadow_collection_assignment: dict | None = None,
    paper_trading_assignment: dict | None = None,
    production_canary_assignment: dict | None = None,
    v32_shadow_mirror: bool = False,
) -> tuple[dict, dict]:
    """
    ReAct pipeline: Turn 1 (qualitative + direction picks) → Python market selection.
    Turn 2 LLM call eliminated — all line/edge/confidence computed in Python.
    Returns (result_dict, debug_dict) or raises OllamaReActError.

    `vote_shadow`: jalankan self-consistency vote (N sampel Turn 1 tambahan) untuk
    OBSERVABILITAS saja — hasilnya dikembalikan lewat debug["turn1_vote"] dan TIDAK
    menyentuh pick/conviction/gate. Pemanggil (prediction_service) yang memutuskan
    nyala/tidak DAN yang menulis snapshot ke DB — fungsi ini sengaja tetap bebas-DB.
    """
    # Production canary uses only the evidence-grounded contextual signal.
    # Legacy Turn-1 remains available to non-production diagnostic callers but
    # is never a prerequisite, capacity owner, or latency dependency here.
    _legacy_requested = bool(use_llm_turn1)
    _production_runtime = production_canary_assignment is not None
    _legacy_probe = "skipped" if _production_runtime else ("completed" if use_llm_turn1 else "skipped")
    _legacy_probe_reason = "LEGACY_PROBE_DISABLED_PRODUCTION" if _production_runtime else (
        None if use_llm_turn1 else "LEGACY_PROBE_NOT_REQUESTED"
    )
    if _production_runtime:
        use_llm_turn1 = False
    _t1_vote: dict | None = None
    _t1_vote_future: Future | None = None
    _t1_vote_request: dict | None = None
    _t1_runtime: dict | None = None
    messages = [{"role": "system", "content": SYSTEM_PROMPT_REACT}]

    # ── Pre-compute momentum for Turn 1 alert ──
    def _calc_mom_t1(stats: dict | None) -> tuple[float | None, float | None]:
        if not stats:
            return None, None
        xg_l5  = stats.get("xg_last5")
        xg_pm  = stats.get("xg_per_match")
        xga_l5 = stats.get("xga_last5")
        xga_pm = stats.get("xga_per_match")
        off  = (
            round((xg_l5 - xg_pm) / xg_pm * 100, 1)
            if xg_l5 is not None and xg_pm is not None and xg_pm > 0
            else None
        )
        def_ = (
            round((xga_pm - xga_l5) / xga_pm * 100, 1)
            if xga_l5 is not None and xga_pm is not None and xga_pm > 0
            else None
        )
        return off, def_

    _h_off, _h_def = _calc_mom_t1(home_stats)
    _a_off, _a_def = _calc_mom_t1(away_stats)

    # Inject momentum alert when divergence is strong — replaces the old Turn 2 momentum alert
    _momentum_prefix = ""
    _away_surge_t1 = (_a_off is not None and _a_off > 15 and _a_def is not None and _a_def > 15)
    _home_surge_t1 = (_h_off is not None and _h_off > 15 and _h_def is not None and _h_def > 15)
    _home_decline_t1 = (
        (_h_off is not None and _h_off < -10) or
        (_h_def is not None and _h_def < -10)
    )
    _away_decline_t1 = (
        (_a_off is not None and _a_off < -10) or
        (_a_def is not None and _a_def < -10)
    )
    _lh = poisson_data.get("lambda_home", 1.3)
    _la = poisson_data.get("lambda_away", 1.3)

    if _away_surge_t1 and _home_decline_t1:
        _la_adj = round(_la * (1 + min(0.20, (_a_off or 0) / 100)), 2)
        _lh_adj = round(_lh * (1 + max(-0.20, (_h_off or 0) / 100)), 2)
        _momentum_prefix = (
            f"\n⚠️ MOMENTUM DIVERGENCE — AWAY TEAM SURGING (READ BEFORE ANALYSIS):\n"
            f"   Away ({away_team}): Off {_a_off:+.1f}% | Def {_a_def:+.1f}% (L5 vs season)\n"
            f"   Home ({home_team}): Off {(_h_off or 0):+.1f}% | Def {(_h_def or 0):+.1f}%\n"
            f"   Season λ: Home={_lh:.2f} | Away={_la:.2f}\n"
            f"   L5-momentum-adjusted λ: Home={_lh_adj:.2f} | Away={_la_adj:.2f}\n"
            f"   → Away team is trending significantly better in BOTH attack and defense.\n"
            f"   → Despite home xG advantage, LEAN AWAY for 1X2 and AH side.\n"
            f"   → Only override if Home has a clear tactical/lineup reason to dominate.\n\n"
        )
    elif _home_surge_t1 and _away_decline_t1:
        _lh_adj = round(_lh * (1 + min(0.20, (_h_off or 0) / 100)), 2)
        _la_adj = round(_la * (1 + max(-0.20, (_a_off or 0) / 100)), 2)
        _momentum_prefix = (
            f"\n⚠️ MOMENTUM DIVERGENCE — HOME TEAM SURGING (READ BEFORE ANALYSIS):\n"
            f"   Home ({home_team}): Off {_h_off:+.1f}% | Def {_h_def:+.1f}% (L5 vs season)\n"
            f"   Away ({away_team}): Off {(_a_off or 0):+.1f}% | Def {(_a_def or 0):+.1f}%\n"
            f"   Season λ: Home={_lh:.2f} | Away={_la:.2f}\n"
            f"   L5-momentum-adjusted λ: Home={_lh_adj:.2f} | Away={_la_adj:.2f}\n"
            f"   → Home team is trending significantly better in BOTH attack and defense.\n"
            f"   → LEAN HOME for 1X2 and AH side.\n\n"
        )

    # ── Turn 1: Qualitative analysis (skipped when use_llm_turn1=False) ──
    if use_llm_turn1:
        # Jalur structured (json_schema strict + logprobs) — kill-switch TURN1_STRUCTURED.
        # Reasoning models (o1/o3/o4) tak dukung response_format/logprobs → legacy.
        _structured_on = (
            os.getenv("TURN1_STRUCTURED", "1").lower() in ("1", "true", "yes")
            and not resolve_model(model).startswith(("o1", "o3", "o4"))
        )
        _logprobs_on = (
            _structured_on and _LLM_PROVIDER == "openai"
            and os.getenv("TURN1_LOGPROBS", "1").lower() in ("1", "true", "yes")
        )

        def _mk_t1_content(_structured: bool) -> str:
            _c = _build_turn1_prompt(
                home_team, away_team, home_stats, away_stats, h2h,
                home_record, away_record, home_streaks, away_streaks, league,
                home_lineup, away_lineup, home_players, away_players,
                cup_context=cup_context,
                uefa_phase_policy=uefa_phase_policy,
                home_ah_form=home_ah_form,
                away_ah_form=away_ah_form,
                player_module=player_module,
                ws_features=ws_features,
                structured=_structured,
            )
            return (_momentum_prefix + _c) if _momentum_prefix else _c

        if _momentum_prefix:
            logger.info(f"[ReAct] Momentum alert injected into Turn 1 prompt")
        if _structured_on:
            messages[0] = {"role": "system", "content": SYSTEM_PROMPT_REACT_STRUCTURED}
        messages.append({"role": "user", "content": _mk_t1_content(_structured_on)})
        logger.info(
            f"[ReAct] Turn 1/1 — qualitative analysis + direction picks... "
            f"(structured={_structured_on} logprobs={_logprobs_on})"
        )
        if log_queue:
            log_queue.put(f"[ReAct] Menganalisis {home_team} vs {away_team}...\\n")
        t1_start = time.time()

        _t1_obj: dict | None = None
        _t1_dist: dict | None = None
        # ── Observabilitas arm Turn 1 (2026-08-01) ───────────────────────────
        # Jalur Turn 1 bisa TURUN DIAM-DIAM: structured gagal (API menolak sebuah
        # parameter) → fallback legacy regex, output tetap keluar, tak ada jejak
        # apa pun di korpus. Ketemu saat cutover gpt-4o-mini→gpt-5.4-mini: model
        # baru menolak `max_tokens` dan `top_logprobs>5` dengan HTTP 400, dan blok
        # retry-tanpa-logprobs MENELAN error kedua (pesannya memuat "logprob")
        # sehingga conviction diam-diam turun ke self-report. Tanpa penanda ini,
        # A/B model apa pun akan menyalahkan/memuji model untuk efek yang
        # sebenarnya berasal dari arm yang berbeda.
        _t1_arm = "structured" if _structured_on else "legacy"
        _t1_struct_failed = False
        _conv_src = "none"
        # Snapshot pesan request KANONIK — vote sampling harus mengulang request yang
        # PERSIS SAMA. Diambil di sini karena `messages` dimutasi setelahnya (jalur
        # legacy menimpa [0] dan [-1]; balasan assistant di-append), jadi membacanya
        # belakangan akan me-replay prompt yang berbeda dari yang menghasilkan pick.
        _t1_req_messages = [dict(m) for m in messages]
        if _structured_on:
            try:
                (_content, _lp), _t1_runtime = execute_canonical(
                    lambda: chat_structured_logprobs(
                        model=model,
                        messages=messages,
                        options={"temperature": 0.1, "top_p": 0.90, "num_predict": 600, "num_ctx": 3072},
                        json_schema=_TURN1_SCHEMA,
                        want_logprobs=_logprobs_on,
                        # Turn 1 = jalur yang MENGAMBIL keputusan arah → layak bayar reasoning.
                        allow_thinking=True,
                    ),
                    budget=llm_budget, purpose="canonical_turn1", priority="P0",
                    logical_id="canonical_turn1",
                )
                _t1_runtime.update(get_last_response_metadata())
                try:
                    _t1_obj = validate_turn1_payload(json.loads(_content))
                except (json.JSONDecodeError, LLMContractError) as _contract_err:
                    raise LLMContractError(str(_contract_err)) from _contract_err
                if _logprobs_on:
                    _t1_dist = _logprob_pick_dist(_content, _lp)
            except LLMDeferredError:
                # User memilih consistency over availability: jangan diam-diam
                # turun ke regex/single-shot/Python-only bila DeepSeek unavailable.
                raise
            except LLMContractError:
                # JSON yang melanggar kontrak bukan alasan untuk regex fallback;
                # deferred membuat operator melihat kegagalan provider dengan jelas.
                raise LLMDeferredError("SCHEMA_INVALID", "Turn 1 output violates production schema")
            except Exception as _se:
                logger.warning(f"[Turn1-Structured] gagal ({_se}) → fallback legacy streaming")
                _t1_obj = None
                _t1_dist = None
                _t1_struct_failed = True

        if _t1_obj is not None:
            # Rebuild t1 text format legacy — kompat hilir: logging line-by-line,
            # debug["turn1"] → react_reasoning (UI), dan semua regex extractor lama
            # tetap bisa parse teks ini (belt-and-suspenders).
            t1 = (
                f"{_t1_obj['analysis'].strip()}\n\n"
                f"Overall assessment: {_t1_obj['overall_assessment']}\n"
                f"1X2 pick: {_t1_obj['pick_1x2']} (conviction: {_t1_obj['conviction_1x2']})\n"
                f"AH side: {_t1_obj['ah_side']} (conviction: {_t1_obj['conviction_ah']})\n"
                f"O/U lean: {_t1_obj['ou_lean']} (conviction: {_t1_obj['conviction_ou']})"
            )
            if log_queue:
                # non-streaming — push sekali (UI polling tetap dapat output)
                log_queue.put(t1.replace("\n", "\\n"))
        else:
            # Legacy streaming path (regex) — jalur utama saat TURN1_STRUCTURED=0 /
            # reasoning model, sekaligus fallback bila structured gagal (prompt+system
            # di-rebuild ke versi legacy agar footer 4-baris konsisten dgn extractor).
            messages[0] = {"role": "system", "content": SYSTEM_PROMPT_REACT}
            messages[-1] = {"role": "user", "content": _mk_t1_content(False)}
            def _legacy_turn1_call() -> str:
                streamed = ""
                for _tok in chat_stream(
                    model=model,
                    messages=messages,
                    options={"temperature": 0.1, "top_p": 0.90, "num_predict": 600, "num_ctx": 3072},
                    think=False,
                    allow_thinking=True,   # fallback Turn 1 — tetap jalur keputusan arah
                ):
                    streamed += _tok
                    if log_queue:
                        log_queue.put(_tok.replace("\n", "\\n"))
                return streamed

            # This legacy transport fallback is still a decision-grade call.  It
            # receives its own deterministic logical identity rather than bypassing
            # the per-prediction cap after structured Turn 1 has failed.
            t1_raw, _legacy_runtime = execute_canonical(
                _legacy_turn1_call,
                budget=llm_budget,
                purpose="canonical_turn1_legacy_fallback",
                priority="P0",
                logical_id="canonical_turn1_legacy_fallback",
            )
            t1 = re.sub(r"<think>.*?</think>", "", t1_raw, flags=re.DOTALL).strip()
            if not t1:
                raise OllamaReActError("Turn 1 empty after stripping think block")
        messages.append({"role": "assistant", "content": t1})

        t1_elapsed = time.time() - t1_start
        logger.info(f"[ReAct] Turn 1 ✓ {t1_elapsed:.1f}s | {len(t1)} chars")
        logger.info("=" * 60)
        logger.info("[ReAct] ── TURN 1 OUTPUT (qualitative) ──")
        for line in t1.split("\n"):
            logger.info(f"  {line}")
        logger.info("=" * 60)

        if _t1_obj is not None:
            # Assignment langsung dari field JSON — regex tak diperlukan.
            t1_verdict  = _t1_obj["overall_assessment"]
            t1_1x2      = _t1_obj["pick_1x2"]
            t1_ou       = _t1_obj["ou_lean"]
            t1_ou_conv  = _t1_obj["conviction_ou"]
            t1_ah_side  = _t1_obj["ah_side"]
            t1_ah_conv  = _t1_obj["conviction_ah"]
            _conv_self  = _t1_obj["conviction_1x2"]
            # Guard degenerate: token pick digenerate SETELAH analysis (schema order =
            # CoT dulu) → bila model sudah "komit" di prosa, p_pick kolaps ke ~1.0 =
            # self-consistency textual, BUKAN uncertainty asli (verif: logprobs RAW,
            # test temp 0.1 vs 1.0 identik; 15838 conv_self=lean tapi p=1.00). Distribusi
            # degenerate JANGAN dipakai upgrade conviction — fallback self-report.
            _degen_cap = float(os.getenv("TURN1_CONV_DEGENERATE", "0.995"))
            if _t1_dist is not None and _t1_dist["p_pick"] <= _degen_cap:
                # Conviction 1x2 EMPIRIS dari distribusi logprobs (Framework B upgrade)
                t1_1x2_conv = _p_to_conviction(_t1_dist["p_pick"])
                _conv_src = "logprobs"
            elif _t1_dist is not None:
                t1_1x2_conv = _conv_self
                _conv_src = "logprobs_degenerate"
            else:
                t1_1x2_conv = _conv_self
                _conv_src = "self_report"
            # Arm final: bedakan structured yang benar-benar dapat distribusi
            # logprobs dari yang tidak (API menolak / provider tak mendukung) —
            # keduanya "structured" tapi kualitas sinyal conviction-nya beda.
            _t1_arm = "structured+logprobs" if _t1_dist is not None else "structured"
            # Shadow: simpan distribusi mentah → poisson_probs (persist) utk refit
            # threshold p→conviction & eval "p_pick empiris vs self-report".
            poisson_data["llm_dir_probs"] = {
                **({k: _t1_dist[k] for k in ("home", "draw", "away", "p_pick")} if _t1_dist else {}),
                "pick": t1_1x2,
                # conv_emp = mapping empiris MENTAH (utk eval), conv_applied = yg dipakai routing
                "conv_emp": _p_to_conviction(_t1_dist["p_pick"]) if _t1_dist is not None else None,
                "conv_applied": t1_1x2_conv,
                "conv_self": _conv_self,
                "source": _conv_src,
                "structured": True,
            }
            logger.info(
                "[Turn1-Structured] "
                + (f"p_dist H/D/A={_t1_dist['home']:.2f}/{_t1_dist['draw']:.2f}/{_t1_dist['away']:.2f} "
                   f"p_pick={_t1_dist['p_pick']:.2f} " if _t1_dist else "p_dist n/a ")
                + f"conv_applied={t1_1x2_conv} conv_self={_conv_self} source={_conv_src}"
            )

            # ── Self-consistency vote (SHADOW) ───────────────────────────────
            # HANYA di jalur structured: kalau kanonik saja gagal structured, sampel
            # dengan schema yang sama hampir pasti gagal juga — dan tanpa schema,
            # pick harus di-regex, yang mengukur hal berbeda. Dilewati, bukan dipaksa.
            # TIDAK menyetir apa pun: t1_1x2 & t1_1x2_conv di atas tetap apa adanya.
            if vote_shadow:
                _t1_vote_request = {
                    "model": model, "messages": _t1_req_messages,
                    "canonical_pick": t1_1x2, "canonical_conviction": t1_1x2_conv,
                    "canonical_conv_src": _conv_src, "want_logprobs": _logprobs_on,
                }
                logger.info(
                    "[Consensus-Probe/shadow] pending after canonical/candidate work N=%s temp=%s",
                    _VOTE_N, _VOTE_TEMP,
                )
        else:
            # Extract Turn 1 direction picks (legacy regex)
            t1_verdict  = _extract_turn1_verdict(t1)
            t1_1x2      = _extract_turn1_1x2(t1)
            t1_ou       = _extract_turn1_ou(t1)
            t1_ou_conv  = _extract_turn1_ou_conv(t1)
            t1_ah_side  = _extract_turn1_ah(t1)
            t1_1x2_conv = _extract_turn1_conviction(t1, "1x2")
            t1_ah_conv  = _extract_turn1_conviction(t1, "ah")
            # `legacy_fallback` = structured DICOBA lalu GAGAL. Ini kelas yang harus
            # bisa dibedakan dari `legacy` (TURN1_STRUCTURED=0 / reasoning model =
            # pilihan sadar): yang pertama adalah degradasi tak disengaja.
            _t1_arm = "legacy_fallback" if _t1_struct_failed else "legacy"
            _conv_src = "regex"
            poisson_data["llm_dir_probs"] = {
                "pick": t1_1x2, "conv_emp": None, "conv_applied": t1_1x2_conv,
                "conv_self": t1_1x2_conv, "source": _conv_src, "structured": False,
            }
            logger.info(
                f"[Turn1-Legacy] arm={_t1_arm} conv_applied={t1_1x2_conv or '-'} source={_conv_src}"
            )
    else:
        # Bypass LLM — Python pipeline runs standalone (no direction override)
        logger.info("[ReAct] Turn 1 SKIPPED (use_llm_turn1=False) — Python-only mode")
        if log_queue:
            log_queue.put(f"[Python] Mode Python-only: {home_team} vs {away_team}...\\n")
        t1 = "llm_skipped"
        t1_verdict = t1_1x2 = t1_ou = t1_ou_conv = t1_ah_side = ""
        t1_1x2_conv = t1_ah_conv = ""
        # `off` mencakup keputusan sadar caller: legacy non-Tier A/B skip-list,
        # backtest LLM-off, atau override eksplisit use_llm_turn1=False. Yang
        # penting terbaca: arah 1x2 pada baris ini BUKAN dari LLM sama sekali →
        # jangan dihitung sebagai bukti kualitas model.
        _t1_arm = "off"
        _conv_src = "none"
    logger.info(
        f"[ReAct] Turn 1 extracts: verdict='{t1_verdict}' "
        f"1x2='{t1_1x2}'({t1_1x2_conv or '-'}) "
        f"ou='{t1_ou}'({t1_ou_conv or '-'}) "
        f"ah='{t1_ah_side}'({t1_ah_conv or '-'})"
    )

    # ── Python market selection (Opsi A: no Turn 2 LLM call) ──
    def _calc_mom(stats: dict | None) -> tuple[float | None, float | None]:
        if not stats:
            return None, None
        xg_l5  = stats.get("xg_last5")
        xg_pm  = stats.get("xg_per_match")
        xga_l5 = stats.get("xga_last5")
        xga_pm = stats.get("xga_per_match")
        off  = (
            round((xg_l5 - xg_pm) / xg_pm * 100, 1)
            if xg_l5 is not None and xg_pm is not None and xg_pm > 0
            else None
        )
        def_ = (
            round((xga_pm - xga_l5) / xga_pm * 100, 1)
            if xga_l5 is not None and xga_pm is not None and xga_pm > 0
            else None
        )
        return off, def_

    _home_off_mom, _home_def_mom = _calc_mom(home_stats)
    _away_off_mom, _away_def_mom = _calc_mom(away_stats)

    # xGA untuk gate _has_xga / BTTS-xGA-blend di market_service.
    # Prefer WhoScored team-level model xGA (kolom ws_*, sumber TERPISAH) bila:
    #   (a) tersedia, (b) sample cukup (ws_xg_apps≥2), (c) tag kompetisi == match ini.
    # Untuk NT/WC ini menggantikan proxy goals-conceded (avg_ga) yang sering keliru
    # ekstrem (mis. Tunisia avg_ga=0.12 padahal xGA WC riil ≈2.0) → no-xGA gate
    # release dengan benar. NON-gate (lambda Poisson) TIDAK disentuh — tetap proxy lama.
    from backend.core.prediction.selector_xga import _resolve_xga

    _home_xga, _hx_src = _resolve_xga(home_stats, "xga_home_pm", match_league)
    _away_xga, _ax_src = _resolve_xga(away_stats, "xga_away_pm", match_league)

    from backend.core.prediction.selector_xga import _xga_ownership

    poisson_data["xga_signal_ownership"] = {
        "home": _xga_ownership(home_stats, _home_xga, _hx_src),
        "away": _xga_ownership(away_stats, _away_xga, _ax_src),
    }
    if _hx_src != "proxy" or _ax_src != "proxy":
        logger.info(
            f"[gate] xGA source → home={_hx_src}({_home_xga:.2f}) "
            f"away={_ax_src}({_away_xga:.2f}) "
            f"[ws=model WhoScored, xg_model=xGA riil venue/musim, proxy=gol kebobolan]"
        )

    # Early-season: hitung total matches dari record musim ini (W+D+L)
    # Fallback ke matches_played dari TeamStats jika record kosong (mis. national team)
    _home_overall = (home_record.get("overall") or {}) if home_record else {}
    _away_overall = (away_record.get("overall") or {}) if away_record else {}
    _n_home = (
        (_home_overall.get("wins", 0) or 0)
        + (_home_overall.get("draws", 0) or 0)
        + (_home_overall.get("losses", 0) or 0)
    ) if home_record else None
    if not _n_home:
        _n_home = home_stats.get("matches_played") or None
    _n_away = (
        (_away_overall.get("wins", 0) or 0)
        + (_away_overall.get("draws", 0) or 0)
        + (_away_overall.get("losses", 0) or 0)
    ) if away_record else None
    if not _n_away:
        _n_away = away_stats.get("matches_played") or None
    # NT: record only covers one competition, but stats aggregate all NT comps.
    # Use max(record, stats.matches_played) so confidence cap reflects real data volume.
    _is_nt_local = bool(match_league and match_league in _NT_COMPETITIONS)
    if _is_nt_local:
        _mp_h = home_stats.get("matches_played") or 0
        _mp_a = away_stats.get("matches_played") or 0
        if _mp_h > (_n_home or 0):
            _n_home = _mp_h
        if _mp_a > (_n_away or 0):
            _n_away = _mp_a

    t_react_start = time.time()
    _selection_kwargs = dict(
        poisson_data=poisson_data,
        market_odds=market_odds,
        h2h=h2h,
        turn1_verdict=t1_verdict,
        home_team=home_team,
        away_team=away_team,
        turn1_1x2=t1_1x2,
        turn1_ou=t1_ou,
        turn1_ou_conv=t1_ou_conv,
        turn1_ah_side=t1_ah_side,
        turn1_1x2_conv=t1_1x2_conv,
        turn1_ah_conv=t1_ah_conv,
        turn1_arm=_t1_arm,
        turn1_conv_src=_conv_src,
        turn1_vote_share=(_t1_vote or {}).get("vote_share"),
        home_off_mom=_home_off_mom,
        home_def_mom=_home_def_mom,
        away_off_mom=_away_off_mom,
        away_def_mom=_away_def_mom,
        home_xga_pm=_home_xga,
        away_xga_pm=_away_xga,
        # Tag asal xGA ikut diteruskan: gate whitelist liga di market_service butuh
        # tahu ini xGA model WhoScored atau proxy gol-kebobolan.
        home_xga_source=_hx_src,
        away_xga_source=_ax_src,
        home_streaks=home_streaks,
        away_streaks=away_streaks,
        cup_context=cup_context,
        uefa_phase_policy=uefa_phase_policy,
        match_league=match_league or league,  # Bug A fix: use original match.league
        home_lineup=home_lineup,
        away_lineup=away_lineup,
        home_ah_form=home_ah_form,
        away_ah_form=away_ah_form,
        n_home_matches=_n_home,
        n_away_matches=_n_away,
        home_form=home_stats.get("form"),
        away_form=away_stats.get("form"),
        home_avg_shots=home_stats.get("avg_shots"),
        away_avg_shots=away_stats.get("avg_shots"),
        league_ha_ratio=league_ha_ratio,
        home_btts_rate=home_btts_rate,
        away_btts_rate=away_btts_rate,
        home_sc_features=home_stats.get("sc_features"),
        away_sc_features=away_stats.get("sc_features"),
        home_aerial_def=home_stats.get("sc_aerial_duels_won_pct"),
        away_aerial_def=away_stats.get("sc_aerial_duels_won_pct"),
        # DCI inputs (Defensive Convergence Index)
        home_ppda=home_stats.get("ppda"),
        away_ppda=away_stats.get("ppda"),
        home_xg_home_pm=home_stats.get("xg_home_pm"),
        away_xg_away_pm=away_stats.get("xg_away_pm"),
        home_gf_home_pm=home_stats.get("gf_home_pm") or home_stats.get("avg_goals_for"),
        away_gf_away_pm=away_stats.get("gf_away_pm") or away_stats.get("avg_goals_for"),
        home_position=home_stats.get("standing_position"),
        away_position=away_stats.get("standing_position"),
    )
    # Freeze all 1X2 arms from precisely the same input snapshot.  Legacy stays
    # available for rollback, while the bounded arm is the only candidate that
    # may later be assigned to a canary/full production cohort.
    _bounded_base_kwargs = _selector_input_snapshot(_selection_kwargs)
    _bounded_base_kwargs.update({
        "turn1_1x2": "",
        "turn1_1x2_conv": "",
        "turn1_verdict": "",
        "one_x_two_policy_mode": "bounded",
    })
    _python_base = _python_select_markets(**_bounded_base_kwargs)

    # UEFA Phase-5 freezes the opposite arm from the same feature/LLM snapshot.
    # The alternate selector is Python-only and cannot affect the published
    # result; it exists solely to produce paired forward evidence.
    _uefa_policy_live = dict(uefa_phase_policy or {})
    _uefa_raw_pairs = dict(poisson_data.get("_uefa_phase_raw_markets") or {})
    if _uefa_policy_live and set(_uefa_raw_pairs) == {"control", "phase"}:
        def _evidence_probabilities(markets: dict) -> dict[str, object]:
            p1x2_raw = dict(markets.get("p1x2") or {})
            btts_raw = dict(
                markets.get("p_btts_production")
                or markets.get("p_btts") or {}
            )
            effects = dict(markets.get("uefa_phase_market_effects") or {})
            over = effects.get("over_2_5_probability")
            if over is None:
                over = dict(markets.get("ou_table") or {}).get("2.5")

            def _fraction(value: object) -> float:
                parsed = float(value)
                return round(parsed / 100.0 if parsed > 1.0 else parsed, 8)

            total = sum(float(p1x2_raw.get(key, 0.0)) for key in (
                "home", "draw", "away",
            ))
            if total <= 0:
                raise ValueError("UEFA_PHASE_PAIRED_1X2_REQUIRED")
            return {
                "p1x2": {
                    key: round(float(p1x2_raw[key]) / total, 8)
                    for key in ("home", "draw", "away")
                },
                "btts_yes": _fraction(btts_raw.get("yes", 50.0)),
                "over_2_5": _fraction(over if over is not None else 50.0),
            }

        _selected_arm = str(
            _uefa_policy_live.get("effective_arm") or "CONTROL"
        ).casefold()
        if _selected_arm not in {"control", "phase"}:
            _selected_arm = "control"
        _other_arm = "phase" if _selected_arm == "control" else "control"
        _paired_probability_payload = {
            _selected_arm: _evidence_probabilities(
                _bounded_base_kwargs["poisson_data"]
            )
        }
        # Publish the exact probability-side mutations produced by the selected
        # deterministic arm back onto the canonical Poisson payload.  The
        # selector normally runs on a defensive copy in Python-only mode.
        for _key in ("p_btts_production", "uefa_phase_market_effects"):
            if _key in _bounded_base_kwargs["poisson_data"]:
                poisson_data[_key] = copy.deepcopy(
                    _bounded_base_kwargs["poisson_data"][_key]
                )
        _alternate_poisson = copy.deepcopy(poisson_data)
        _alternate_poisson.pop("_uefa_phase_raw_markets", None)
        _alternate_poisson.update(copy.deepcopy(_uefa_raw_pairs[_other_arm]))
        _alternate_policy = copy.deepcopy(_uefa_policy_live)
        _alternate_config = dict(_alternate_policy.get(
            "candidate_policy" if _other_arm == "phase" else "control_policy"
        ) or {})
        for _key in (
            "lambda_factors", "one_x_two_prior", "source_lambda_factors",
            "confidence_caps", "prompt_facts",
        ):
            if _key in _alternate_config:
                _alternate_policy[_key] = copy.deepcopy(_alternate_config[_key])
        for _key, _default in (
            ("venue_blend", 0.0), ("btts_logit_delta", 0.0),
            ("btts_threshold", 50.0), ("over_2_5_logit_delta", 0.0),
        ):
            _alternate_policy[_key] = float(
                _alternate_config.get(_key, _default) or _default
            )
        _alternate_policy.update({
            "effective_arm": _other_arm.upper(),
            "used_for_final_prediction": _other_arm == "phase",
            "phase_adjustment_applied": _other_arm == "phase",
            "production_effect": (
                "PHASE_AND_MARKETS" if _other_arm == "phase"
                else "GENERIC_UEFA_ONLY"
            ),
        })
        _alternate_kwargs = _selector_input_snapshot(_bounded_base_kwargs)
        _alternate_kwargs.update({
            "poisson_data": _alternate_poisson,
            "market_odds": copy.deepcopy(market_odds),
            "h2h": copy.deepcopy(h2h),
            "uefa_phase_policy": _alternate_policy,
        })
        _python_select_markets(**_alternate_kwargs)
        _paired_probability_payload[_other_arm] = _evidence_probabilities(
            _alternate_poisson
        )
        _uefa_policy_live.update({
            "control_probabilities": _paired_probability_payload["control"],
            "candidate_probabilities": _paired_probability_payload["phase"],
            "published_probabilities": _paired_probability_payload[_selected_arm],
            "publication_integrity_status": "VALID",
        })
        uefa_phase_policy.update(_uefa_policy_live)
        if isinstance(poisson_data.get("uefa_phase_policy"), dict):
            poisson_data["uefa_phase_policy"].update(_uefa_policy_live)

    _bounded_settings = load_bounded_1x2_settings()
    _legacy_signal_available = any((t1_1x2, t1_ou, t1_ah_side, t1_verdict))
    if not _legacy_signal_available:
        # With no legacy signal all three selector contracts reduce to the same
        # Python input graph.  Preserve counterfactual identities by reference/
        # copy instead of executing and logging the deterministic graph 3x.
        _legacy = copy.deepcopy(_python_base)
        _bounded = copy.deepcopy(_python_base)
    else:
        _legacy_kwargs = _selector_input_snapshot(_selection_kwargs)
        _legacy_kwargs["one_x_two_policy_mode"] = "legacy"
        _legacy_kwargs["legacy_diagnostic_authorized"] = True
        _legacy = _python_select_markets(**_legacy_kwargs)

        _bounded_kwargs = _selector_input_snapshot(_selection_kwargs)
        _bounded_kwargs["one_x_two_policy_mode"] = "bounded"
        _bounded_kwargs["one_x_two_experimental_policy_weight"] = _bounded_settings.experimental_policy_weight
        _bounded = _python_select_markets(**_bounded_kwargs)

    # This rollout owns 1X2 only.  The bounded selector is deliberately run as a
    # complete deterministic calculation for a clean 1X2 counterfactual, but no
    # incidental NT/Best-Bet side effect may leak into other market families.
    def _replace_1x2(base: dict, candidate: dict) -> dict:
        merged = dict(base)
        merged["1x2"] = dict(candidate.get("1x2") or {})
        return merged

    _provider_meta = _t1_runtime or {}
    _treatment = bounded_1x2_treatment_identity(
        provider=provider_identity(),
        requested_model=str(_provider_meta.get("requested_model") or model),
        response_model=_provider_meta.get("response_model"),
        system_fingerprint=_provider_meta.get("system_fingerprint"),
        prompt_version=PROMPT_VERSION,
        schema_version=SCHEMA_VERSION,
        feature_snapshot_version="prediction_features_v1",
        settings=_bounded_settings,
    )
    _active_1x2_arm, _canary_assigned, _rollout_blocker = bounded_1x2_active_arm(
        _bounded_settings, match_id, treatment_id=_treatment["treatment_id"],
    )
    # Case 5 adds a second, manual authorization boundary.  This is checked
    # only when the bounded arm would otherwise have policy effect; SHADOW
    # collection stays observational.  Missing registry, drift, or a kill
    # switch therefore falls back to the frozen Python base.
    _case5_effect = {"policy_effect": "PYTHON_ONLY", "reason": "SHADOW_COLLECTION"}
    if _active_1x2_arm == "bounded":
        _case5_effect = _case5_policy_effect(_treatment)
        if _case5_effect.get("policy_effect") != "TREATMENT_ALLOWED":
            _active_1x2_arm = "python_base"
            _canary_assigned = False
            _rollout_blocker = _case5_effect.get("reason") or "CASE5_POLICY_BLOCKED"
    _integrity = _bounded_1x2_integrity(_python_base, _bounded)
    if _integrity["status"] != "VALID":
        logger.error("[1X2-Bounded] %s; fail-closed to python_base", _integrity["status"])
        _bounded = copy.deepcopy(_python_base)
        _raw_signal = llm_signal(llm_pick=t1_1x2, python_pick=_python_base["1x2"].get("prediction"), available=bool(t1_1x2))
        _bounded["1x2"].update({
            "llm_signal": _raw_signal,
            "experimental_policy_weight_requested": experimental_policy_weight(
                _raw_signal, _bounded_settings.experimental_policy_weight,
            ),
            "experimental_policy_weight_applied": 0.0,
            "bounded_integrity_status": "BOUNDED_MUTATION_VIOLATION",
        })
        _active_1x2_arm = "python_base"
        _rollout_blocker = "BOUNDED_MUTATION_VIOLATION"
    if _bounded_settings.mode == "off":
        result = copy.deepcopy(_python_base)
        _active_1x2_arm = "python_base"
    elif _active_1x2_arm == "python_base":
        # Shadow, control, integrity failure, Case 5 drift, registry absence,
        # or kill switch: publish the complete deterministic Python baseline.
        # Do not splice its 1X2 values into a legacy result, since the legacy
        # selector can itself apply LLM logic to other market families.
        result = copy.deepcopy(_python_base)
    elif _active_1x2_arm == "bounded":
        # The integrity contract below guarantees that this differs from the
        # baseline only in the bounded, non-economic 1X2 display fields.
        result = copy.deepcopy(_bounded)
    else:
        # Defensive fail-closed fallback for an unknown rollout arm.
        result = copy.deepcopy(_python_base)
        _active_1x2_arm = "python_base"
        _rollout_blocker = _rollout_blocker or "UNKNOWN_POLICY_ARM"

    result["llm_1x2_policy"] = {
        "policy_version": BOUNDED_1X2_POLICY_VERSION,
        "mode": _bounded_settings.mode,
        "production_arm": _active_1x2_arm,
        "canary_assigned": _canary_assigned,
        "canary_percent": _bounded_settings.canary_percent,
        "experimental_policy_weight": _bounded_settings.experimental_policy_weight,
        "experimental_policy_weight_version": "agreement_weight_shadow_v1",
        "treatment_identity": _treatment,
        "case5_policy_effect": _case5_effect,
        "rollout_blocker": _rollout_blocker,
        "match_id": match_id,
    }
    _p1x2_cf = poisson_data.get("p1x2") or {}

    def _frozen_1x2(decision: dict) -> dict:
        frozen = dict(decision.get("1x2") or {})
        frozen.update({
            "home_prob": round(float(_p1x2_cf.get("home", 0.0)) / 100.0, 8),
            "draw_prob": round(float(_p1x2_cf.get("draw", 0.0)) / 100.0, 8),
            "away_prob": round(float(_p1x2_cf.get("away", 0.0)) / 100.0, 8),
        })
        return frozen

    _legacy_1x2 = _frozen_1x2(_legacy)
    _python_base_1x2 = _frozen_1x2(_python_base)
    _bounded_1x2 = _frozen_1x2(_bounded)
    # Paired research must use the exact Python result emitted at prediction
    # time, never a later re-computation with a changed engine/configuration.
    # This is provenance only; it is deliberately not an input to selection.
    _python_baseline_identity = {
        "prediction_authority": "PYTHON",
        "probability_engine": str(poisson_data.get("model_used") or "unknown"),
        "feature_snapshot_version": str((_treatment or {}).get("feature_snapshot_version") or "unknown"),
        "snapshot_hash": hashlib.sha256(json.dumps(_python_base_1x2, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest(),
    }
    result["llm_counterfactual"] = {
        "legacy_1x2": _legacy_1x2,
        "python_base_1x2": _python_base_1x2,
        "bounded_1x2": _bounded_1x2,
        # Backward-compatible aliases for the existing evaluator/rows.
        "baseline_1x2": _python_base_1x2,
        "deepseek_1x2": _bounded_1x2,
        "production_arm": _active_1x2_arm,
        "mode": _bounded_settings.mode,
        "canary_assigned": _canary_assigned,
        "python_baseline_identity": _python_baseline_identity,
        "integrity": _integrity,
        "changed": ((
            _python_base_1x2.get("prediction") != _bounded_1x2.get("prediction")
        )),
    }

    # Case 2 is strictly observational.  Freeze all Python market/economic
    # decisions before the extra LLM calls and fail closed if any integration
    # regression mutates them.
    _case2_economic_before = copy.deepcopy({
        key: result.get(key) for key in (
            "1x2", "asian_handicap", "over_under", "btts", "eu_handicap", "double_chance", "best_bet"
        )
    })
    _case2_before_fingerprint = market_economic_fingerprint(result)
    _candidate_shadow = []
    # Legacy TeamStats is mutable.  In a strict historical replay it may only
    # be used for treatment evidence when the source itself supplied an
    # observation time.  Never manufacture provenance from updated_at,
    # ingestion time, the current clock, or kickoff.  Python's separate
    # match-history PIT aggregate remains its own deterministic contract.
    def _source_observed_at(source: dict | None) -> str | None:
        source = source or {}
        return source.get("source_observed_at") or source.get("observed_at")

    _teamstats_pit_missing = historical_evidence_strict and not (
        _source_observed_at(home_stats) and _source_observed_at(away_stats)
    )
    result["historical_pit_provenance"] = {
        "historical_strict": bool(historical_evidence_strict),
        "teamstats_status": "PIT_PROVENANCE_UNKNOWN" if _teamstats_pit_missing else "VALID_OR_NOT_REQUIRED",
        "policy": "omit_mutable_teamstats_without_source_observed_at",
    }
    _production_canary_assigned = bool(
        production_canary_assignment
        and production_canary_assignment.get("assigned")
        and production_canary_assignment.get("assigned_arm") == "CANARY"
    )
    _shadow_context_assigned = bool(shadow_collection_assignment and shadow_collection_assignment.get("assigned"))
    _paper_context_assigned = bool(paper_trading_assignment and paper_trading_assignment.get("assigned"))
    _evidence_context_required = _production_canary_assigned or _shadow_context_assigned or _paper_context_assigned
    # V3.2 mirror needs the exact canonical Evidence V2 snapshot on CONTROL as
    # well, but it must not make the V2 production call eligible.  Snapshot
    # construction is local/deterministic; the V3.2 provider call runs later.
    _evidence_snapshot_required = _evidence_context_required or bool(v32_shadow_mirror)
    _research_candidate_assessments_required = _shadow_context_assigned or _paper_context_assigned
    _one_x_two_evidence: dict | None = None
    _evidence_snapshot: dict | None = None
    _v32_mirror_candidate: dict | None = None
    _v32_mirror_snapshot: dict | None = None
    _v32_mirror_snapshot_error: str | None = None
    if _evidence_snapshot_required and os.getenv("LLM_MARKET_CANDIDATE_SHADOW_ENABLED", "true").lower() in {"1", "true", "yes"} and match_id is not None:
        def _observed_at(source: dict | None) -> str | None:
            return _source_observed_at(source)

        def _lineup_certainty(lineup: dict | None) -> str:
            lineup = lineup or {}
            if lineup.get("confirmed") is True or str(lineup.get("status") or "").lower() == "confirmed":
                return "confirmed"
            return "probable" if lineup else "unknown"

        # Use the quote's observation time when it exists.  For historical
        # replay, an unknown or post-as-of quote must not be relabelled as a
        # contemporaneous executable candidate.
        _candidate_snapshot_at = _observed_at(market_odds) or datetime.now(timezone.utc).isoformat()
        # A paper arm has its own frozen identity and may deliberately run next
        # to the immutable shadow collection.  It still uses the same validated
        # evidence contract; it never inherits the shadow treatment id.
        _collection_treatment = (
            (production_canary_assignment or {}).get("treatment")
            or
            (paper_trading_assignment or {}).get("treatment")
            or (shadow_collection_assignment or {}).get("treatment")
            or {}
        )
        _evidence_mode = str(_collection_treatment.get("evidence_mode") or os.getenv("LLM_EVIDENCE_MODE", "full")).strip().lower()
        _odds_mode = str(_collection_treatment.get("odds_mode") or os.getenv("LLM_EVIDENCE_ODDS_MODE", "include")).strip().lower()
        try:
            _evidence_snapshot = build_evidence_snapshot(
                prediction_as_of=prediction_as_of or _candidate_snapshot_at,
                feature_snapshot_version=str(
                    _collection_treatment.get("feature_snapshot_version") or "prediction_features_v1"
                ),
                mode=_evidence_mode,
                odds_mode=_odds_mode,
                historical_strict=historical_evidence_strict,
                evidence_specs=[
                    {"path": "stats.home.xg", "value": home_stats.get("xg_per_match"), "semantic_type": "xg_metric", "source": "team_stats", "observed_at": _observed_at(home_stats), "already_used_by_python_model": True},
                    {"path": "stats.away.xg", "value": away_stats.get("xg_per_match"), "semantic_type": "xg_metric", "source": "team_stats", "observed_at": _observed_at(away_stats), "already_used_by_python_model": True},
                    {"path": "stats.home.xga", "value": home_stats.get("xga_per_match"), "semantic_type": "xga_metric", "source": "team_stats", "observed_at": _observed_at(home_stats), "already_used_by_python_model": True},
                    {"path": "stats.away.xga", "value": away_stats.get("xga_per_match"), "semantic_type": "xga_metric", "source": "team_stats", "observed_at": _observed_at(away_stats), "already_used_by_python_model": True},
                    # The raw date is an input to Python's derived rest-days
                    # feature, so context_only must not re-introduce it.
                    {"path": "schedule.home.last_match_at", "value": home_stats.get("last_match_date"), "semantic_type": "schedule_metric", "source": "match_history", "observed_at": _observed_at(home_stats), "already_used_by_python_model": True},
                    {"path": "schedule.away.last_match_at", "value": away_stats.get("last_match_date"), "semantic_type": "schedule_metric", "source": "match_history", "observed_at": _observed_at(away_stats), "already_used_by_python_model": True},
                    {"path": "schedule.home.rest_days", "value": home_stats.get("rest_days"), "semantic_type": "fatigue_metric", "category": "derived", "source": "schedule_calculator", "feature_version": "rest_days_v1", "derived_from_paths": ["schedule.home.last_match_at"], "already_used_by_python_model": True},
                    {"path": "schedule.away.rest_days", "value": away_stats.get("rest_days"), "semantic_type": "fatigue_metric", "category": "derived", "source": "schedule_calculator", "feature_version": "rest_days_v1", "derived_from_paths": ["schedule.away.last_match_at"], "already_used_by_python_model": True},
                    {"path": "lineup.home.formation", "value": (home_lineup or {}).get("formation"), "semantic_type": "lineup_status", "source": "fotmob", "observed_at": _observed_at(home_lineup), "lineup_certainty": _lineup_certainty(home_lineup), "already_used_by_python_model": False},
                    {"path": "lineup.away.formation", "value": (away_lineup or {}).get("formation"), "semantic_type": "lineup_status", "source": "fotmob", "observed_at": _observed_at(away_lineup), "lineup_certainty": _lineup_certainty(away_lineup), "already_used_by_python_model": False},
                    # `missing` is the canonical resolved-lineup key.  It is
                    # also consumed by the missing-player/Python module path.
                    {"path": "lineup.home.missing_players", "value": (home_lineup or {}).get("missing"), "semantic_type": "injury_status", "source": "fotmob", "observed_at": _observed_at(home_lineup), "lineup_certainty": _lineup_certainty(home_lineup), "already_used_by_python_model": True},
                    {"path": "lineup.away.missing_players", "value": (away_lineup or {}).get("missing"), "semantic_type": "injury_status", "source": "fotmob", "observed_at": _observed_at(away_lineup), "lineup_certainty": _lineup_certainty(away_lineup), "already_used_by_python_model": True},
                    {"path": "odds.asian_handicap.market", "value": (market_odds or {}).get("spreads"), "semantic_type": "odds_quote", "source": "1xBet", "observed_at": _observed_at(market_odds), "already_used_by_python_model": True},
                    {"path": "odds.over_under.market", "value": (market_odds or {}).get("totals"), "semantic_type": "odds_quote", "source": "1xBet", "observed_at": _observed_at(market_odds), "already_used_by_python_model": True},
                ],
            )
        except EvidenceValidationError as _evidence_exc:
            _evidence_snapshot = None
            _v32_mirror_snapshot_error = str(_evidence_exc)
            logger.warning("[LLM-Evidence] invalid snapshot: %s", _evidence_exc)
        if _evidence_snapshot is not None:
            # The evidence/odds prompt contract is material treatment identity,
            # not annotation. Do not overwrite fields on a raw Turn-1 id: that
            # would silently pool full/context_only/blinded cohorts.
            if production_canary_assignment is not None:
                # Production influence is bound to the exact registered
                # treatment. Reconstructing it from legacy Turn-1 metadata can
                # silently swap prompt/schema/evidence identities.
                _context_treatment = copy.deepcopy(_collection_treatment)
            else:
                from backend.core.eval.deepseek_case5 import canonical_treatment
                _context_policy_version = _treatment["policy_version"]
                if (
                    (shadow_collection_assignment and shadow_collection_assignment.get("assigned"))
                    or (paper_trading_assignment and paper_trading_assignment.get("assigned"))
                ):
                    _context_policy_version = "|".join((
                        _context_policy_version,
                        f"claim_registry={CLAIM_REGISTRY_VERSION}",
                        "evidence_contract=strict_evidence_v1",
                    ))
                _context_treatment = canonical_treatment(
                    provider=_treatment["provider"], model=_treatment["model"],
                    model_fingerprint=_treatment["model_fingerprint"], prompt_version=_treatment["prompt_version"],
                    schema_version=_treatment["schema_version"], policy_version=_context_policy_version,
                    evidence_mode=_evidence_snapshot["mode"], odds_mode=_evidence_snapshot["odds_mode"],
                    thinking_mode=_treatment["thinking_mode"],
                    feature_snapshot_version=_evidence_snapshot["feature_snapshot_version"],
                    market_policy_version=_treatment["market_policy_version"],
                    created_at=_treatment.get("created_at"),
                )
            _treatment = {**_treatment, **_context_treatment}
            result["llm_1x2_policy"]["treatment_identity"] = _treatment
        # Re-check at the last safe boundary before any evidence-provider call.
        # Queue admission can be valid while data collection makes the job stale.
        _temporal_status = (
            llm_budget.current_temporal_status() if llm_budget is not None else "ELIGIBLE"
        )
        # The legacy Turn-1 direction remains an ungrounded observation only.
        # A separate evidence-bound contextual assessment is the sole Case-3
        # signal that could ever become policy-eligible after shadow research.
        if _temporal_status == "KICKOFF_DEADLINE_EXPIRED":
            _one_x_two_evidence = {
                "validation_status": "KICKOFF_DEADLINE_EXPIRED",
                "temporal_status": "KICKOFF_DEADLINE_EXPIRED",
                "provider_status": "NOT_ATTEMPTED",
                "provider_runtime": {"status": "NOT_ATTEMPTED", "reason": "KICKOFF_DEADLINE_EXPIRED"},
                "raw": {
                    "subject_id": None, "evidence_snapshot_id": (_evidence_snapshot or {}).get("evidence_snapshot_id"),
                    "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False,
                },
            }
        elif _evidence_snapshot is None:
            _one_x_two_evidence = {"validation_status": "EVIDENCE_INVALID", "raw": {
                "subject_id": None, "evidence_snapshot_id": None,
                "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False,
            }}
        else:
            _p = poisson_data.get("p1x2") or {}
            _context_subject = {
                "subject_id": hashlib.sha256(json.dumps({
                    "match_id": match_id, "selection": (result.get("1x2") or {}).get("prediction"),
                    "p1x2": _p, "evidence_snapshot_id": _evidence_snapshot["evidence_snapshot_id"],
                }, sort_keys=True, default=str).encode()).hexdigest(),
                "market": "1x2_context",
                "selection": (result.get("1x2") or {}).get("prediction"),
                "python_probabilities": _p,
                "evidence_snapshot_id": _evidence_snapshot["evidence_snapshot_id"],
            }
            _v32_mirror_candidate = copy.deepcopy(_context_subject)
            _v32_mirror_snapshot = copy.deepcopy(_evidence_snapshot)
            if _evidence_context_required:
                # The registered production treatment owns the transport
                # identity as well as prompt/schema.  Shadow and paper paths
                # deliberately retain the bounded non-thinking default.
                _production_thinking_mode = (
                    bool(_collection_treatment.get("thinking_mode"))
                    if _production_canary_assigned else None
                )
                _one_x_two_evidence = _candidate_shadow_assessment(
                    candidate=_context_subject, evidence_snapshot=_evidence_snapshot,
                    use_case="1x2_context", model=model, budget=llm_budget,
                    priority="P0" if _production_canary_assigned else "P1" if _paper_context_assigned else "P2",
                    min_evidence_items=int((production_canary_assignment or {}).get("evidence_min_items") or 2),
                    min_semantic_categories=int((production_canary_assignment or {}).get("evidence_min_semantic_categories") or 2),
                    production_expected_thinking_mode=_production_thinking_mode,
                )
            else:
                # CONTROL mirror-only path: never spend a V2 thinking call.
                _one_x_two_evidence = {
                    "validation_status": "NOT_ASSIGNED",
                    "raw": {
                        "subject_id": _context_subject["subject_id"],
                        "evidence_snapshot_id": _evidence_snapshot["evidence_snapshot_id"],
                        "assessment": "unavailable", "claims": [], "analysis": "",
                        "policy_eligible": False,
                    },
                    "provider_status": "NOT_CALLED",
                }
        if production_canary_assignment is not None:
            # Build the observed identity from the frozen application contract
            # plus the actual provider response facts.  Never inherit a model or
            # fingerprint from config when the response says otherwise.
            _expected_context_identity = copy.deepcopy(production_canary_assignment.get("treatment") or {})
            _runtime_identity = dict(_one_x_two_evidence.get("runtime_identity") or {})
            _observed_context_identity = copy.deepcopy(_expected_context_identity)
            _observed_context_identity.update({key: value for key, value in {
                "provider": _runtime_identity.get("provider"),
                "model": _runtime_identity.get("actual_model") or _runtime_identity.get("model"),
                "model_fingerprint": _runtime_identity.get("model_fingerprint"),
                "thinking_mode": _runtime_identity.get("thinking_mode"),
                "evidence_mode": (_evidence_snapshot or {}).get("mode"),
                "odds_mode": (_evidence_snapshot or {}).get("odds_mode"),
                "feature_snapshot_version": (_evidence_snapshot or {}).get("feature_snapshot_version"),
            }.items() if value not in (None, "")})
            result["llm_1x2_policy"]["treatment_identity"] = _observed_context_identity
        result["llm_1x2_context_assessment"] = {
            **_one_x_two_evidence,
            "evidence_snapshot": _evidence_snapshot,
        }
        result["llm_1x2_policy"].update({
            "raw_turn1_signal_status": "EVIDENCE_UNGROUNDED_SHADOW",
            "evidence_context_status": _one_x_two_evidence["validation_status"],
            "evidence_context_policy_effect": "shadow_none",
            "evidence_snapshot_id": (_evidence_snapshot or {}).get("evidence_snapshot_id"),
            "evidence_mode": (_evidence_snapshot or {}).get("mode"),
            "evidence_odds_mode": (_evidence_snapshot or {}).get("odds_mode"),
        })
        _candidate_inputs = {
            "asian_handicap": {
                "distribution": poisson_data.get("margin_distribution") or {},
                # Preserve the complete quote ladder that produced this exact
                # selection; h2h is unrelated market state and must not define
                # an AH candidate identity.
                "odds_snapshot": {
                    "spreads": (market_odds or {}).get("spreads"),
                    "spreads_lines": (market_odds or {}).get("spreads_lines"),
                },
            },
            "over_under": {
                "distribution": poisson_data.get("total_distribution") or {},
                "odds_snapshot": {
                    "totals": (market_odds or {}).get("totals"),
                    "totals_lines": (market_odds or {}).get("totals_lines"),
                },
            },
        } if _research_candidate_assessments_required else {}
        for _market, _input in _candidate_inputs.items():
            _odds_path = "odds.asian_handicap.market" if _market == "asian_handicap" else "odds.over_under.market"
            _quote_item = next((item for item in (_evidence_snapshot or {}).get("items", []) if item.get("path") == _odds_path), None)
            if historical_evidence_strict and (
                not _quote_item
                or _quote_item.get("availability_status") != "available"
                or _quote_item.get("quality_status") != "valid"
                or not _quote_item.get("observed_at")
                or _quote_item.get("observed_at") > (_evidence_snapshot or {}).get("prediction_as_of", "")
            ):
                # No point-in-time quote means no historical exact-candidate
                # evaluation.  This does not affect the deterministic result.
                logger.info("[LLM-MarketCandidate] skip %s: historical quote not PIT-valid", _market)
                continue
            try:
                _candidate = build_candidate(
                    match_id=match_id,
                    market=_market,
                    result=result.get(_market) or {},
                    settlement_distribution=_input["distribution"],
                    odds_snapshot=_input["odds_snapshot"],
                    odds_snapshot_at=(_quote_item or {}).get("observed_at") or _candidate_snapshot_at,
                    model_evaluation_version="ensemble_settlement_v1",
                )
            except ValueError as _candidate_exc:
                # A malformed probability unit or settlement contract must
                # never be sent to the LLM.  This is a shadow-observability
                # failure only and cannot mutate Python market economics.
                logger.warning("[LLM-MarketCandidate] unavailable %s: %s", _market, _candidate_exc)
                _candidate = None
            if _candidate is not None:
                if _evidence_snapshot is None:
                    _assessment = {"validation_status": "EVIDENCE_INVALID", "raw": {
                        "subject_id": _candidate["candidate_evaluation_id"], "evidence_snapshot_id": None,
                        "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False,
                    }}
                else:
                    _candidate["evidence_snapshot_id"] = _evidence_snapshot["evidence_snapshot_id"]
                    _candidate["prediction_as_of"] = _evidence_snapshot["prediction_as_of"]
                    _candidate["feature_snapshot_version"] = _evidence_snapshot["feature_snapshot_version"]
                    _assessment = _candidate_shadow_assessment(
                        candidate=_candidate, evidence_snapshot=_evidence_snapshot,
                        use_case="ah_candidate" if _market == "asian_handicap" else "ou_candidate", model=model,
                        budget=llm_budget,
                    )
                _candidate_shadow.append({
                    "candidate": _candidate, **_assessment, "policy_effect": "shadow_none",
                    "freshness": "VALID_AT_CREATION", "evidence_snapshot": _evidence_snapshot,
                })
    # A probe is P3: only scheduled after canonical and shadow candidate work;
    # its own atomic admissions can return PROBE_SKIPPED_BUDGET without touching
    # the prediction result.
    if _t1_vote_request is not None:
        _t1_vote_future = _CONSENSUS_EXECUTOR.submit(
            _run_consensus_probe,
            _t1_vote_request["model"], _t1_vote_request["messages"],
            canonical_pick=_t1_vote_request["canonical_pick"],
            canonical_conviction=_t1_vote_request["canonical_conviction"],
            canonical_conv_src=_t1_vote_request["canonical_conv_src"],
            want_logprobs=_t1_vote_request["want_logprobs"], budget=llm_budget,
        )
    _case2_after_fingerprint = market_economic_fingerprint(result)
    if _case2_after_fingerprint != _case2_before_fingerprint:
        # This should be unreachable: no candidate assessment has authority
        # over the Python result.  Restore its frozen state rather than letting
        # a shadow feature alter a real market/Best Bet decision.
        for _key, _value in _case2_economic_before.items():
            result[_key] = _value
        for _row in _candidate_shadow:
            _row["validation_status"] = "LLM_MARKET_MUTATION_VIOLATION"
            _row["raw"] = {
                "subject_id": (_row.get("candidate") or {}).get("candidate_evaluation_id"),
                "evidence_snapshot_id": ((_row.get("evidence_snapshot") or {}).get("evidence_snapshot_id")),
                "assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False,
            }
        logger.error("[LLM-MarketCandidate] LLM_MARKET_MUTATION_VIOLATION; restored Python-only economics")
        _case2_status = "LLM_MARKET_MUTATION_VIOLATION"
    else:
        _case2_status = "VALID"
    result["llm_market_candidate_integrity"] = {
        "status": _case2_status,
        "before_fingerprint": _case2_before_fingerprint,
        "after_fingerprint": _case2_after_fingerprint,
        "policy": "shadow_only_no_economic_authority_v1",
    }
    result["llm_market_candidates"] = _candidate_shadow

    # PAPER_TRADING is a distinct, explicitly admitted experiment.  The
    # contextual LLM response remains a categorical input only; the helper
    # builds a second Python-owned state/economics/selector result without
    # mutating the published control result above.
    if paper_trading_assignment is not None:
        try:
            from backend.core.paper_trading_experiment import run_paper_experiment
            result["paper_trading_experiment"] = run_paper_experiment(
                assignment=paper_trading_assignment,
                observed_identity=result["llm_1x2_policy"].get("treatment_identity") or {},
                context_assessment=result.get("llm_1x2_context_assessment") or {},
                poisson_data=poisson_data,
                selection_kwargs=_selection_kwargs,
                control_result=result,
                market_odds=market_odds,
            )
        except Exception as _paper_exc:
            # The experimental arm is strictly optional.  A programming or
            # persistence-adjacent issue must retain the original Python
            # prediction as the published contract.
            logger.exception("[PaperTrading] experimental arm unavailable")
            result["paper_trading_experiment"] = {
                "status": "PAPER_TREATMENT_UNAVAILABLE",
                "reason": "PAPER_EXPERIMENT_RUNTIME_ERROR",
                "detail": str(_paper_exc)[:180],
                "policy_effect": "NONE",
            }

    # The production canary is admitted outside this pure calculation module.
    # Only the evidence-grounded categorical context signal enters the bounded
    # transform; raw Turn-1 remains diagnostic and all economics are recomputed
    # by the ordinary Python selector/helpers.
    if production_canary_assignment is not None:
        try:
            from backend.core.production_early_canary import run_production_canary
            _control_before_canary = copy.deepcopy(result)
            _control_p1x2 = poisson_data.get("p1x2") or {}
            if _control_before_canary.get("1x2") is not None:
                _control_before_canary["1x2"].update({
                    "home_prob": round(float(_control_p1x2.get("home", 0.0)) / 100.0, 3),
                    "draw_prob": round(float(_control_p1x2.get("draw", 0.0)) / 100.0, 3),
                    "away_prob": round(float(_control_p1x2.get("away", 0.0)) / 100.0, 3),
                })
            _control_before_canary["poisson_probs"] = copy.deepcopy(poisson_data)
            _production_canary = run_production_canary(
                assignment=production_canary_assignment,
                observed_identity=result["llm_1x2_policy"].get("treatment_identity") or {},
                context_assessment=result.get("llm_1x2_context_assessment") or {},
                poisson_data=poisson_data,
                selection_kwargs=_selection_kwargs,
                control_result=_control_before_canary,
                market_odds=market_odds,
            )
            if _production_canary.get("status") == "CANARY_APPLIED":
                _published = copy.deepcopy(_production_canary["published_result"])
                result.update(_published)
                poisson_data = copy.deepcopy(_production_canary["adjusted_poisson"])
                result["poisson_probs"] = poisson_data
                result["prediction_authority"] = _production_canary["prediction_authority"]
                result["llm_effect"] = _production_canary["llm_effect"]
            result["production_canary"] = _production_canary
            result.setdefault("prediction_authority", _production_canary.get("prediction_authority") or "PYTHON")
            result.setdefault("llm_effect", _production_canary.get("llm_effect") or "NONE")
        except Exception as _canary_exc:
            logger.exception("[ProductionCanary] bounded arm unavailable; publishing Python control")
            from backend.core.production_early_canary import unavailable_production_canary
            result["production_canary"] = unavailable_production_canary(
                assignment=production_canary_assignment, control_result=result,
                reason="CANARY_RUNTIME_ERROR", detail=str(_canary_exc)[:180],
            )

    if v32_shadow_mirror:
        _natural_v2 = None
        if _production_canary_assigned and (_one_x_two_evidence or {}).get("validation_status") == "VALID":
            _natural_v2 = {
                "validation_status": "VALID",
                "assessment": ((_one_x_two_evidence or {}).get("raw") or {}).get("assessment"),
                "target_outcome": ((_one_x_two_evidence or {}).get("raw") or {}).get("target_outcome"),
                "treatment_id": (production_canary_assignment or {}).get("treatment_id"),
            }
        result["_v32_shadow_mirror_input"] = {
            "candidate": copy.deepcopy(_v32_mirror_candidate),
            "evidence_snapshot": copy.deepcopy(_v32_mirror_snapshot),
            "snapshot_error": _v32_mirror_snapshot_error,
            "v2_assessment": _natural_v2,
        }

    # Inject p1x2 raw probs into 1x2 dict
    _p1x2_r = poisson_data.get("p1x2", {})
    result["1x2"]["home_prob"] = round(_p1x2_r.get("home", 0) / 100, 3)
    result["1x2"]["draw_prob"] = round(_p1x2_r.get("draw", 0) / 100, 3)
    result["1x2"]["away_prob"] = round(_p1x2_r.get("away", 0) / 100, 3)

    # Ensure best_bet.confidence matches market confidence (clamping)
    _bb_result = result.get("best_bet") or {}
    _bb_mkt = _bb_result.get("market")
    if _bb_mkt and _bb_mkt in result:
        result["best_bet"]["confidence"] = result[_bb_mkt].get("confidence", result["best_bet"]["confidence"])

    # A prior-season non-goal estimate is intentionally usable in production,
    # but never carries the same certainty as provider-native xG.  Apply the
    # declared haircut only after every market/gate has made its normal choice,
    # keeping pick/edge semantics intact while making the uncertainty visible.
    _xg_estimate_haircut = max(
        float(home_stats.get("xg_estimate_confidence_haircut") or 0.0),
        float(away_stats.get("xg_estimate_confidence_haircut") or 0.0),
    )
    if _xg_estimate_haircut > 0:
        for _market, _data in result.items():
            if isinstance(_data, dict) and isinstance(_data.get("confidence"), (float, int)):
                _data["confidence"] = round(max(0.40, float(_data["confidence"]) - _xg_estimate_haircut), 3)
        _bb_mkt = (result.get("best_bet") or {}).get("market")
        if _bb_mkt and _bb_mkt in result:
            result["best_bet"]["confidence"] = result[_bb_mkt].get("confidence")
        result["xg_estimate_confidence_haircut"] = _xg_estimate_haircut
        logger.info("[PriorXG] non-goal estimate haircut applied: -%.2f confidence", _xg_estimate_haircut)

    poisson_data.pop("_uefa_phase_raw_markets", None)

    total = time.time() - t_react_start
    logger.info(f"[ReAct] Python markets ✓ {total:.1f}s | mode=python_select")
    logger.info("[ReAct] ── PYTHON MARKET RESULT ──")
    logger.info(f"  1X2        : {result.get('1x2', {}).get('prediction')} conf={result.get('1x2', {}).get('confidence')}")
    logger.info(f"  O/U        : {result.get('over_under', {}).get('prediction')} {result.get('over_under', {}).get('line')} conf={result.get('over_under', {}).get('confidence')}")
    logger.info(f"  AH         : {result.get('asian_handicap', {}).get('side')} {result.get('asian_handicap', {}).get('line')} conf={result.get('asian_handicap', {}).get('confidence')}")
    logger.info(f"  EU         : {result.get('eu_handicap', {}).get('side')} {result.get('eu_handicap', {}).get('line')} conf={result.get('eu_handicap', {}).get('confidence')}")
    logger.info(f"  BTTS       : {result.get('btts', {}).get('prediction')} conf={result.get('btts', {}).get('confidence')}")
    _bb_log = result.get("best_bet") or {}
    logger.info(f"  Best Bet   : {_bb_log.get('market') or '—'} | {_bb_log.get('selection') or '—'} conf={_bb_log.get('confidence') or '—'}")
    logger.info("=" * 60)
    mode_str = "python_only" if not use_llm_turn1 else "python_select"
    return result, {
        "turn1": t1,
        "turn2": mode_str,
        "turn1_vote": _t1_vote,
        "turn1_vote_future": _t1_vote_future,
        "turn1_runtime": {
            **(_t1_runtime or {"status": "SKIPPED"}),
            "prompt_version": PROMPT_VERSION,
            "schema_version": SCHEMA_VERSION,
            "input_fingerprint": input_fingerprint(_t1_req_messages) if use_llm_turn1 else None,
        },
        "legacy_probe": _legacy_probe,
        "legacy_probe_reason": _legacy_probe_reason,
        "legacy_requested": _legacy_requested,
    }


# ─── Prompt Builder (single-shot fallback) ────────────────────────────────────

# Strict JSON schema untuk single-shot fallback — output DIJAMIN valid + flat format
# (OpenAI json_schema strict / Ollama format=schema). Bikin JSON-repair tak perlu.
def _mkt(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_SINGLE_SHOT_SCHEMA = _mkt({
    "summary": {"type": "string"},
    "1x2": _mkt({
        "prediction": {"type": "string"},
        "home_prob": {"type": "number"}, "draw_prob": {"type": "number"}, "away_prob": {"type": "number"},
        "confidence": {"type": "number"}, "reasoning": {"type": "string"},
    }),
    "asian_handicap": _mkt({
        "line": {"type": "string"}, "side": {"type": "string"},
        "confidence": {"type": "number"}, "reasoning": {"type": "string"},
    }),
    "over_under": _mkt({
        "line": {"type": "string"}, "prediction": {"type": "string"},
        "confidence": {"type": "number"}, "reasoning": {"type": "string"},
    }),
    "btts": _mkt({
        "prediction": {"type": "string"}, "confidence": {"type": "number"}, "reasoning": {"type": "string"},
    }),
    "eu_handicap": _mkt({
        "line": {"type": "string"}, "side": {"type": "string"},
        "confidence": {"type": "number"}, "reasoning": {"type": "string"},
    }),
    "best_bet": _mkt({
        "market": {"type": "string"}, "selection": {"type": "string"},
        "market_odds": {"type": ["number", "null"]}, "confidence": {"type": "number"},
        "stat_argument": {"type": "string"},
    }),
})


def _build_prompt(
    home_team: str,
    away_team: str,
    home_stats: dict,
    away_stats: dict,
    h2h: list[dict],
    home_record: dict | None,
    away_record: dict | None,
    home_streaks: dict | None,
    away_streaks: dict | None,
    market_odds: dict | None = None,
    poisson_data: dict | None = None,
    home_lineup: dict | None = None,
    away_lineup: dict | None = None,
    home_players: list[dict] | None = None,
    away_players: list[dict] | None = None,
    player_module: dict | None = None,
    ws_features: dict | None = None,
    match_league: str | None = None,
) -> str:

    home_section    = _format_team_section(home_team, home_stats, home_record, home_streaks, "HOME")
    away_section    = _format_team_section(away_team, away_stats, away_record, away_streaks, "AWAY")
    h2h_section     = _format_h2h(home_team, away_team, h2h)
    poisson_sec     = _format_poisson_section(poisson_data, home_team, away_team) if poisson_data \
                      else "── POISSON ──\nData xG tidak tersedia."
    odds_section    = _format_odds_section(market_odds, home_team, away_team) if market_odds \
                      else "── MARKET ODDS ──\nTidak tersedia."
    lineup_section  = _format_lineup_section(home_team, away_team, home_lineup, away_lineup)
    player_section  = _format_player_stats_section(
        home_players, away_players, home_team, away_team,
        home_lineup_xg=home_stats.get("lineup_xg_projection"),
        away_lineup_xg=away_stats.get("lineup_xg_projection"),
    )
    player_module_section = _format_player_module_section(player_module)

    # WhoScored/FotMob/H2H section — replaces sc_* Sofascore proxy
    ws_section = ""
    if ws_features:
        try:
            from backend.core.formatters.whoscored import format_ws_features_section
            _is_nt = bool(match_league and match_league in _NT_COMPETITIONS)
            ws_section = format_ws_features_section(
                home_team=home_team,
                away_team=away_team,
                ws_data=ws_features,
                is_nt=_is_nt,
            )
        except Exception as _ws_fmt_err:
            import logging as _lg
            _lg.getLogger(__name__).warning(f"[WS-fmt] {_ws_fmt_err}")

    league = home_stats.get("league", "Unknown")
    fifa_section = ""
    if match_league and match_league in _NT_COMPETITIONS:
        fifa_section = _format_fifa_section(home_team, away_team, home_stats.get("fifa_ranking"))

    # Context brief berita (Opsi A) — paritas dgn builder ReAct.
    ctx_brief_section = ""
    _ctx_text = home_stats.get("context_brief_text")
    if _ctx_text:
        ctx_brief_section = f"\n{_ctx_text}\n"

    return f"""Analisis pertandingan dan return JSON prediksi.

MATCH: {home_team} vs {away_team} | {league}

{home_section}

{away_section}

{lineup_section}{player_section}{player_module_section}{h2h_section}
{ws_section}{fifa_section}{ctx_brief_section}
{poisson_sec}

{odds_section}

INSTRUKSI:
1. Gunakan Poisson probabilities (tabel lengkap di atas) sebagai dasar confidence — panduan kalibrasi ada di system prompt
2. Adjust confidence berdasarkan: momentum L5, venue split stats, efficiency ratio, H2H, odds pasar
3. Pilih LINE OPTIMAL untuk tiap market (lihat tabel Poisson): O/U pilih line yang Poisson% paling jauh dari 50% → edge terbesar; AH/EU pilih yang edge vs pasar tertinggi
4. best_bet = market+line dengan edge terbesar vs implied odds; jika no odds: pilih confidence tertinggi. HANYA asian_handicap, over_under, atau btts yang boleh jadi best_bet — 1x2 dan eu_handicap DILARANG. asian_handicap dengan line ≥ 1.00 (misal -1.00, -1.25, -1.50, -1.75, dst.) juga DILARANG jadi best_bet (win rate historis hanya 29%).
5. confidence di best_bet HARUS SAMA PERSIS dengan confidence market tersebut di predictions
6. Sertakan angka spesifik (xG, Poisson %, venue split) dalam reasoning
7. PENTING: Setiap market harus jadi KEY TERPISAH di level TERATAS JSON

Return HANYA JSON:
{{"summary":"2 kalimat ringkasan","1x2":{{"prediction":"Home","home_prob":0.51,"draw_prob":0.25,"away_prob":0.24,"confidence":0.68,"reasoning":"Poisson 51%+venue xG+form"}},"asian_handicap":{{"line":"-0.75","side":"Home","confidence":0.60,"reasoning":"AH Eff% -0.75→X% vs implied"}},"over_under":{{"line":"2.75","prediction":"Over","confidence":0.62,"reasoning":"AsianTtl 2.75→X% edge vs odds"}},"btts":{{"prediction":"Yes","confidence":0.65,"reasoning":"BTTS%+venue xGA"}},"eu_handicap":{{"line":"-1.5","side":"Home","confidence":0.58,"reasoning":"EU HDP -1.5→X%"}},"best_bet":{{"market":"over_under","selection":"Over 2.75","market_odds":1.85,"confidence":0.62,"stat_argument":"AsianTtl+venue xG+momentum"}}}}"""


# ─── Response Validator ───────────────────────────────────────────────────────

def _to_float(val, default=0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _parse_and_validate(raw: str, home_team: str | None = None, away_team: str | None = None) -> dict:
    # Single-shot kini pakai json_schema STRICT (lihat _SINGLE_SHOT_SCHEMA) → output
    # dijamin JSON valid + flat format. Bracket-repair & normalisasi nested-format lama
    # dihapus; cukup strip wrapper (reasoning model/Ollama) + json.loads.
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    raw = re.sub(r"```(?:json)?\s*", "", raw).strip().rstrip("`").strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        logger.error(f"No JSON object found in response. Stripped: '{raw[:200]}'")
        raise json.JSONDecodeError("No JSON object found", raw, 0)
    data = json.loads(raw[start:end + 1])

    # Defensif: normalize "pick" → "prediction" (schema sudah pakai "prediction", tapi
    # provider non-strict/Ollama lama mungkin tetap kirim "pick").
    for _mk in ("1x2", "btts", "over_under", "asian_handicap", "eu_handicap"):
        if isinstance(data.get(_mk), dict) and "pick" in data[_mk] and "prediction" not in data[_mk]:
            data[_mk]["prediction"] = data[_mk]["pick"]

    # Normalisasi probabilitas 1x2 agar total = 1.0
    if "1x2" in data:
        pred_1x2 = data["1x2"]
        h = _to_float(pred_1x2.get("home_prob"), 0.0)
        d = _to_float(pred_1x2.get("draw_prob"), 0.0)
        a = _to_float(pred_1x2.get("away_prob"), 0.0)
        total = h + d + a
        if total > 0 and abs(total - 1.0) > 0.05:
            data["1x2"]["home_prob"] = round(h / total, 3)
            data["1x2"]["draw_prob"] = round(d / total, 3)
            data["1x2"]["away_prob"] = round(a / total, 3)

    # ── Fix 1: Normalize 1X2 prediction team name → "Home"/"Away"/"Draw" ──
    # LLM kadang output nama tim ("Napoli") alih-alih "Home"/"Away"/"Draw"
    if "1x2" in data and isinstance(data["1x2"], dict):
        _raw_pick = (data["1x2"].get("prediction") or "").strip()
        _pick_low = _raw_pick.lower()
        if _pick_low in ("home", "1"):
            data["1x2"]["prediction"] = "Home"
        elif _pick_low in ("away", "2"):
            data["1x2"]["prediction"] = "Away"
        elif _pick_low in ("draw", "x", "tie"):
            data["1x2"]["prediction"] = "Draw"
        elif home_team and _pick_low == home_team.lower():
            logger.warning(f"[AutoFix] 1X2 prediction '{_raw_pick}' → 'Home' (team name normalization)")
            data["1x2"]["prediction"] = "Home"
        elif away_team and _pick_low == away_team.lower():
            logger.warning(f"[AutoFix] 1X2 prediction '{_raw_pick}' → 'Away' (team name normalization)")
            data["1x2"]["prediction"] = "Away"
        elif home_team and home_team.lower() in _pick_low:
            logger.warning(f"[AutoFix] 1X2 prediction '{_raw_pick}' → 'Home' (partial team name match)")
            data["1x2"]["prediction"] = "Home"
        elif away_team and away_team.lower() in _pick_low:
            logger.warning(f"[AutoFix] 1X2 prediction '{_raw_pick}' → 'Away' (partial team name match)")
            data["1x2"]["prediction"] = "Away"

    # ── Fix 5: Enforce minimum O/U line = 1.5 (Over 1.0 is trivially true) ──
    if "over_under" in data and isinstance(data["over_under"], dict):
        _ou_line_raw = str(data["over_under"].get("line", "2.5"))
        try:
            _ou_line_val = float(_ou_line_raw)
            if _ou_line_val < 1.5:
                logger.warning(f"[AutoFix] O/U line {_ou_line_val} < 1.5 → forced to 1.5")
                data["over_under"]["line"] = "1.5"
        except (ValueError, TypeError):
            pass

    # Clamp confidence ke [0.40, 0.80] — hindari over/under confident
    for key in ["1x2", "asian_handicap", "over_under", "btts", "eu_handicap"]:
        if key in data and "confidence" in data[key]:
            raw_conf = _to_float(data[key]["confidence"], 0.55)
            data[key]["confidence"] = round(max(0.40, min(0.80, raw_conf)), 3)

    # Validasi best_bet field
    if "best_bet" in data and isinstance(data["best_bet"], dict):
        bb = data["best_bet"]

        # Pastikan field wajib ada
        if not bb.get("market"):
            bb["market"] = "1x2"
        if not bb.get("selection"):
            bb["selection"] = "N/A"

        # ── Normalize market name ──
        _MARKET_NORM = {
            "asian handicap": "asian_handicap",
            "eu handicap": "eu_handicap",
            "european handicap": "eu_handicap",
            "over/under": "over_under",
            "over under": "over_under",
            "both teams to score": "btts",
        }
        raw_market = (bb.get("market") or "").strip()
        bb["market"] = _MARKET_NORM.get(raw_market.lower(), raw_market.lower().replace(" ", "_"))

        # ── KRITIS: Enforce best_bet.confidence = market confidence ──
        # Ini mencegah model "naik sendiri" confidence di best_bet
        market_key = bb.get("market")
        if market_key and market_key in data and isinstance(data[market_key], dict):
            market_conf = data[market_key].get("confidence")
            if market_conf is not None:
                logger.debug(
                    f"Syncing best_bet.confidence from {bb.get('confidence')} "
                    f"→ {market_conf} ({market_key})"
                )
                bb["confidence"] = market_conf
        else:
            # Clamp jika tidak bisa sync
            if "confidence" in bb:
                bb["confidence"] = round(max(0.40, min(0.80, _to_float(bb["confidence"], 0.55))), 3)

        if "market_odds" in bb:
            bb["market_odds"] = _to_float(bb.get("market_odds"), 0.0) or None

        # ── Fix 4a: Block 1x2 and eu_handicap as best_bet (akurasi historis rendah) ──
        _bb_excluded = {"1x2", "eu_handicap"}
        if bb.get("market") in _bb_excluded:
            logger.warning(
                f"[AutoFix] best_bet blocked — excluded market: {bb.get('market')}"
            )
            del data["best_bet"]
            bb = {}  # prevent further processing on deleted key

        # ── Fix 4: Block best_bet with negative edge (LLM sometimes picks negative-EV bets) ──
        _bb_edge = bb.get("edge") or bb.get("edge_pct")
        # Also extract edge from reasoning text if no explicit edge field
        # e.g. LLM writes "edge=-20.2%" inside reasoning string
        if _bb_edge is None:
            _reasoning_text = bb.get("reasoning", "") or bb.get("stat_argument", "") or ""
            _edge_match = re.search(r'\bedge\s*[=:]\s*([+-]?\d+\.?\d*)\s*%', _reasoning_text, re.IGNORECASE)
            if _edge_match:
                _bb_edge = _edge_match.group(1)
        if _bb_edge is not None:
            _edge_val = _to_float(_bb_edge, 0.0)
            if _edge_val < 0:
                logger.warning(
                    f"[AutoFix] best_bet blocked — negative edge: {_edge_val} "
                    f"(market={bb.get('market')}, selection={bb.get('selection')})"
                )
                del data["best_bet"]

    return data


# ─── Main prediction function ─────────────────────────────────────────────────

def predict_match(
    home_team: str,
    away_team: str,
    home_stats: dict,
    away_stats: dict,
    h2h: list[dict],
    home_record: dict | None = None,
    away_record: dict | None = None,
    home_streaks: dict | None = None,
    away_streaks: dict | None = None,
    market_odds: dict | None = None,
    home_lineup: dict | None = None,
    away_lineup: dict | None = None,
    home_players: list[dict] | None = None,
    away_players: list[dict] | None = None,
    player_module: dict | None = None,
    model: str = DEFAULT_MODEL,
    match_league: str | None = None,
    cup_context: dict | None = None,
    uefa_phase_policy: dict | None = None,
    home_ah_form: list[dict] | None = None,
    away_ah_form: list[dict] | None = None,
    log_queue=None,
    use_llm_turn1: bool = True,
    league_ha_ratio: float | None = None,
    home_btts_rate: float | None = None,
    away_btts_rate: float | None = None,
    ws_features: dict | None = None,
    vote_shadow: bool = False,
    match_id: int | None = None,
    prediction_as_of: str | None = None,
    historical_evidence_strict: bool = False,
    kickoff_at=None,
    prediction_id: str | None = None,
    shadow_collection_assignment: dict | None = None,
    paper_trading_assignment: dict | None = None,
    production_canary_assignment: dict | None = None,
    v32_shadow_mirror: bool = False,
    domestic_cup_policy_context: dict | None = None,
    ou_math_only: bool = False,
    ou_disabled_math_rules: tuple[str, ...] = (),
) -> dict:
    import inspect as _ou_inspect
    _ou_args = locals().copy()
    _ou_upstream = {key: copy.deepcopy(_ou_args[key]) for key in _ou_inspect.signature(predict_match).parameters
                    if key not in {"log_queue", "ou_math_only", "ou_disabled_math_rules"}}
    if set(ou_disabled_math_rules) - {"cup_dampen"}:
        raise ValueError("UNKNOWN_OU_MATH_ABLATION")
    _llm_budget = None if ou_math_only else get_or_create_budget(
        prediction_id=prediction_id, match_id=match_id, kickoff_at=kickoff_at,
    )
    def _recent_xg_ready(stats: dict) -> bool:
        recent = (stats.get("seasonal_blend") or {}).get("recent_xg")
        return True if recent is None else bool(recent.get("available"))

    _home_l5_ready = _recent_xg_ready(home_stats)
    _away_l5_ready = _recent_xg_ready(away_stats)

    # 1. Pre-compute ensemble probabilities (Python math, tidak bergantung LLM)
    # Prioritas lambda: opponent-adjusted → venue season → overall season.
    # L5 is applied exactly once below by `_apply_l5_momentum`; selecting L5 as
    # the base here and then applying the momentum ratio double-counts the same
    # observations (e.g. season=1.00, L5=1.20 became 1.272 instead of 1.060).
    lam_home_raw = float(_first_not_none(
        home_stats.get("adj_lambda"),
        home_stats.get("_player_module_fallback_lambda"),
        home_stats.get("xg_home_pm"),
        home_stats.get("xg_per_match"),
        1.3,
    ))
    lam_away_raw = float(_first_not_none(
        away_stats.get("adj_lambda"),
        away_stats.get("_player_module_fallback_lambda"),
        away_stats.get("xg_away_pm"),
        away_stats.get("xg_per_match"),
        1.3,
    ))
    # [Cup-B] Dampen lambda untuk cup/knockout — per-competition calibration.
    # UCL avg 3.26 goals/match → minimal dampening. UEL 2.95, UECL 2.91 → mild.
    # Old flat ×0.88/×0.82 was too aggressive for high-scoring UEFA comps.
    _UEFA_DAMPEN = {
        "Champions League":  (0.97, 0.94),  # Almost no dampen — UCL is attacking
        "Europa League":     (0.95, 0.90),  # Mild dampen
        "Conference League": (0.93, 0.88),  # More dampen — lower quality, defensive
    }
    from backend.core.ablation import disabled as _global_abl
    def _abl(name):
        return name in ou_disabled_math_rules or _global_abl(name)
    if match_league in _UEFA_COMPETITIONS and not _abl("cup_dampen"):
        h_src = home_stats.get("stats_source", home_stats.get("league", ""))
        a_src = away_stats.get("stats_source", away_stats.get("league", ""))
        _source_factors = dict(
            (uefa_phase_policy or {}).get("source_lambda_factors") or {}
        )
        _legacy_pair = _UEFA_DAMPEN.get(match_league, (0.93, 0.88))
        _factor_home = float(_source_factors.get("home", _legacy_pair[0]))
        _factor_away = float(_source_factors.get("away", _legacy_pair[1]))
        if h_src != match_league:
            lam_home_raw = round(lam_home_raw * _factor_home, 3)
            logger.info(f"[Cup-B/C] λ_home ×{_factor_home} ({match_league}, stats from [{h_src}])")
        if a_src != match_league:
            lam_away_raw = round(lam_away_raw * _factor_away, 3)
            logger.info(f"[Cup-B/C] λ_away ×{_factor_away} ({match_league}, stats from [{a_src}])")
    elif match_league in _DOMESTIC_CUPS and not _abl("cup_dampen"):
        # [C] Domestic cup: away team juga lebih defensif
        lam_home_raw = round(lam_home_raw * 0.93, 3)
        lam_away_raw = round(lam_away_raw * 0.90, 3)
        logger.info(f"[Cup-B/C] λ home×0.93 away×0.90 (domestic cup: {match_league})")

    # ── NT Lambda Shrinkage (Gelman & Hill 2006) ────────────────────────────────
    # Goals-as-xG proxy produces extreme lambdas (Japan 2.84, Morocco GA 0.48).
    # Shrink toward global NT mean to regularize — stronger without shots data.
    # Less shrinkage if real shots data available (better parameter quality).
    if match_league and match_league in _NT_COMPETITIONS and not _abl("nt_shrink"):
        _NT_MEAN_ATK = 1.35   # Global NT average goals/match
        _NT_MEAN_DEF = 1.35   # Symmetric: avg goals conceded ≈ avg goals scored globally

        _h_has_shots = bool(home_stats.get("avg_shots"))
        _a_has_shots = bool(away_stats.get("avg_shots"))
        _shrink_h = 0.10 if _h_has_shots else 0.18
        _shrink_a = 0.10 if _a_has_shots else 0.18

        _lam_h_pre = lam_home_raw
        _lam_a_pre = lam_away_raw
        lam_home_raw = round(lam_home_raw * (1 - _shrink_h) + _NT_MEAN_ATK * _shrink_h, 3)
        lam_away_raw = round(lam_away_raw * (1 - _shrink_a) + _NT_MEAN_DEF * _shrink_a, 3)
        logger.info(
            f"[NT-Shrink] λ_home {_lam_h_pre:.2f}→{lam_home_raw:.2f} "
            f"(shrink={_shrink_h:.0%}{'✓shots' if _h_has_shots else ''}), "
            f"λ_away {_lam_a_pre:.2f}→{lam_away_raw:.2f} "
            f"(shrink={_shrink_a:.0%}{'✓shots' if _a_has_shots else ''})"
        )

    # ── Malikov & Kim (2024) Finishing Efficiency (OffEff) Correction ────────────
    # Tim memiliki persistent finishing efficiency gap hingga ±15 gol/musim vs xG.
    # Arsenal: OffEff=1.20 (+20%), Man Utd: OffEff=0.84 (-16%).
    # Formula: λ_adj = λ_raw × (avg_goals_for / xg_per_match)
    # Threshold: hanya diterapkan jika |OffEff - 1.0| > 0.05 (>5% gap, bukan noise).
    # Cap: [0.82, 1.22] agar tidak melebih-lebihkan adjustment (sesuai paper).
    # Skipped saat adj_lambda sudah ada (opponent-adjusted) — OffEff sudah tidak applicable.
    # Freeze a compact, pre-OffEff provenance record for future PIT policy
    # selection.  This record is observational only: the live policy still
    # executes the exact same arithmetic below.
    def _offeff_side_capture(stats: dict, side: str, pre_lambda: float) -> dict:
        prior = stats.get("_offeff_pit_capture") or {}
        venue = "home" if side == "home" else "away"
        return {
            "matches_played": stats.get("matches_played"),
            "xg_matches": stats.get("_current_xg_matches"),
            "overall_goals_pm": stats.get("avg_goals_for"),
            "overall_xg_pm_post_leagueeff": stats.get("xg_per_match"),
            "overall_xg_pm_pre_leagueeff": prior.get("overall_xg_pm_pre_leagueeff"),
            "venue_goals_pm": stats.get(f"gf_{venue}_pm"),
            "venue_xg_pm_post_leagueeff": stats.get(f"xg_{venue}_pm"),
            "venue_xg_pm_pre_leagueeff": prior.get("venue_xg_pm_pre_leagueeff"),
            "league_eff_factor": prior.get("league_eff_factor"),
            "seasonal_blend": stats.get("seasonal_blend"),
            "adj_lambda_present": stats.get("adj_lambda") is not None,
            "pre_offeff_lambda": pre_lambda,
        }

    _offeff_pit_v1 = {
        "capture_version": "offeff_pit_capture_v1",
        "prediction_as_of": prediction_as_of,
        "kickoff": kickoff_at.isoformat() if hasattr(kickoff_at, "isoformat") else kickoff_at,
        "match_id": match_id,
        "league": match_league,
        "pre_offeff_lambda_home": lam_home_raw,
        "pre_offeff_lambda_away": lam_away_raw,
        "home": _offeff_side_capture(home_stats, "home", lam_home_raw),
        "away": _offeff_side_capture(away_stats, "away", lam_away_raw),
        "is_cup": bool(cup_context or uefa_phase_policy),
        "is_nt": bool(match_league and match_league in _NT_COMPETITIONS),
        "match_league": match_league,
        "n_matches_for_variance": None,
        "offeff_policy_version": "current_v1",
    }
    _offeff_h_eval = _offeff_a_eval = None

    _gf_h = home_stats.get("avg_goals_for")
    _xg_h = home_stats.get("xg_per_match")
    if (
        _gf_h is not None
        and _xg_h is not None
        and home_stats.get("adj_lambda") is None
        and not _abl("off_eff")
    ):
        _offeff_h_eval = evaluate_offensive_efficiency(
            _gf_h, _xg_h,
            score_matches=home_stats.get("matches_played"),
            xg_matches=home_stats.get("_current_xg_matches"),
        )
        if _offeff_h_eval.applied:
            lam_home_raw = round(lam_home_raw * _offeff_h_eval.factor, 3)
            logger.info(
                f"[OffEff] λ_home ×{_offeff_h_eval.factor:.3f} "
                f"(goals={_gf_h:.2f}/xG={_xg_h:.2f}, Malikov&Kim 2024)"
            )
        elif _offeff_h_eval.reason != "OFFEFF_WITHIN_NEUTRAL_BAND":
            logger.info("[OffEff] λ_home neutral: %s (score_n=%s xg_n=%s)",
                        _offeff_h_eval.reason, home_stats.get("matches_played"),
                        home_stats.get("_current_xg_matches"))

    _gf_a = away_stats.get("avg_goals_for")
    _xg_a = away_stats.get("xg_per_match")
    if (
        _gf_a is not None
        and _xg_a is not None
        and away_stats.get("adj_lambda") is None
        and not _abl("off_eff")
    ):
        _offeff_a_eval = evaluate_offensive_efficiency(
            _gf_a, _xg_a,
            score_matches=away_stats.get("matches_played"),
            xg_matches=away_stats.get("_current_xg_matches"),
        )
        if _offeff_a_eval.applied:
            lam_away_raw = round(lam_away_raw * _offeff_a_eval.factor, 3)
            logger.info(
                f"[OffEff] λ_away ×{_offeff_a_eval.factor:.3f} "
                f"(goals={_gf_a:.2f}/xG={_xg_a:.2f}, Malikov&Kim 2024)"
            )
        elif _offeff_a_eval.reason != "OFFEFF_WITHIN_NEUTRAL_BAND":
            logger.info("[OffEff] λ_away neutral: %s (score_n=%s xg_n=%s)",
                        _offeff_a_eval.reason, away_stats.get("matches_played"),
                        away_stats.get("_current_xg_matches"))

    for _side, _evaluation, _stats in (
        ("home", _offeff_h_eval, home_stats),
        ("away", _offeff_a_eval, away_stats),
    ):
        _offeff_pit_v1[_side].update({
            "current_raw_factor": (_evaluation.raw_factor if _evaluation else None),
            "current_clipped_factor": (_evaluation.factor if _evaluation else 1.0),
            "current_factor_applied": bool(_evaluation and _evaluation.applied),
            "current_reason": (_evaluation.reason if _evaluation else (
                "OFFEFF_ADJ_LAMBDA_SKIP" if _stats.get("adj_lambda") is not None
                else "OFFEFF_ABLATED" if _abl("off_eff") else "OFFEFF_INPUT_MISSING"
            )),
        })
    _offeff_pit_v1["post_offeff_lambda_home"] = lam_home_raw
    _offeff_pit_v1["post_offeff_lambda_away"] = lam_away_raw

    # Apply L5 momentum blend (league-aware)
    # Default: 70% season + 30% L5
    # PL/Serie A/La Liga (top-tier high-variance + tactical chess): 50/50
    # → captures manager changes, rotation, recent form swings (Path C)
    _high_variance_leagues = {"Premier League", "Serie A", "La Liga"}
    _l5_w = 0.0 if _abl("l5_momentum") else (0.50 if match_league in _high_variance_leagues else 0.30)

    lam_home = _apply_l5_momentum(
        lam_home_raw, home_stats.get("xg_home_last5"), home_stats.get("xg_home_pm"),
        l5_weight=_l5_w if _home_l5_ready else 0.0,
    )
    lam_away = _apply_l5_momentum(
        lam_away_raw, away_stats.get("xg_away_last5"), away_stats.get("xg_away_pm"),
        l5_weight=_l5_w if _away_l5_ready else 0.0,
    )
    if not _home_l5_ready or not _away_l5_ready:
        logger.info(
            "[L5Momentum] disabled by current-season xG coverage: home=%s away=%s",
            _home_l5_ready, _away_l5_ready,
        )
    if lam_home != lam_home_raw or lam_away != lam_away_raw:
        logger.info(
            f"[L5Momentum] λ home {lam_home_raw:.3f}→{lam_home:.3f} | "
            f"λ away {lam_away_raw:.3f}→{lam_away:.3f} (l5_w={_l5_w})"
        )

    # ── L5 DEFENSIVE xGA momentum → OPPONENT λ (production capped, env kill-switch) ──
    # xGA L5 tim NAIK vs baseline season → pertahanan bocor → λ LAWAN naik (& sebaliknya).
    # Efek ke OPPONENT lambda (bukan λ tim sendiri). Cap ±3% (NT ±2%). Shadow before/after
    # disimpan. Belum terbukti naikkan akurasi — forward eval wajib.
    _l5def = {"enabled": False, "home_mult": 1.0, "away_mult": 1.0,
              "lam_home_before": lam_home, "lam_away_before": lam_away,
              "lam_home_after": lam_home, "lam_away_after": lam_away,
              "reason": "INSUFFICIENT_CURRENT_SEASON_XG" if not (_home_l5_ready or _away_l5_ready) else None}
    if (os.getenv("L5_DEF_MOMENTUM_ENABLED", "true").lower() in ("1", "true", "yes")
            and (_home_l5_ready or _away_l5_ready)):
        _is_nt_l5 = bool(match_league and match_league in _NT_COMPETITIONS)
        _cap = float(os.getenv("L5_DEF_MOMENTUM_NT_CAP", "0.02") if _is_nt_l5
                     else os.getenv("L5_DEF_MOMENTUM_CAP", "0.03"))
        _beta = 0.03

        def _def_mult(xga_l5, xga_base):
            if xga_l5 is None or xga_base is None or xga_base <= 0:
                return 1.0
            ratio = max(-1.0, min(1.0, (xga_l5 - xga_base) / max(xga_base, 0.25)))
            return max(1 - _cap, min(1 + _cap, math.exp(_beta * ratio)))

        # home defense (xGA home L5 vs baseline) → AWAY λ ; away defense → HOME λ
        _hd = _def_mult(
            _first_not_none(
                home_stats.get("xga_home_last5"),
                home_stats.get("xga_last5"),
            ),
            _first_not_none(
                home_stats.get("xga_home_pm"),
                home_stats.get("xga_per_match"),
                home_stats.get("xga_pm"),
            ),
        )
        _ad = _def_mult(
            _first_not_none(
                away_stats.get("xga_away_last5"),
                away_stats.get("xga_last5"),
            ),
            _first_not_none(
                away_stats.get("xga_away_pm"),
                away_stats.get("xga_per_match"),
                away_stats.get("xga_pm"),
            ),
        )
        _lh_b, _la_b = lam_home, lam_away
        lam_away = round(lam_away * _hd, 3)   # home leaking → away scores more
        lam_home = round(lam_home * _ad, 3)   # away leaking → home scores more
        _l5def.update(enabled=True, home_mult=round(_ad, 4), away_mult=round(_hd, 4),
                      lam_home_after=lam_home, lam_away_after=lam_away)
        if abs(_hd - 1) > 1e-6 or abs(_ad - 1) > 1e-6:
            logger.info(
                f"[L5DefMomentum] cap=±{_cap}: home_def×{_hd:.4f}→away λ {_la_b:.3f}→{lam_away:.3f} | "
                f"away_def×{_ad:.4f}→home λ {_lh_b:.3f}→{lam_home:.3f}")

    # ── DC team-ratings blend (opponent-adjusted MLE, leak-free by construction) ──
    # SATU titik blend sebelum ensemble → semua hilir (NB+DC tau, tabel market,
    # market_service, GAP anchor) otomatis konsisten. dc_lambda diisi
    # prediction_service (liga domestik, cutoff=match_date). w dari
    # dc_ratings.DC_RATINGS_WEIGHT (env / runtime toggle); 0 = identik pipeline lama.
    # Tidak ikut OffEff/L5-momentum (decay DC sudah meng-capture recency — hindari
    # double-counting momentum, lihat audit).
    from backend.core.math import dc_ratings as _dcr
    # Bobot dari stats dict (di-set prediction_service per-request) — fallback global.
    # Mencegah toggle global berubah ANTARA compute dan blend (audit #2).
    _dc_w = home_stats.get("dc_blend_w", _dcr.DC_RATINGS_WEIGHT)
    _dc_lh = home_stats.get("dc_lambda")
    _dc_la = away_stats.get("dc_lambda")

    # ── Adaptive DC-NT weight untuk extreme cross-confed skill gap ──────────────
    # DC-NT MLE lebih akurat dari raw-stats untuk extreme mismatch karena raw-stats
    # mencerminkan lawan di kompetisi biasa (Germany vs France/Spain di Nations League
    # → raw λ ~2.3; Curacao vs Jamaica di CONCACAF → raw λ ~2.2 → hampir sama).
    # DC-NT ratings opponent-adjusted justru menangkap gap 6:1 ini.
    # Threshold: ≥5.0 → +0.15 (extreme, mis. Germany-Curacao 6.27); ≥3.0 → +0.10 (large).
    if home_stats.get("dc_source") == "nt" and _dc_lh and _dc_la:
        _dc_lh_f, _dc_la_f = float(_dc_lh), float(_dc_la)
        if _dc_lh_f > 0 and _dc_la_f > 0:
            _dc_ratio_nt = max(_dc_lh_f, _dc_la_f) / max(0.01, min(_dc_lh_f, _dc_la_f))
            if _dc_ratio_nt >= 5.0:
                _dc_w = min(0.90, _dc_w + 0.15)
                logger.info(f"[DC-AdaptiveW] NT extreme gap dc_ratio={_dc_ratio_nt:.2f} ≥ 5.0 → w={_dc_w:.2f}")
            elif _dc_ratio_nt >= 3.0:
                _dc_w = min(0.85, _dc_w + 0.10)
                logger.info(f"[DC-AdaptiveW] NT large gap dc_ratio={_dc_ratio_nt:.2f} ≥ 3.0 → w={_dc_w:.2f}")

    _dc_guard_trace = {
        "mode": _dcr.DC_LEAGUE_GUARD_MODE,
        "eligible": False,
        "used_guarded": False,
    }
    if _dc_w > 0 and _dc_lh and _dc_la:
        _pre_h, _pre_a = lam_home, lam_away
        _legacy_h = round((1 - _dc_w) * lam_home + _dc_w * float(_dc_lh), 3)
        _legacy_a = round((1 - _dc_w) * lam_away + _dc_w * float(_dc_la), 3)
        _dc_guard_trace["legacy_lambda"] = {"home": _legacy_h, "away": _legacy_a}
        if home_stats.get("dc_source") == "league" and _dcr.DC_LEAGUE_GUARD_MODE != "legacy":
            _guarded_h, _guarded_a, _guard_meta = _dcr.guard_dc_lambdas(
                lam_home,
                lam_away,
                float(_dc_lh),
                float(_dc_la),
                int(home_stats.get("dc_apps") or 0),
                int(away_stats.get("dc_apps") or 0),
                float(_dc_w),
            )
            _dc_guard_trace.update(
                eligible=True,
                guarded_lambda={"home": _guarded_h, "away": _guarded_a},
                diagnostics=_guard_meta,
            )
            if _dcr.DC_LEAGUE_GUARD_MODE == "on":
                lam_home, lam_away = _guarded_h, _guarded_a
                _dc_guard_trace["used_guarded"] = True
            else:
                lam_home, lam_away = _legacy_h, _legacy_a
        else:
            lam_home, lam_away = _legacy_h, _legacy_a
        logger.info(
            f"[DC-Ratings] λ blend w={_dc_w}: home {_pre_h:.3f}→{lam_home:.3f} "
            f"(dc={_dc_lh}) | away {_pre_a:.3f}→{lam_away:.3f} (dc={_dc_la})"
        )
        if _dc_guard_trace["eligible"]:
            logger.info(
                f"[DC-Guard] mode={_dc_guard_trace['mode']} "
                f"guarded={_dc_guard_trace['guarded_lambda']} "
                f"diagnostics={_dc_guard_trace['diagnostics']}"
            )

    # ── NT x-confed market-λ anchor (audit 15769, cacat #1) ──────────────────
    # Ganti pendekatan lama "flip label 1x2 di market_service" (cuma menambal arah
    # 1x2 → EU/O-U/BTTS tetap DC-NT-bias + celah threshold 10-15pp). Kini: shrink λ
    # DC-NT → λ implied pasar SAAT DC-NT menentang PASAR LIKUID soal arah, di lintas-
    # konfederasi → SATU titik sebelum ensemble → p1x2/ou/eu/btts SEMUA koheren.
    # Trigger PASAR-saja (tanpa syarat LLM): pasar efisien adalah anchor yang tepat
    # saat model kita kontradiksi harga likuid (lihat audit DC-NT 54.5% — gagal
    # justru saat lawan pasar). Catatan arsitektur: titik ini SEBELUM LLM Turn 1
    # (_react_predict) → t1_1x2 belum ada; deferral LLM+pasar [0.6a] di market_service
    # jadi FALLBACK utk kasus no-ladder (λ pasar tak bisa diturunkan).
    # Syarat: dc_source=="nt", x-confed, DC-NT favorit ≠ favorit pasar, pasar unggulin
    # favoritnya ≥10pp di atas favorit DC-NT, ladder totals+spreads lengkap.
    # Hanya nyala utk NT x-confed ber-odds penuh (≈5/366) → DC-NT (54.5%) utuh di sisanya.
    _nt_market_anchored = False
    _lam_pre_anchor = None   # (λ_home, λ_away) pra-anchor → skala variance NB (cacat #5)
    _anchor_comp = None      # #8: pre/post-anchor prob+edge+compression (SINGLE_BOOK observasi)
    _market_lambda_meta = None   # #5: joint_lambda_1xbet fit meta (di-set ke poisson_data post-ensemble)
    if (_dc_w > 0 and _dc_lh and _dc_la
            and home_stats.get("dc_source") == "nt"):
        from backend.services.market_service import (
            market_implied_lambdas, market_implied_lambdas_joint_fit, NT_MARKET_ANCHOR_W)
        from backend.core.math.dc_ratings_nt import confederation_of as _conf_of
        _mlam_base = market_implied_lambdas(market_odds)
        # #5 PRODUCTION terbatas: joint_lambda_1xbet jadi anchor utama bila fit OK; fallback
        # ke base (totals+spreads) saat fit BAD / data tak lengkap. Shadow comparison disimpan.
        _jf = market_implied_lambdas_joint_fit(market_odds)
        _joint_on = (os.getenv("JOINT_LAMBDA_1X2_ENABLED", "true").lower() in ("1", "true", "yes")
                     and os.getenv("JOINT_LAMBDA_1X2_MODE", "production") == "production")
        _fb_on_bad = os.getenv("JOINT_LAMBDA_FALLBACK_ON_BAD_FIT", "true").lower() in ("1", "true", "yes")
        _fallback_used, _fallback_reason = False, None
        if _joint_on and _jf and (_jf["market_fit_quality"] != "BAD" or not _fb_on_bad):
            _mlam = (_jf["lambda_home"], _jf["lambda_away"])
        else:
            _mlam = _mlam_base
            _fallback_used = True
            _fallback_reason = ("fit_BAD" if (_jf and _jf["market_fit_quality"] == "BAD")
                                else "joint_unavailable" if not _jf else "joint_disabled")
        _market_lambda_meta = {
            "market_lambda_method": (_jf["market_lambda_method"] if (_jf and not _fallback_used)
                                     else "base_totals_spread"),
            "market_lambda_home": (_mlam[0] if _mlam else None),
            "market_lambda_away": (_mlam[1] if _mlam else None),
            "fit_error_1x2": (_jf or {}).get("fit_error_1x2"),
            "fit_error_totals": (_jf or {}).get("fit_error_totals"),
            "fit_error_spread": (_jf or {}).get("fit_error_spread"),
            "market_fit_quality": (_jf or {}).get("market_fit_quality"),
            "fallback_used": _fallback_used, "fallback_reason": _fallback_reason,
            "shadow_base_lambda": list(_mlam_base) if _mlam_base else None,
        }
        if _mlam_base and _jf:
            logger.info(
                f"[joint_lambda_1xbet] quality={_jf['market_fit_quality']} "
                f"fit(1x2={_jf['fit_error_1x2']},tot={_jf['fit_error_totals']},spr={_jf['fit_error_spread']}) "
                f"→ anchor=({_mlam[0]},{_mlam[1]}) {'FALLBACK('+str(_fallback_reason)+')' if _fallback_used else 'JOINT'} "
                f"| shadow base=({_mlam_base[0]},{_mlam_base[1]})")
        _h2h_o = (market_odds or {}).get("h2h") or {}
        if _mlam and _h2h_o.get("implied_home") is not None and _h2h_o.get("implied_away") is not None:
            _hc, _ac = _conf_of(home_team), _conf_of(away_team)
            _imp = {"Home": _h2h_o.get("implied_home"), "Draw": _h2h_o.get("implied_draw"),
                    "Away": _h2h_o.get("implied_away")}
            _mkt_fav = max((k for k in _imp if _imp[k] is not None), key=lambda k: _imp[k])
            _dc_fav = "Home" if lam_home >= lam_away else "Away"
            _mlam_fav = "Home" if _mlam[0] >= _mlam[1] else "Away"  # arah λ-pasar (spreads/totals)
            _lead_pp = ((_imp.get(_mkt_fav) or 0.0) - (_imp.get(_dc_fav) or 0.0)) * 100
            if (_hc and _ac and _hc != _ac          # lintas-konfederasi
                    and not _abl("nt_anchor")
                    and _dc_fav != _mkt_fav         # DC-NT menentang arah pasar (h2h)
                    and _mkt_fav == _mlam_fav       # cacat #2: h2h & ladder SEPAKAT arah
                    #   (cegah anchor ke arah SALAH saat sumber pasar konflik / ladder
                    #   mis-orientasi; juga skip kasus _mkt_fav=Draw yg semantik anchornya murky)
                    and _lead_pp >= 10.0):          # pasar unggulin favoritnya ≥10pp
                _ah, _aw = lam_home, lam_away
                lam_home = round((1 - NT_MARKET_ANCHOR_W) * lam_home + NT_MARKET_ANCHOR_W * _mlam[0], 3)
                lam_away = round((1 - NT_MARKET_ANCHOR_W) * lam_away + NT_MARKET_ANCHOR_W * _mlam[1], 3)
                _nt_market_anchored = True
                _lam_pre_anchor = (_ah, _aw)
                logger.info(
                    f"[NT-MktAnchor] x-confed DC-NT={_dc_fav} lawan pasar={_mkt_fav} "
                    f"(lead {_lead_pp:+.1f}pp): shrink λ w={NT_MARKET_ANCHOR_W} → mkt=({_mlam[0]:.2f},{_mlam[1]:.2f}); "
                    f"home {_ah:.3f}→{lam_home:.3f} | away {_aw:.3f}→{lam_away:.3f}"
                )
                # #8 anchor-compression: lacak pick PRE-anchor (arah model asli=_dc_fav) —
                # berapa edge-nya ditelan anchor? (jawab "model punya sinyal / cuma dikompres")
                try:
                    from backend.services.market_service import _poisson_hda as _phda
                    _idx = {"Home": 0, "Draw": 1, "Away": 2}[_dc_fav]
                    _pre_p = _phda(_ah, _aw)[_idx]
                    _post_p = _phda(lam_home, lam_away)[_idx]
                    _imp_dc = _imp.get(_dc_fav) or 0.0
                    _anchor_comp = {
                        "pick_pre_anchor": _dc_fav,
                        "pre_anchor_model_prob": round(_pre_p * 100, 2),
                        "post_anchor_model_prob": round(_post_p * 100, 2),
                        "pre_anchor_edge": round((_pre_p - _imp_dc) * 100, 2),
                        "post_anchor_edge": round((_post_p - _imp_dc) * 100, 2),
                        "anchor_compression": round((_pre_p - _post_p) * 100, 2),
                    }
                    logger.info(
                        f"[Anchor-Compression] pick_pre={_dc_fav} "
                        f"pre_edge={_anchor_comp['pre_anchor_edge']:+.1f}pp → "
                        f"post_edge={_anchor_comp['post_anchor_edge']:+.1f}pp "
                        f"(compression={_anchor_comp['anchor_compression']:+.1f}pp) — "
                        f"forward: cek apakah pick pre-anchor menang (sinyal nyata) atau kalah (phantom)"
                    )
                except Exception as _ace:
                    logger.warning(f"[Anchor-Compression] skip (non-critical): {_ace}")

            elif (_hc and _ac and _hc != _ac           # lintas-konfederasi
                    and not _abl("nt_amplify")
                    and _dc_fav == _mlam_fav            # arah model & market SAMA
                    and not _nt_market_anchored):       # belum di-anchor
                # ── NT Dominant-Amplify: arah sama tapi pasar jauh lebih ekstrem ──────
                # NT-MktAnchor hanya nyala saat arah BERLAWANAN (directional flip).
                # Kasus ini: DC-NT dan pasar SETUJU arah favorit, tapi pasar price
                # dominant team jauh lebih tinggi dari model (mis. Germany λ=2.58
                # tapi pasar 4.09 — DC-NT masih conservatif karena raw-stats dari
                # UEFA competitive matches).
                # Fix: nudge λ dominant 25% ke arah market. Satu-sisi (underdog TIDAK
                # disentuh) agar tidak circular full-blend. Blowout-gate di market_service
                # tetap melindungi Under picks jika ratio naik di atas threshold.
                _dom_is_home = lam_home >= lam_away
                _mod_dom = lam_home if _dom_is_home else lam_away
                _mkt_dom = _mlam[0] if _dom_is_home else _mlam[1]
                _mkt_total = _mlam[0] + _mlam[1]
                _mkt_frac = _mkt_dom / _mkt_total if _mkt_total > 0 else 0
                _dom_amp_ratio = _mkt_dom / max(0.01, _mod_dom)
                # Trigger: market fraction ≥65% (clearly lopsided) AND ratio ≥1.40 (≥40% gap)
                if _mkt_frac >= 0.65 and _dom_amp_ratio >= 1.40:
                    _NT_DOM_AMP_W = 0.25
                    _pre_dom = _mod_dom
                    _new_dom = round((1 - _NT_DOM_AMP_W) * _mod_dom + _NT_DOM_AMP_W * _mkt_dom, 3)
                    if _dom_is_home:
                        lam_home = _new_dom
                    else:
                        lam_away = _new_dom
                    logger.info(
                        f"[NT-DomAmplify] {'home' if _dom_is_home else 'away'} "
                        f"λ {_pre_dom:.3f}→{_new_dom:.3f} "
                        f"(mkt={_mkt_dom:.3f} frac={_mkt_frac:.0%} ratio={_dom_amp_ratio:.2f}) "
                        f"w={_NT_DOM_AMP_W} — DC-NT conservative on x-confed extreme gap"
                    )

    # Variance untuk NB: venue-specific fallback ke overall
    var_home = home_stats.get("var_goals_home") or home_stats.get("var_goals_overall")
    var_away = away_stats.get("var_goals_away") or away_stats.get("var_goals_overall")

    # Cacat #5 (surgical): anchor bisa dorong λ sisi favorit > var historis → var<mean
    # → NB diam-diam fallback ke Poisson. Pulihkan HANYA saat itu terjadi, dgn skala
    # overdispersion pra-anchor (var/mean). JANGAN sentuh var yg sudah > mean — scaling
    # tanpa syarat menggelembungkan var (mis. 15769 var 3.09 utuh) → geser ensemble →
    # flip stat_fav di match near-balanced → EU/AH incoherent lagi (regresi cacat #1).
    if _nt_market_anchored and _lam_pre_anchor:
        _pre_h, _pre_a = _lam_pre_anchor
        if var_home and _pre_h > 0 and lam_home >= var_home:
            var_home = round(var_home * lam_home / _pre_h, 3)   # > lam_home (NB valid lagi)
        if var_away and _pre_a > 0 and lam_away >= var_away:
            var_away = round(var_away * lam_away / _pre_a, 3)

    # n_matches: minimum matches kedua tim — diteruskan ke ensemble sebagai konteks.
    # Ambang `n_matches < 10` yang dulu mematikan NB DIHAPUS 2026-10-14 (kebijakan
    # operator: pakai xG/xGA musim berjalan apa adanya); kelayakan NB kini murni
    # ditentukan datanya — `_nb_params` menolak variance ≤ mean.
    _n_mp_home = home_stats.get("matches_played") or None
    _n_mp_away = away_stats.get("matches_played") or None
    _n_min_matches = (
        min(x for x in [_n_mp_home, _n_mp_away] if x is not None)
        if any([_n_mp_home, _n_mp_away]) else None
    )

    # PIT handoff for the research-only domestic-cup state counterfactual.  It
    # captures the exact production lambda immediately before the existing
    # legacy knockout factor, allowing the shadow candidate to replace that
    # stage instead of stacking another adjustment on top of it.
    _pre_match_state_lambda = {
        "home": round(lam_home, 3),
        "away": round(lam_away, 3),
    }
    _is_cup_match = bool(cup_context or uefa_phase_policy)
    _knockout_factor = 1.0
    _uefa_phase_pairs = None
    if uefa_phase_policy:
        _uefa_phase_pairs = paired_uefa_lambdas(
            _pre_match_state_lambda, uefa_phase_policy,
        )
        _selected_uefa_arm = str(
            uefa_phase_policy.get("effective_arm")
            or (
                "PHASE" if uefa_phase_policy.get("status") == "ACTIVE"
                and uefa_phase_policy.get("phase_adjustment_applied")
                else "CONTROL"
            )
        ).casefold()
        if _selected_uefa_arm not in _uefa_phase_pairs:
            _selected_uefa_arm = "control"
        _selected_pair = _uefa_phase_pairs[_selected_uefa_arm]
        lam_home = float(_selected_pair["home"])
        lam_away = float(_selected_pair["away"])
        logger.info(
            "[UefaPhase] rollout=%s arm=%s phase=%s control=%s/%s "
            "candidate=%s/%s → published=%.3f/%.3f",
            uefa_phase_policy.get("rollout_status"),
            _selected_uefa_arm.upper(),
            uefa_phase_policy.get("phase_key"),
            _uefa_phase_pairs["control"]["home"],
            _uefa_phase_pairs["control"]["away"],
            _uefa_phase_pairs["phase"]["home"],
            _uefa_phase_pairs["phase"]["away"],
            lam_home, lam_away,
        )
    elif cup_context and cup_context.get("first_leg") is not None:
        _aggregate = cup_context.get("aggregate") or {}
        _knockout_factor = knockout_lambda_factor(
            match_league,
            _aggregate.get("leader"),
        )
        if _knockout_factor != 1.0:
            _pre_ko_lam = (lam_home, lam_away)
            lam_home = round(lam_home * _knockout_factor, 3)
            lam_away = round(lam_away * _knockout_factor, 3)
            logger.info(
                f"[Knockout] λ home {_pre_ko_lam[0]:.3f}→{lam_home:.3f} | "
                f"away {_pre_ko_lam[1]:.3f}→{lam_away:.3f} "
                f"(factor={_knockout_factor:.3f}, leader={_aggregate.get('leader')}, "
                f"{match_league})"
            )
    _is_nt_match = bool(match_league and match_league in _NT_COMPETITIONS)
    _domestic_cup_market_context = {
        "var_home": var_home,
        "var_away": var_away,
        "n_matches": _n_min_matches,
        "is_cup": _is_cup_match,
        "is_nt": _is_nt_match,
        "match_league": match_league,
    }
    _domestic_cup_policy = None
    if domestic_cup_policy_context:
        _policy_captured_at = domestic_cup_policy_context.get("captured_at")
        _policy_input_scope = copy.deepcopy(
            domestic_cup_policy_context.get("input_scope") or {}
        )
        _policy_match_state = copy.deepcopy(
            domestic_cup_policy_context.get("match_state") or {}
        )
        if historical_evidence_strict:
            _policy_input_scope["evidence_mode"] = "RECONSTRUCTED"
            _policy_match_state["evidence_mode"] = "RECONSTRUCTED"
        try:
            if isinstance(_policy_captured_at, str):
                _policy_captured_at = datetime.fromisoformat(_policy_captured_at)
            if not isinstance(_policy_captured_at, datetime):
                _policy_captured_at = (
                    datetime.fromisoformat(prediction_as_of)
                    if prediction_as_of else datetime.utcnow()
                )
            _policy_decision = evaluate_domestic_cup_policy(
                match_id=int(match_id or 0),
                kickoff_at=kickoff_at,
                captured_at=_policy_captured_at,
                input_scope=_policy_input_scope,
                match_state=_policy_match_state,
                pre_match_state_lambda=_pre_match_state_lambda,
                legacy_published_lambda={"home": lam_home, "away": lam_away},
                strength_artifact=(
                    domestic_cup_policy_context.get("strength_artifact") or {}
                ),
                match_state_artifact=(
                    domestic_cup_policy_context.get("match_state_artifact") or {}
                ),
                rollout_authority=(
                    domestic_cup_policy_context.get("rollout_authority") or {}
                ),
                market_model_context=_domestic_cup_market_context,
            )
            _domestic_cup_policy = _policy_decision.to_dict()
            lam_home = float(_policy_decision.published_lambda["home"])
            lam_away = float(_policy_decision.published_lambda["away"])
            logger.info(
                "[DomesticCupPolicy] status=%s arm=%s production_effect=%s "
                "lambda=%s/%s",
                _policy_decision.status,
                _policy_decision.effective_arm,
                _policy_decision.production_effect,
                lam_home,
                lam_away,
            )
        except Exception as _cup_policy_error:
            logger.exception(
                "[DomesticCupPolicy] failed closed to legacy control"
            )
            if not isinstance(_policy_captured_at, datetime):
                try:
                    _policy_captured_at = (
                        datetime.fromisoformat(prediction_as_of)
                        if prediction_as_of else datetime.utcnow()
                    )
                except (TypeError, ValueError):
                    _policy_captured_at = datetime.utcnow()
            _domestic_cup_policy = build_domestic_cup_control_fallback(
                match_id=int(match_id or 0),
                kickoff_at=kickoff_at,
                captured_at=_policy_captured_at,
                input_scope=_policy_input_scope,
                match_state=_policy_match_state,
                legacy_published_lambda={"home": lam_home, "away": lam_away},
                strength_artifact=(
                    domestic_cup_policy_context.get("strength_artifact") or {}
                ),
                match_state_artifact=(
                    domestic_cup_policy_context.get("match_state_artifact") or {}
                ),
                rollout_authority=(
                    domestic_cup_policy_context.get("rollout_authority") or {}
                ),
                market_model_context=_domestic_cup_market_context,
            ).to_dict()
    poisson_data = _compute_ensemble_markets(
        lam_home, lam_away, var_home, var_away,
        is_cup=_is_cup_match, n_matches=_n_min_matches,
        is_nt=_is_nt_match,
        match_league=match_league,
    )
    _uefa_phase_market_pairs = None
    if _uefa_phase_pairs is not None:
        _uefa_phase_market_pairs = {
            arm: _compute_ensemble_markets(
                pair["home"], pair["away"], var_home, var_away,
                is_cup=_is_cup_match, n_matches=_n_min_matches,
                is_nt=_is_nt_match, match_league=match_league,
            )
            for arm, pair in _uefa_phase_pairs.items()
        }
    if _domestic_cup_policy is not None:
        _published_policy_probabilities = compact_market_probabilities(
            poisson_data,
            market_context=_domestic_cup_market_context,
        ) or {}
        _effective_key = str(
            _domestic_cup_policy.get("effective_arm") or "CONTROL"
        ).casefold()
        _expected_policy_probabilities = dict(
            (_domestic_cup_policy.get("candidate_probabilities") or {}).get(
                _effective_key
            ) or {}
        )
        _probability_keys = ("p1x2", "btts", "over_2_5")
        _publication_mismatch = any(
            _published_policy_probabilities.get(key)
            != _expected_policy_probabilities.get(key)
            for key in _probability_keys
        )
        if _publication_mismatch:
            logger.error(
                "[DomesticCupPolicy] probability boundary mismatch for arm=%s; "
                "forcing legacy CONTROL",
                _domestic_cup_policy.get("effective_arm"),
            )
            _reason_codes = list(_domestic_cup_policy.get("reason_codes") or [])
            _reason_codes.append("DOMESTIC_CUP_POLICY_PROBABILITY_BOUNDARY_MISMATCH")
            _domestic_cup_policy["reason_codes"] = list(dict.fromkeys(_reason_codes))
            if _effective_key != "control":
                _legacy_pair = dict(
                    _domestic_cup_policy.get("legacy_published_lambda") or {}
                )
                lam_home = float(_legacy_pair.get("home", lam_home))
                lam_away = float(_legacy_pair.get("away", lam_away))
                poisson_data = _compute_ensemble_markets(
                    lam_home, lam_away, var_home, var_away,
                    is_cup=_is_cup_match, n_matches=_n_min_matches,
                    is_nt=_is_nt_match, match_league=match_league,
                )
                _published_policy_probabilities = compact_market_probabilities(
                    poisson_data,
                    market_context=_domestic_cup_market_context,
                ) or {}
            _domestic_cup_policy.update({
                "status": "CONTROL_FALLBACK",
                "effective_arm": "CONTROL",
                "assignment": {
                    "strength": False,
                    "match_state": False,
                    "joint": False,
                },
                "published_lambda": {"home": lam_home, "away": lam_away},
                "applied_components": [],
                "production_effect": "NONE",
                "used_for_final_prediction": False,
            })
        _domestic_cup_policy["published_probabilities"] = (
            _published_policy_probabilities
        )
    # Flag sumber λ DC ("league"/"nt") utk gate hilir — market_service pakai
    # "nt" sebagai syarat NT x-confed override (Poisson terkoreksi > LLM di situ).
    if _dc_w > 0 and _dc_lh and _dc_la:
        poisson_data["dc_source"] = home_stats.get("dc_source")
    poisson_data["nt_market_anchored"] = _nt_market_anchored
    poisson_data["knockout_lambda_factor"] = _knockout_factor
    if uefa_phase_policy:
        if _uefa_phase_pairs is not None:
            uefa_phase_policy["control_lambda"] = dict(
                _uefa_phase_pairs["control"]
            )
            uefa_phase_policy["candidate_lambda"] = dict(
                _uefa_phase_pairs["phase"]
            )
        poisson_data["uefa_phase_policy"] = {
            **copy.deepcopy(uefa_phase_policy),
            "pre_phase_lambda": dict(_pre_match_state_lambda),
            "published_lambda": {"home": lam_home, "away": lam_away},
        }
    poisson_data["pre_match_state_lambda"] = _pre_match_state_lambda
    if _domestic_cup_policy is not None:
        poisson_data["domestic_cup_policy"] = _domestic_cup_policy
    poisson_data["dc_guard"] = _dc_guard_trace
    poisson_data["anchor_compression"] = _anchor_comp   # #8 SINGLE_BOOK observasi
    poisson_data["l5_def"] = _l5def                       # L5 defensive xGA momentum (shadow before/after)
    poisson_data["l5_adjusted"] = {"home": home_stats.get("l5_adjusted"),
                                   "away": away_stats.get("l5_adjusted")}   # form adj → disagreement flag (conf only)
    poisson_data["market_lambda_joint"] = _market_lambda_meta   # #5 joint_lambda_1xbet fit + fallback meta
    # Retain the final, already-published mathematical context beside the
    # pre-OffEff stage capture.  The audit evaluator never uses this to infer a
    # missing baseline; it is only a consistency check for newly captured rows.
    _offeff_pit_v1.update({
        "final_lambda_home": lam_home,
        "final_lambda_away": lam_away,
        "var_home": var_home,
        "var_away": var_away,
        "n_matches_for_variance": _n_min_matches,
        "final_p1x2_exact": dict(poisson_data.get("p1x2_exact") or {}),
    })
    poisson_data["offeff_pit_v1"] = _offeff_pit_v1
    league = home_stats.get("league", "Unknown")

    # ── GAP Over/Under Signal (Wheatcroft 2020) ──
    from backend.core.math.gap import (
        compute_gap_score, predict_ou_gap, load_gap_coeffs,
        compute_gap_btts_pressures,
    )
    try:
        _gap = compute_gap_score(home_stats, away_stats)
        if _gap is not None:
            # ── GAP O/U ──
            _bk_r = None
            if market_odds:
                if "totals_lines" in market_odds:
                    for _t in market_odds["totals_lines"]:
                        if abs(float(_t.get("line", 0)) - 2.5) < 0.01:
                            _bk_r = _t.get("implied_over")
                            break
                if _bk_r is None and "totals" in market_odds:
                    _t = market_odds["totals"]
                    if abs(float(_t.get("line", 0)) - 2.5) < 0.01:
                        _bk_r = _t.get("implied_over")
            _gap_ou = predict_ou_gap(_gap["gap_combined"], _bk_r, load_gap_coeffs())
            poisson_data["gap_ou_pct"] = _gap_ou
            poisson_data["gap_scores"] = _gap
            logger.info(
                f"[GAP] shots_h={_gap['shots_home_atk']} def_h={_gap['shots_home_def']} "
                f"shots_a={_gap['shots_away_atk']} def_a={_gap['shots_away_def']} "
                f"corners={_gap['gap_corners']} GAP={_gap['gap_combined']} "
                f"→ P(O2.5)={_gap_ou}%"
            )

            # ── GAP BTTS pressure snapshot ──
            # The old GAP-BTTS probability included bookmaker odds and coefficients
            # fitted from mutable TeamStats.  It is deliberately no longer emitted
            # into production selection.  Only raw non-market pressures are kept
            # for the PIT shadow feature capture performed by prediction_service.
            _pressures = compute_gap_btts_pressures(_gap)
            if _pressures is not None:
                poisson_data["gap_btts_pressures"] = _pressures
                logger.info(
                    f"[GAP-BTTS] home_pressure={_pressures['home_pressure']} "
                    f"away_pressure={_pressures['away_pressure']} "
                    "→ PIT shadow feature ready (production selector untouched)"
                )
    except Exception as _e:
        logger.warning(f"[GAP] skipped: {_e}")

    if _uefa_phase_market_pairs is not None:
        # Internal handoff consumed by the deterministic selector.  It is
        # removed before the public Poisson payload is returned.
        poisson_data["_uefa_phase_raw_markets"] = copy.deepcopy(
            _uefa_phase_market_pairs
        )

    p1x2 = poisson_data["p1x2"]
    logger.info(
        f"[Ensemble] {poisson_data['model_used']} | λ={lam_home}/{lam_away} "
        f"| 1X2={p1x2['home']}%/{p1x2['draw']}%/{p1x2['away']}% "
        f"| BTTS={poisson_data['p_btts']['yes']}%"
    )

    if ou_math_only:
        return {"poisson_data": poisson_data, "home_stats": home_stats, "away_stats": away_stats}
    poisson_data["_ou_upstream_inputs"] = _ou_upstream
    # λ placeholder (rantai xG kosong, tanpa penyelamat DC) → dipakai gate AH
    # `AH_DEFAULT_LAMBDA_EXCLUDED` di market_service.
    poisson_data["lambda_placeholder_default"] = lambda_placeholder_default(home_stats, away_stats)

    # 2. ReAct pipeline: Turn 1 (LLM direction) + Python market selection (no Turn 2 LLM call)
    use_react = True

    def _run_react(turn1_enabled: bool) -> tuple[dict, dict]:
        """Run the one deterministic selector with or without optional LLM input."""
        return _react_predict(
            home_team=home_team,
            away_team=away_team,
            home_stats=home_stats,
            away_stats=away_stats,
            h2h=h2h,
            home_record=home_record,
            away_record=away_record,
            home_streaks=home_streaks,
            away_streaks=away_streaks,
            market_odds=market_odds,
            home_lineup=home_lineup,
            away_lineup=away_lineup,
            poisson_data=poisson_data,
            model=model,
            league=league,
            home_players=home_players,
            away_players=away_players,
            player_module=player_module,
            cup_context=cup_context,
            uefa_phase_policy=uefa_phase_policy,
            home_ah_form=home_ah_form,
            away_ah_form=away_ah_form,
            log_queue=log_queue,
            use_llm_turn1=turn1_enabled,
            match_league=match_league,
            league_ha_ratio=league_ha_ratio,
            home_btts_rate=home_btts_rate,
            away_btts_rate=away_btts_rate,
            ws_features=ws_features,
            vote_shadow=vote_shadow,
            match_id=match_id,
            prediction_as_of=prediction_as_of,
            historical_evidence_strict=historical_evidence_strict,
            llm_budget=_llm_budget,
            shadow_collection_assignment=shadow_collection_assignment,
            paper_trading_assignment=paper_trading_assignment,
            production_canary_assignment=production_canary_assignment,
            v32_shadow_mirror=v32_shadow_mirror,
        )

    def _publish_python_shadow_fallback(status: str, detail: str) -> dict:
        """Publish the same Python selector after an optional enrichment failure."""
        failure = resolve_llm_failure_policy(status, detail)
        if not failure["publish_python_baseline"]:
            return {
                "deferred_provider": {"status": status, "detail": detail, "policy_version": POLICY_VERSION},
                "llm_budget": _llm_budget.snapshot(),
            }
        result, _debug = _run_react(False)
        result.update({
            "ollama_model": model, "home_team": home_team, "away_team": away_team,
            "poisson_probs": poisson_data,
            "react_reasoning": {"turn1": "", "turn2": "python_shadow_fallback"},
            "prediction_mode": "python_shadow_fallback", "prediction_status": failure["prediction_status"],
            "prediction_authority": failure["prediction_authority"], "llm_status": failure["llm_status"],
            "llm_effect": failure["llm_effect"],
            "llm_failure": {"status": status, "detail": detail, "reason_code": failure["reason_code"],
                            "retry_eligible": failure["retry_eligible"], "policy_version": POLICY_VERSION},
            "llm_budget": _llm_budget.snapshot(),
            "llm_runtime": {"status": status, "detail": detail, "policy_version": POLICY_VERSION,
                            "prompt_version": PROMPT_VERSION, "schema_version": SCHEMA_VERSION},
            "turn1_vote": None, "_turn1_vote_future": None,
        })
        _bind_shadow_collection(result, shadow_collection_assignment)
        _bind_paper_trading_experiment(result, paper_trading_assignment)
        _bind_production_canary_fallback(result, production_canary_assignment)
        return result

    if use_react:
      try:
        result, debug = _run_react(use_llm_turn1)
        # Inject poisson probs into 1x2 if new format didn't include them
        if "1x2" in result and result["1x2"].get("home_prob") is None:
            p1x2 = poisson_data.get("p1x2", {})
            result["1x2"]["home_prob"] = round(p1x2.get("home", 0) / 100, 3)
            result["1x2"]["draw_prob"] = round(p1x2.get("draw", 0) / 100, 3)
            result["1x2"]["away_prob"] = round(p1x2.get("away", 0) / 100, 3)
        result.update({
            "ollama_model":    model,
            "home_team":       home_team,
            "away_team":       away_team,
            "poisson_probs":   result.get("poisson_probs") or poisson_data,
            "react_reasoning": {"turn1": debug["turn1"], "turn2": debug.get("turn2", "")},
            "prediction_mode": "python_only" if not use_llm_turn1 else "python_select",
            "llm_budget": _llm_budget.snapshot(),
            # Observabilitas shadow — pemanggil (prediction_service) yang menulis
            # snapshot; None bila vote_shadow off / jalur legacy / sampling gagal total.
            "turn1_vote": debug.get("turn1_vote"),
            "_turn1_vote_future": debug.get("turn1_vote_future"),
            "llm_runtime": debug.get("turn1_runtime"),
        })
        if production_canary_assignment is not None:
            from backend.core.production_early_canary import production_canary_runtime_summary
            _production_diag = result.get("production_canary") or {}
            _context_assessment = result.get("llm_1x2_context_assessment") or {}
            _canary_status = str(_production_diag.get("status") or "CONTROL_PYTHON_ONLY")
            result["prediction_mode"] = (
                "production_canary" if _canary_status == "CANARY_APPLIED"
                else "production_control" if _canary_status == "CONTROL_PYTHON_ONLY"
                else "python_canary_fallback"
            )
            # Keep probability authority/mode separate from the later Best Bet
            # selector.  A Canary evidence fallback can still be followed by
            # a valid DeepSeek Best Bet selection call.
            result["probability_mode"] = result["prediction_mode"]
            result["llm_status"] = (
                "AVAILABLE" if _canary_status == "CANARY_APPLIED"
                else "NOT_ASSIGNED" if _canary_status == "CONTROL_PYTHON_ONLY"
                else "UNAVAILABLE"
            )
            result["llm_runtime"] = (
                _context_assessment.get("provider_runtime")
                or debug.get("turn1_runtime")
            )
            _canary_summary = production_canary_runtime_summary(
                assignment=production_canary_assignment,
                diagnostic=_production_diag,
                context_assessment=_context_assessment,
                budget_snapshot=result["llm_budget"],
                legacy_probe=debug.get("legacy_probe") or "skipped",
                legacy_probe_reason=debug.get("legacy_probe_reason"),
            )
            result["llm_canary_summary"] = _canary_summary
            logger.info(
                "[LLM-Canary] assignment=%s treatment_id=%s signal_status=%s "
                "provider_status=%s mutation_applied=%s delta=%s fallback_reason=%s "
                "legacy_probe=%s llm_critical_latency_ms=%s llm_research_latency_ms=%s "
                "window_ms=%s preprocessing_ms=%s provider_time_available_ms=%s "
                "temporal_status=%s treatment_eligible=%s treatment_exposure=%s "
                "exposure_reason=%s deadline_lateness_ms=%s",
                _canary_summary["assignment"], _canary_summary["treatment_id"],
                _canary_summary["signal_status"], _canary_summary["provider_status"],
                str(_canary_summary["mutation_applied"]).lower(), _canary_summary["delta"],
                _canary_summary["fallback_reason"], _canary_summary["legacy_probe"],
                _canary_summary["llm_critical_latency_ms"], _canary_summary["llm_research_latency_ms"],
                _canary_summary["total_prediction_window_ms"], _canary_summary["preprocessing_duration_ms"],
                _canary_summary["provider_time_available_ms"], _canary_summary["temporal_status"],
                _canary_summary["treatment_eligible"], _canary_summary["treatment_exposure"],
                _canary_summary["exposure_reason"], _canary_summary["deadline_lateness_ms"],
            )
        # Keep lifecycle status separate from enrichment status.  A successful
        # shadow call still has no authority over Python economics.
        result.setdefault("prediction_status", "PUBLISHED")
        result.setdefault("prediction_authority", "PYTHON")
        result.setdefault("llm_status", "AVAILABLE" if use_llm_turn1 else "DISABLED")
        result.setdefault("llm_effect", "NONE")
        _bind_shadow_collection(result, shadow_collection_assignment)
        _bind_paper_trading_experiment(result, paper_trading_assignment)
        _bind_production_canary_fallback(result, production_canary_assignment)
        best = result.get("best_bet") or {}
        logger.info(
            f"[ReAct] ✓ Pipeline complete | best_bet={best.get('market') or '—'} {best.get('selection') or ''} "
            f"conf={best.get('confidence') or '—'}"
        )
        return result
      except LLMDeferredError as e:
        logger.warning("[ReAct] canonical DeepSeek deferred: %s (%s)", e.status, e.detail)
        return _publish_python_shadow_fallback(e.status, e.detail)
      except (OllamaReActError, ollama.ResponseError, Exception) as e:
        # Do not let a legacy/single-shot escape hatch turn a shadow provider
        # fault into a baseline outage.  It remains source-compatible below for
        # explicitly future LLM-required mode only.
        logger.warning("[ReAct] failed: %s — publishing Python shadow fallback", e)
        return _publish_python_shadow_fallback("PROVIDER_FAILED", str(e))

    # 3. Single-shot
    prompt = _build_prompt(
        home_team, away_team,
        home_stats, away_stats,
        h2h,
        home_record, away_record,
        home_streaks, away_streaks,
        market_odds,
        poisson_data,
        home_lineup,
        away_lineup,
        home_players,
        away_players,
        player_module=player_module,
        ws_features=ws_features,
        match_league=match_league,
    )

    # Qwen3: think=False skip think block, JSON output ~1000-1200 token cukup
    attempt_configs = [
        {"temperature": 0.4, "top_p": 0.90, "num_predict": 1600, "num_ctx": 3072},
        {"temperature": 0.3, "top_p": 0.90, "num_predict": 2000, "num_ctx": 3072},
    ]

    raw_content = ""
    last_error: Exception | None = None

    for attempt, opts in enumerate(attempt_configs, start=1):
        try:
            logger.info(f"[Single-shot] attempt {attempt}/{len(attempt_configs)} — temp={opts['temperature']} num_predict={opts['num_predict']}")
            if log_queue:
                log_queue.put(f"\\n[Single-shot attempt {attempt}] Menganalisis...\\n")
            def _single_shot_call() -> str:
                streamed = ""
                for _tok in chat_stream(
                    model=model,
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user",   "content": prompt},
                    ],
                    options=opts,
                    think=False,
                    json_schema=_SINGLE_SHOT_SCHEMA,
                    # Single-shot fallback menghasilkan SELURUH prediksi saat ReAct gagal
                    # → jalur keputusan, bukan naratif. Ikut dapat reasoning.
                    allow_thinking=True,
                ):
                    streamed += _tok
                    if log_queue:
                        log_queue.put(_tok.replace("\n", "\\n"))
                return streamed

            raw_content, _single_runtime = execute_canonical(
                _single_shot_call,
                budget=llm_budget,
                purpose="single_shot_fallback",
                priority="P0",
                logical_id=f"single_shot_fallback:{attempt}",
            )

            # Cek apakah kosong sebelum parse (think block habiskan semua token)
            stripped_check = re.sub(r"<think>.*?</think>", "", raw_content, flags=re.DOTALL).strip()
            if not stripped_check:
                logger.warning(f"[Fallback] Attempt {attempt}: model returned empty content after stripping think block — retrying")
                last_error = ValueError("Model returned empty content (think block only)")
                continue

            result = _parse_and_validate(raw_content, home_team=home_team, away_team=away_team)

            # ── Fix 3: Cap 1X2 confidence when λ gap > 1.5 ──
            _lam_h_ss = poisson_data.get("lambda_home", 0)
            _lam_a_ss = poisson_data.get("lambda_away", 0)
            if abs(_lam_h_ss - _lam_a_ss) > 1.5:
                _1x2_ss = result.get("1x2", {})
                _rc_ss = _1x2_ss.get("confidence", 0) or 0
                if _rc_ss > 0.70:
                    _1x2_ss["confidence"] = 0.70
                    logger.warning(f"[Fallback/AutoFix] 1X2 confidence capped at 0.70 (λ gap={abs(_lam_h_ss - _lam_a_ss):.2f})")

            # ── Override O/U, AH, EU dengan Python selection (sama seperti ReAct path) ──
            # Single-shot LLM memilih line dari prompt (bisa quarter/integer) → phantom edge.
            # Python selection menerapkan semua fixes (valid .5 lines, per-league baseline, dll).
            try:
                def _calc_mom_ss(stats):
                    xg_l5 = stats.get("xg_last5"); xg_pm = stats.get("xg_per_match")
                    xga_l5 = stats.get("xga_last5"); xga_pm = stats.get("xga_per_match")
                    off = (
                        round((xg_l5 - xg_pm) / xg_pm * 100, 1)
                        if xg_l5 is not None and xg_pm is not None and xg_pm > 0
                        else None
                    )
                    def_ = (
                        round((xga_pm - xga_l5) / xga_pm * 100, 1)
                        if xga_l5 is not None and xga_pm is not None and xga_pm > 0
                        else None
                    )
                    return off, def_
                _ss_h_off, _ss_h_def = _calc_mom_ss(home_stats)
                _ss_a_off, _ss_a_def = _calc_mom_ss(away_stats)
                _ss_h_xga = float(_first_not_none(
                    home_stats.get("xga_home_pm"),
                    home_stats.get("xga_per_match"),
                    0,
                ))
                _ss_a_xga = float(_first_not_none(
                    away_stats.get("xga_away_pm"),
                    away_stats.get("xga_per_match"),
                    0,
                ))
                _ss_h_overall = (home_record.get("overall") or {}) if home_record else {}
                _ss_a_overall = (away_record.get("overall") or {}) if away_record else {}
                _ss_n_home = (
                    (_ss_h_overall.get("wins", 0) or 0)
                    + (_ss_h_overall.get("draws", 0) or 0)
                    + (_ss_h_overall.get("losses", 0) or 0)
                ) if home_record else None
                if not _ss_n_home:
                    _ss_n_home = home_stats.get("matches_played") or None
                _ss_n_away = (
                    (_ss_a_overall.get("wins", 0) or 0)
                    + (_ss_a_overall.get("draws", 0) or 0)
                    + (_ss_a_overall.get("losses", 0) or 0)
                ) if away_record else None
                if not _ss_n_away:
                    _ss_n_away = away_stats.get("matches_played") or None
                # NT: use aggregate matches_played if larger than record count
                if match_league and match_league in _NT_COMPETITIONS:
                    _mp_h_ss = home_stats.get("matches_played") or 0
                    _mp_a_ss = away_stats.get("matches_played") or 0
                    if _mp_h_ss > (_ss_n_home or 0):
                        _ss_n_home = _mp_h_ss
                    if _mp_a_ss > (_ss_n_away or 0):
                        _ss_n_away = _mp_a_ss
                # A single-shot response is an observational fallback only.
                # Never feed its direction into the published selector: unlike
                # the bounded Case-1 path it has no separately authorized
                # treatment/policy gate.
                _ss_1x2 = ""
                _ss_py = _python_select_markets(
                    poisson_data=poisson_data,
                    market_odds=market_odds,
                    h2h=h2h,
                    turn1_verdict="",
                    home_team=home_team,
                    away_team=away_team,
                    turn1_1x2=_ss_1x2,
                    turn1_ou="",
                    turn1_ou_conv="",
                    turn1_ah_side="",
                    # Jalur single-shot: arah 1x2 datang dari JSON single-shot,
                    # BUKAN Turn 1 ReAct — dan tak ada conviction sama sekali.
                    # Harus terbedakan dari `off` (tak ada arah LLM) maupun dari
                    # arm ReAct mana pun saat mengaudit korpus.
                    turn1_arm="single_shot",
                    turn1_conv_src="none",
                    home_off_mom=_ss_h_off,
                    home_def_mom=_ss_h_def,
                    away_off_mom=_ss_a_off,
                    away_def_mom=_ss_a_def,
                    home_xga_pm=_ss_h_xga,
                    away_xga_pm=_ss_a_xga,
                    home_streaks=home_streaks,
                    away_streaks=away_streaks,
                    cup_context=cup_context,
                    uefa_phase_policy=uefa_phase_policy,
                    match_league=match_league,
                    home_lineup=home_lineup,
                    away_lineup=away_lineup,
                    home_ah_form=home_ah_form,
                    away_ah_form=away_ah_form,
                    n_home_matches=_ss_n_home,
                    n_away_matches=_ss_n_away,
                    home_form=home_stats.get("form"),
                    away_form=away_stats.get("form"),
                    home_avg_shots=home_stats.get("avg_shots"),
                    away_avg_shots=away_stats.get("avg_shots"),
                    league_ha_ratio=league_ha_ratio,
                    home_btts_rate=home_btts_rate,
                    away_btts_rate=away_btts_rate,
                    # SC composite features (SPT→BTTS, CAI/TCI→AH)
                    home_sc_features=home_stats.get("sc_features"),
                    away_sc_features=away_stats.get("sc_features"),
                    home_aerial_def=home_stats.get("sc_aerial_duels_won_pct"),
                    away_aerial_def=away_stats.get("sc_aerial_duels_won_pct"),
                    # DCI inputs
                    home_ppda=home_stats.get("ppda"),
                    away_ppda=away_stats.get("ppda"),
                    home_xg_home_pm=home_stats.get("xg_home_pm"),
                    away_xg_away_pm=away_stats.get("xg_away_pm"),
                    home_gf_home_pm=home_stats.get("gf_home_pm") or home_stats.get("avg_goals_for"),
                    away_gf_away_pm=away_stats.get("gf_away_pm") or away_stats.get("avg_goals_for"),
                    home_position=home_stats.get("standing_position"),
                    away_position=away_stats.get("standing_position"),
                )
                # Publish one complete deterministic contract rather than
                # splicing Python markets into an LLM 1X2 result.  The raw
                # single-shot response remains provider telemetry only.
                result = _ss_py
                logger.info("[Single-shot] Python market selection applied to all markets (LLM response shadow-only)")
            except Exception as _ss_py_err:
                logger.warning(f"[Single-shot] Python selection failed (non-critical): {_ss_py_err}")

            result["ollama_model"]    = model
            result["home_team"]       = home_team
            result["away_team"]       = away_team
            result["poisson_probs"]   = poisson_data
            result["prediction_mode"] = "single_shot"
            return result

        except LLMDeferredError as e:
            # A global deadline/cap must never be bypassed by the legacy fallback.
            return {"deferred_provider": {
                "status": e.status, "detail": e.detail, "policy_version": POLICY_VERSION,
            }}
        except ollama.ResponseError as e:
            logger.error(f"[Fallback] Ollama API error (attempt {attempt}): {e}")
            return {"error": f"Ollama error: {e}"}
        except json.JSONDecodeError as e:
            logger.warning(f"[Fallback] Attempt {attempt}: JSON parse failed — {e} | Raw[:200]: {raw_content[:200]}")
            last_error = e
            continue
        except Exception as e:
            logger.error(f"[Fallback] Unexpected error calling Ollama (attempt {attempt}): {e}")
            last_error = e
            continue

    # Semua attempt gagal
    logger.error(f"[Fallback] All {len(attempt_configs)} attempts failed. Last error: {last_error}")
    if isinstance(last_error, json.JSONDecodeError):
        return {"error": "Model returned invalid JSON after retry"}
    return {"error": f"Prediction failed after retry: {last_error}"}


def check_ollama_connection(model: str = DEFAULT_MODEL) -> dict:
    if _LLM_PROVIDER == "openai":
        return {
            "connected": True,
            "provider": "openai",
            "requested_model": model,
            "model_available": True,
        }
    try:
        models = _ollama_client.list()
        available = [m["name"] for m in models.get("models", [])]
        model_available = any(model in m for m in available)
        return {
            "connected": True,
            "available_models": available,
            "requested_model": model,
            "model_available": model_available,
        }
    except Exception as e:
        return {"connected": False, "error": str(e)}
