"""Runtime policy for decision-grade LLM calls.

This module is deliberately the seam between provider transport and prediction
logic.  Callers receive a small, explicit contract: a valid decision or a
deferred provider state.  They do not need to know retry, concurrency, or
circuit-breaker details.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextvars import copy_context
from dataclasses import dataclass
from typing import Any, Callable, TypeVar
from backend.core.prediction_llm_budget import (
    LLMBudgetError, PredictionLLMBudget, provider_attempt_context,
)
from backend.core.llm_provider import get_last_response_metadata, get_last_request_metadata, restore_call_metadata


T = TypeVar("T")
logger = logging.getLogger(__name__)


class LLMDeferredError(RuntimeError):
    """The decision call was not safely available before its runtime deadline."""

    def __init__(self, status: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


class LLMContractError(ValueError):
    """Provider returned syntactically valid data that violates our business schema."""


PROMPT_VERSION = os.getenv("LLM_PROMPT_VERSION", "turn1_v2")
SCHEMA_VERSION = os.getenv("LLM_SCHEMA_VERSION", "turn1_contract_v1")
POLICY_VERSION = os.getenv("LLM_POLICY_VERSION", "deepseek_runtime_v1")

# Python remains the authoritative prediction engine in Cases 1--7.  A future
# decision-grade LLM mode must opt in explicitly; merely enabling a provider,
# selecting a treatment, or changing a deployment scope must never make an LLM
# outage an availability dependency.
_REQUIRED_FOR_PREDICTION_ENV = "LLM_REQUIRED_FOR_PREDICTION"
_FAILURE_STATUS_ALIASES = {
    "LLM_GLOBAL_BUDGET_EXHAUSTED": "BUDGET_EXHAUSTED",
    "LLM_DEADLINE_EXCEEDED": "DEADLINE_EXCEEDED",
    "LLM_PREDICTION_DEADLINE_EXCEEDED": "DEADLINE_EXCEEDED",
    "LLM_RETRY_ABORTED_DEADLINE": "DEADLINE_EXCEEDED",
    "LLM_REQUEST_SUPERSEDED": "SUPERSEDED",
    "PROVIDER_RETRY_EXHAUSTED": "UNAVAILABLE",
    "PROVIDER_FAILED": "UNAVAILABLE",
    "QUEUE_TIMEOUT": "UNAVAILABLE",
}

_MAX_INFLIGHT = max(1, int(os.getenv("DEEPSEEK_MAX_INFLIGHT", "8")))
_QUEUE_TIMEOUT_S = max(1.0, float(os.getenv("DEEPSEEK_QUEUE_TIMEOUT_S", "60")))
_MAX_ATTEMPTS = max(1, int(os.getenv("DEEPSEEK_MAX_ATTEMPTS", "3")))
_BASE_BACKOFF_S = max(0.0, float(os.getenv("DEEPSEEK_RETRY_BASE_S", "2")))
_FAIL_THRESHOLD = max(1, int(os.getenv("DEEPSEEK_CIRCUIT_FAILURES", "5")))
_FAIL_WINDOW_S = max(1.0, float(os.getenv("DEEPSEEK_CIRCUIT_WINDOW_S", "60")))
_OPEN_S = max(1.0, float(os.getenv("DEEPSEEK_CIRCUIT_OPEN_S", "120")))

_semaphore = threading.BoundedSemaphore(_MAX_INFLIGHT)
_provider_workers = ThreadPoolExecutor(max_workers=_MAX_INFLIGHT, thread_name_prefix="llm-deadline")
_state_lock = threading.Lock()
_failure_times: list[float] = []
_open_until = 0.0
_half_open_inflight = False


def input_fingerprint(messages: list[dict[str, Any]]) -> str:
    """Stable audit hash; raw prompt stays out of operational telemetry."""
    payload = json.dumps(messages, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_retryable(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(token in text for token in (
        "429", "rate limit", "timeout", "timed out", "connection", "connect",
        "temporar", "502", "503", "504", "server error",
    ))


def _circuit_status(now: float) -> str:
    global _open_until, _half_open_inflight
    with _state_lock:
        if _half_open_inflight:
            return "OPEN"
        if _open_until > now:
            return "OPEN"
        if _open_until:
            _open_until = 0.0
            _half_open_inflight = True
            return "HALF_OPEN"
        return "CLOSED"


def _passive_circuit_status(now: float) -> str:
    """Non-critical probes may observe an open breaker but never recover it."""
    with _state_lock:
        return "OPEN" if _half_open_inflight or _open_until > now else "CLOSED"


def _record_success() -> None:
    global _failure_times, _half_open_inflight
    with _state_lock:
        _failure_times = []
        _half_open_inflight = False


def _record_failure(now: float) -> None:
    global _failure_times, _open_until, _half_open_inflight
    with _state_lock:
        _half_open_inflight = False
        _failure_times = [t for t in _failure_times if now - t <= _FAIL_WINDOW_S]
        _failure_times.append(now)
        if len(_failure_times) >= _FAIL_THRESHOLD:
            _open_until = now + _OPEN_S


def _release_half_open_without_call() -> None:
    global _half_open_inflight
    with _state_lock:
        _half_open_inflight = False


def runtime_health() -> dict[str, Any]:
    now = time.monotonic()
    with _state_lock:
        failures = [t for t in _failure_times if now - t <= _FAIL_WINDOW_S]
        open_remaining = max(0.0, _open_until - now)
    return {
        "policy_version": POLICY_VERSION,
        "prompt_version": PROMPT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "max_inflight": _MAX_INFLIGHT,
        "circuit": "OPEN" if open_remaining else "CLOSED",
        "circuit_open_remaining_s": round(open_remaining, 1),
        "recent_failures": len(failures),
    }


def llm_required_for_prediction(*, env: dict[str, str] | None = None) -> bool:
    """Whether an explicitly future, non-shadow mode may require an LLM.

    This setting is deliberately read at decision time so tests and controlled
    deployments can opt in without import-time ambiguity.  The default is
    false and none of the current Case 1--7 states set it implicitly.
    """
    env = env or os.environ
    return str(env.get(_REQUIRED_FOR_PREDICTION_ENV, "false")).lower() in {"1", "true", "yes"}


def resolve_llm_failure_policy(
    status: str | None,
    detail: str | None = None,
    *,
    required_for_prediction: bool | None = None,
) -> dict[str, Any]:
    """Canonical availability contract after an LLM failure.

    In the current shadow/research architecture a provider failure is an
    enrichment failure, not a prediction failure.  The raw failure remains
    auditable while the final result is explicitly Python-authoritative.
    """
    required = llm_required_for_prediction() if required_for_prediction is None else bool(required_for_prediction)
    raw_status = str(status or "UNAVAILABLE")
    llm_status = _FAILURE_STATUS_ALIASES.get(raw_status, raw_status)
    if required:
        return {
            "publish_python_baseline": False,
            "llm_status": llm_status,
            "retry_eligible": raw_status in {"PROVIDER_RETRY_EXHAUSTED", "QUEUE_TIMEOUT"},
            "prediction_status": "DEFERRED_PROVIDER",
            "reason_code": raw_status,
            "detail": detail,
        }
    return {
        "publish_python_baseline": True,
        "llm_status": llm_status,
        "retry_eligible": raw_status in {"PROVIDER_RETRY_EXHAUSTED", "QUEUE_TIMEOUT"},
        "prediction_status": "PUBLISHED",
        "prediction_authority": "PYTHON",
        "llm_effect": "NONE",
        "reason_code": raw_status,
        "detail": detail,
    }


def execute_canonical(
    call: Callable[[], T], *, critical: bool = True,
    budget: PredictionLLMBudget | None = None,
    purpose: str = "canonical_reasoning", priority: str = "P0", logical_id: str | None = None,
    observability_metadata: dict[str, Any] | None = None,
) -> tuple[T, dict[str, Any]]:
    """Run a provider call under shared concurrency; only canonical calls trip circuit."""
    started = time.monotonic()
    logical_id = logical_id or f"{purpose}:{id(call)}"
    # Database observability uses logical_call_id as a global unique key.  The
    # caller-facing names (for example ``canonical_turn1``) repeat per
    # prediction, so namespace them by the lifecycle id before admission and
    # persistence; otherwise only the first prediction would retain its
    # logical aggregate.
    if budget is not None:
        logical_id = f"{budget.prediction_id}:{logical_id}"
    if budget is not None:
        try:
            if budget.admit_logical(purpose=purpose, priority=priority, logical_id=logical_id,
                                    metadata=observability_metadata):
                raise LLMDeferredError("LLM_REQUEST_SUPERSEDED", "logical LLM request already completed")
        except LLMBudgetError as exc:
            raise LLMDeferredError(exc.status, exc.detail) from exc
    circuit = _circuit_status(started) if critical else _passive_circuit_status(started)
    if circuit == "OPEN":
        raise LLMDeferredError("CIRCUIT_OPEN", "DeepSeek circuit breaker is open")
    queue_timeout = _QUEUE_TIMEOUT_S
    if budget is not None:
        queue_timeout = min(queue_timeout, max(0.0, (budget.deadline_for(logical_id) - budget._now()).total_seconds()))
    if not _semaphore.acquire(timeout=queue_timeout):
        _release_half_open_without_call()
        if budget is not None and budget._now() >= budget.deadline_for(logical_id):
            status = budget.expire_call(logical_id)
            raise LLMDeferredError(status, 'Deadline reached waiting for provider capacity')
        if budget is not None and budget._now() >= budget.absolute_deadline:
            budget.cancel("LLM_DEADLINE_EXCEEDED")
            raise LLMDeferredError("LLM_DEADLINE_EXCEEDED", "Deadline reached waiting for provider capacity")
        raise LLMDeferredError("QUEUE_TIMEOUT", "DeepSeek concurrency queue timed out")
    release_slot = True
    try:
        last_error: Exception | None = None
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            attempt_started = time.monotonic()
            provider_response_metadata: dict[str, Any] | None = None
            try:
                if budget is not None:
                    budget.reserve_provider_attempt(logical_id=logical_id)
                with provider_attempt_context(budget, logical_id):
                    restore_call_metadata(None, None)
                    if budget is None:
                        value = call()
                    else:
                        # A late transport retains its physical slot until it
                        # exits, but cannot hold the sequential prediction queue.
                        def invoke():
                            try:
                                return call(), None, get_last_response_metadata(), get_last_request_metadata()
                            except BaseException as error:
                                return None, error, get_last_response_metadata(), get_last_request_metadata()
                        future = _provider_workers.submit(copy_context().run, invoke)
                        remaining = max(0.0, (budget.deadline_for(logical_id) - budget._now()).total_seconds())
                        try:
                            value, provider_error, response_meta, request_meta = future.result(timeout=remaining)
                        except FutureTimeout:
                            release_slot = False
                            deadline_status = budget.expire_call(logical_id)
                            slot = _semaphore
                            def finish_late(completed):
                                try:
                                    _, error, metadata, _ = completed.result()
                                    # The immutable prediction audit ends at its
                                    # deadline. Retain later transport usage in
                                    # operational telemetry without publishing
                                    # the response or rewriting that audit.
                                    facts = {key: metadata.get(key) for key in (
                                        "requested_model", "response_model", "prompt_tokens",
                                        "completion_tokens", "reasoning_tokens", "cache_hit_tokens",
                                    )}
                                    logger.info("[LLM-LateCompletion] logical_id=%s status=%s late_by_ms=%s usage=%s production_effect=NONE",
                                                logical_id, type(error).__name__ if error else "RESPONSE_DISCARDED",
                                                budget.response_lateness_ms(), facts)
                                finally:
                                    slot.release()
                            future.add_done_callback(finish_late)
                            raise LLMBudgetError(deadline_status)
                        restore_call_metadata(response_meta, request_meta)
                        if provider_error is not None:
                            raise provider_error
                # Capture the immutable physical-response facts before deciding
                # whether the response is still eligible to affect a prediction.
                # A response can be late/cancelled yet still incur real tokens,
                # latency, and cost that Case 6 must retain.
                provider_response_metadata = get_last_response_metadata()
                if budget is not None:
                    # A provider cannot always cancel an already in-flight HTTP
                    # request.  Do not let its late response revive a cancelled,
                    # superseded, or deadline-expired prediction.
                    budget.assert_response_usable(logical_id=logical_id)
                    budget.complete(
                        logical_id=logical_id, success=True,
                        latency_ms=round((time.monotonic() - attempt_started) * 1000),
                        provider_metadata=provider_response_metadata,
                    )
                if critical:
                    _record_success()
                return value, {
                    "status": "VALID",
                    "attempt": attempt,
                    "latency_ms": round((time.monotonic() - started) * 1000),
                    "policy_version": POLICY_VERSION,
                }
            except LLMContractError:
                # Provider is reachable; schema violation must defer the decision
                # but must not leave a half-open transport breaker stuck forever.
                if critical:
                    _record_success()
                if budget is not None:
                    budget.complete(logical_id=logical_id, success=False, latency_ms=round((time.monotonic() - attempt_started) * 1000), error_status="SCHEMA_INVALID")
                raise
            except LLMBudgetError as exc:
                if critical:
                    _release_half_open_without_call()
                if budget is not None:
                    if provider_response_metadata:
                        provider_response_metadata = dict(provider_response_metadata)
                        if exc.status == "LLM_DEADLINE_EXCEEDED":
                            provider_response_metadata.update({
                                "late_response": True,
                                "late_by_ms": budget.response_lateness_ms(),
                            })
                    budget.complete(
                        logical_id=logical_id, success=False,
                        latency_ms=round((time.monotonic() - attempt_started) * 1000),
                        error_status=exc.status,
                        provider_metadata=provider_response_metadata,
                    )
                raise LLMDeferredError(exc.status, exc.detail) from exc
            except Exception as exc:
                last_error = exc
                if not _is_retryable(exc) or attempt == _MAX_ATTEMPTS:
                    if critical:
                        _record_failure(time.monotonic())
                    status = "PROVIDER_RETRY_EXHAUSTED" if _is_retryable(exc) else "PROVIDER_FAILED"
                    if budget is not None:
                        budget.complete(logical_id=logical_id, success=False, latency_ms=round((time.monotonic() - attempt_started) * 1000), error_status=status)
                    raise LLMDeferredError(status, str(exc)) from exc
                ceiling = _BASE_BACKOFF_S * (2 ** (attempt - 1))
                backoff = random.uniform(0.0, ceiling)
                if budget is not None:
                    try:
                        budget.check_backoff(logical_id=logical_id, backoff_s=backoff)
                    except LLMBudgetError as budget_exc:
                        budget.complete(logical_id=logical_id, success=False, latency_ms=round((time.monotonic() - attempt_started) * 1000), error_status=budget_exc.status)
                        raise LLMDeferredError(budget_exc.status, budget_exc.detail) from budget_exc
                time.sleep(backoff)
        raise LLMDeferredError("PROVIDER_RETRY_EXHAUSTED", str(last_error or "unknown provider failure"))
    finally:
        if release_slot:
            _semaphore.release()


_TURN1_ENUMS = {
    "overall_assessment": {"Home advantage", "Close match", "Away likely"},
    "pick_1x2": {"Home", "Draw", "Away"},
    "conviction_1x2": {"strong", "moderate", "lean"},
    "ah_side": {"Home", "Away"},
    "conviction_ah": {"strong", "moderate", "lean"},
    "ou_lean": {"Over", "Under"},
    "conviction_ou": {"strong", "moderate", "lean"},
}


def validate_turn1_payload(payload: Any) -> dict[str, str]:
    """Strictly validate the business contract irrespective of provider JSON mode."""
    if not isinstance(payload, dict):
        raise LLMContractError("Turn 1 payload must be a JSON object")
    expected = {"analysis", *_TURN1_ENUMS}
    if set(payload) != expected:
        raise LLMContractError("Turn 1 payload fields do not match the production schema")
    analysis = payload.get("analysis")
    if not isinstance(analysis, str) or not analysis.strip() or len(analysis) > 8000:
        raise LLMContractError("Turn 1 analysis is empty or exceeds the production limit")
    validated: dict[str, str] = {"analysis": analysis.strip()}
    for field, allowed in _TURN1_ENUMS.items():
        value = payload.get(field)
        if value not in allowed:
            raise LLMContractError(f"Turn 1 field {field!r} is invalid")
        validated[field] = value
    return validated
