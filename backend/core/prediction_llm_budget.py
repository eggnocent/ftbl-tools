"""One atomic DeepSeek budget for an entire prediction lifecycle.

The module is the only seam that admits logical calls and provider attempts.
It intentionally has no market dependency: exhausted/deadline/cancelled states
are observable failures, never instructions to change Python economics.
"""
from __future__ import annotations

import os
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo
from backend.core.llm_observability import PricingRegistry, normalize_error, normalize_purpose


PRIORITY = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


class LLMBudgetError(RuntimeError):
    def __init__(self, status: str, detail: str = ""):
        super().__init__(detail or status)
        self.status = status
        self.detail = detail or status


@dataclass(frozen=True)
class PredictionLLMBudgetConfig:
    max_total_calls: int = max(1, int(os.getenv("LLM_PREDICTION_MAX_PROVIDER_ATTEMPTS", "6")))
    max_logical_calls: int = max(1, int(os.getenv("LLM_PREDICTION_MAX_LOGICAL_CALLS", "4")))
    max_provider_attempts_per_logical: int = max(1, int(os.getenv("LLM_PREDICTION_MAX_ATTEMPTS_PER_LOGICAL", "2")))
    max_window_s: float = max(1.0, float(os.getenv("LLM_PREDICTION_MAX_WINDOW_S", "90")))
    kickoff_safety_margin_s: float = max(0.0, float(os.getenv("LLM_KICKOFF_SAFETY_MARGIN_S", "180")))
    estimated_request_s: float = max(0.0, float(os.getenv("LLM_ESTIMATED_REQUEST_S", "15")))
    # A request that cannot retain this much wall-clock headroom is not
    # admissible.  Keep the default aligned with the existing request estimate;
    # it changes only provider eligibility, never Python probabilities.
    minimum_provider_budget_s: float = max(
        0.0,
        float(os.getenv("LLM_MIN_ADMISSIBLE_PROVIDER_BUDGET_S", os.getenv("LLM_ESTIMATED_REQUEST_S", "15"))),
    )
    canonical_reserved_slots: int = max(0, int(os.getenv("LLM_CANONICAL_RESERVED_SLOTS", "1")))
    # Observability-only: never denies, cancels, or otherwise changes a call.
    soft_cost_limit_usd: float | None = (float(os.getenv("LLM_COST_SOFT_LIMIT_USD")) if os.getenv("LLM_COST_SOFT_LIMIT_USD") else None)


# Panggilan yang layak memakai SELURUH window — tidak dipotong reserve
# final-selection. Dulu hanya `deepseek_best_bet_selection` (ranker best-bet).
# Canary `1x2_context` ikut dimasukkan (2026-09-20) karena ia sinyal ARAH P0 yang
# LEBIH bernilai dari ranking best-bet, tapi sempat terjepit reserve 30s: dengan
# window 90s dan preprocessing 13s, tersisa 47s — persis sepanjang latency
# DeepSeek — sehingga ia mati 1ms di batas dan tak pernah menghasilkan mutasi
# (ATTEMPTED_NO_MUTATION). Trade-off-nya disengaja: kedua call kini boleh habis
# sampai `absolute_deadline`, jadi bila canary lambat, selektor best-bet terdesak
# ke sisa window dan gagalnya berujung NO_BET (fail-closed) — bukan hilangnya
# sinyal arah. Kedua bentuk disertakan: `1x2_context_assessment` adalah purpose
# MENTAH yang dikirim `_candidate_shadow_assessment`, `1x2_context` bentuk
# normalnya (`normalize_purpose`).
_FINAL_SELECTION_PURPOSES = frozenset({
    "deepseek_best_bet_selection",
    "1x2_context",
    "1x2_context_assessment",
})


@dataclass
class PredictionLLMBudget:
    prediction_id: str
    match_id: int | None
    created_at: datetime
    absolute_deadline: datetime
    config: PredictionLLMBudgetConfig
    prediction_requested_at: datetime | None = None
    prediction_started_at: datetime | None = None
    kickoff_at: datetime | None = None
    prematch_execution_deadline: datetime | None = None
    llm_wallclock_deadline: datetime | None = None
    temporal_status: str = "ELIGIBLE"
    deadline_lateness_ms: int = 0
    temporal_gate_bypassed: bool = False
    budget_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = "ACTIVE"
    calls_started: int = 0
    calls_completed: int = 0
    calls_failed: int = 0
    logical_calls_started: int = 0
    logical_calls_completed: int = 0
    logical_calls_failed: int = 0
    retry_count: int = 0
    budget_exhausted_count: int = 0
    deadline_aborted_count: int = 0
    skipped_experiment_count: int = 0
    cumulative_latency_ms: int = 0
    final_selection_reserve_s: float = 0.0
    attempts_by_purpose: dict[str, int] = field(default_factory=dict)
    logical_by_purpose: dict[str, int] = field(default_factory=dict)
    error_breakdown: dict[str, int] = field(default_factory=dict)
    attempt_events: list[dict[str, Any]] = field(default_factory=list)
    logical_events: list[dict[str, Any]] = field(default_factory=list)
    cost_soft_limit_exceeded: bool = False
    _logical: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def _terminal_status(status: str) -> str:
        return status if status in {
            "KICKOFF_DEADLINE_EXPIRED", "INSUFFICIENT_REMAINING_BUDGET",
            "PROVIDER_FAILURE", "EVIDENCE_INSUFFICIENT", "POLICY_SKIPPED",
            "CONTROL_NOT_CALLED",
        } or status.startswith("LLM_") else "LLM_REQUEST_CANCELLED"

    def _refresh_temporal_state_locked(self, now: datetime) -> None:
        if self.prematch_execution_deadline is None:
            return
        if now >= self.prematch_execution_deadline:
            self.temporal_status = "KICKOFF_DEADLINE_EXPIRED"
            self.deadline_lateness_ms = max(
                0, round((now - self.prematch_execution_deadline).total_seconds() * 1000),
            )
            if self.status == "ACTIVE":
                self.status = "KICKOFF_DEADLINE_EXPIRED"

    def current_temporal_status(self) -> str:
        with self._lock:
            self._refresh_temporal_state_locked(self._now())
            return self.temporal_status

    def _deny(self, status: str, *, experimental: bool = False) -> None:
        self.error_breakdown[status] = self.error_breakdown.get(status, 0) + 1
        if status in {"LLM_GLOBAL_BUDGET_EXHAUSTED", "PROBE_SKIPPED_BUDGET"}:
            self.budget_exhausted_count += 1
        if status in {"LLM_DEADLINE_EXCEEDED", "LLM_RETRY_ABORTED_DEADLINE"}:
            self.deadline_aborted_count += 1
        if experimental:
            self.skipped_experiment_count += 1

    def cancel(self, status: str = "LLM_REQUEST_CANCELLED") -> None:
        with self._lock:
            self.status = status

    def reserve_final_selection(self, seconds: float) -> None:
        """Keep wall-clock headroom for the final P0 selector, including HTTP waits."""
        with self._lock:
            self.final_selection_reserve_s = max(0.0, float(seconds))

    def deadline_for(self, logical_id: str | None = None, *, purpose: str | None = None) -> datetime:
        logical = self._logical.get(logical_id) or {}
        is_final = logical.get('is_final_selection') or purpose in _FINAL_SELECTION_PURPOSES
        if self.final_selection_reserve_s and not is_final:
            return self.absolute_deadline - timedelta(seconds=self.final_selection_reserve_s)
        return self.absolute_deadline

    def _check_stage_locked(self, now, logical_id=None, *, purpose=None):
        if now >= self.deadline_for(logical_id, purpose=purpose) and now < self.absolute_deadline:
            self._deny('LLM_STAGE_DEADLINE_EXCEEDED', experimental=True)
            raise LLMBudgetError('LLM_STAGE_DEADLINE_EXCEEDED')

    def expire_call(self, logical_id: str) -> str:
        with self._lock:
            if self.deadline_for(logical_id) < self.absolute_deadline:
                return 'LLM_STAGE_DEADLINE_EXCEEDED'
            self.status = 'LLM_DEADLINE_EXCEEDED'
            return self.status

    def admit_logical(self, *, purpose: str, priority: str, logical_id: str, metadata: dict[str, Any] | None = None) -> bool:
        """Atomically reserve one logical operation; True means prior success."""
        with self._lock:
            now = self._now()
            experimental = priority in {"P2", "P3"}
            self._refresh_temporal_state_locked(now)
            if self.status != "ACTIVE":
                status = self._terminal_status(self.status)
                self._deny(status, experimental=experimental)
                raise LLMBudgetError(status)
            if now >= self.absolute_deadline:
                self.status = "LLM_DEADLINE_EXCEEDED"
                self._deny("LLM_DEADLINE_EXCEEDED", experimental=experimental)
                raise LLMBudgetError("LLM_DEADLINE_EXCEEDED")
            self._check_stage_locked(now, logical_id, purpose=purpose)
            remaining_s = (self.deadline_for(logical_id, purpose=purpose) - now).total_seconds()
            if remaining_s <= self.config.minimum_provider_budget_s:
                self._deny("INSUFFICIENT_REMAINING_BUDGET", experimental=experimental)
                raise LLMBudgetError("INSUFFICIENT_REMAINING_BUDGET")
            existing = self._logical.get(logical_id)
            if existing and existing.get("completed"):
                return True
            if existing:
                return False
            # P0 must remain admissible even when early shadow/research work was
            # scheduled first (for example the optional context brief).  A lower
            # priority caller is denied locally; it must never flip the whole
            # prediction budget into a terminal state and starve canonical work.
            protected_final = self.final_selection_reserve_s and purpose not in _FINAL_SELECTION_PURPOSES
            logical_remaining = self.config.max_logical_calls - self.logical_calls_started
            if self.logical_calls_started >= self.config.max_logical_calls or (
                (priority != "P0" or protected_final) and logical_remaining <= 1
            ):
                status = "PROBE_SKIPPED_BUDGET" if priority == "P3" else "LLM_GLOBAL_BUDGET_EXHAUSTED"
                if status == "LLM_GLOBAL_BUDGET_EXHAUSTED" and priority == "P0" and not protected_final:
                    self.status = status
                self._deny(status, experimental=experimental)
                raise LLMBudgetError(status)
            remaining = self.config.max_total_calls - self.calls_started
            if (priority != "P0" or protected_final) and remaining <= self.config.canonical_reserved_slots:
                status = "PROBE_SKIPPED_BUDGET" if priority == "P3" else "LLM_GLOBAL_BUDGET_EXHAUSTED"
                self._deny(status, experimental=True)
                raise LLMBudgetError(status)
            self._logical[logical_id] = {"purpose": normalize_purpose(purpose), "priority": priority, "attempts": 0, "completed": False,
                                         "is_final_selection": purpose in _FINAL_SELECTION_PURPOSES,
                                         "started_at": now.isoformat(), "metadata": dict(metadata or {})}
            self.logical_calls_started += 1
            normalized_purpose = self._logical[logical_id]["purpose"]
            self.logical_by_purpose[normalized_purpose] = self.logical_by_purpose.get(normalized_purpose, 0) + 1
            return False

    def reserve_provider_attempt(self, *, logical_id: str, backoff_s: float = 0.0) -> None:
        """Atomically reserve one physical request immediately before sending it."""
        with self._lock:
            now = self._now()
            logical = self._logical.get(logical_id)
            if logical is None:
                raise LLMBudgetError("LLM_REQUEST_CANCELLED", "logical call was not admitted")
            experimental = logical["priority"] in {"P2", "P3"}
            self._refresh_temporal_state_locked(now)
            if self.status != "ACTIVE":
                status = self._terminal_status(self.status)
                self._deny(status, experimental=experimental)
                raise LLMBudgetError(status)
            if now >= self.absolute_deadline:
                self.status = "LLM_DEADLINE_EXCEEDED"
                self._deny("LLM_DEADLINE_EXCEEDED", experimental=experimental)
                raise LLMBudgetError("LLM_DEADLINE_EXCEEDED")
            self._check_stage_locked(now, logical_id)
            remaining_s = (self.deadline_for(logical_id) - now).total_seconds()
            if remaining_s <= self.config.minimum_provider_budget_s:
                self._deny("INSUFFICIENT_REMAINING_BUDGET", experimental=experimental)
                raise LLMBudgetError("INSUFFICIENT_REMAINING_BUDGET")
            if backoff_s and now + timedelta(seconds=backoff_s + self.config.estimated_request_s) >= self.deadline_for(logical_id):
                self._deny("LLM_RETRY_ABORTED_DEADLINE", experimental=experimental)
                raise LLMBudgetError("LLM_RETRY_ABORTED_DEADLINE")
            protected_final = self.final_selection_reserve_s and not logical.get('is_final_selection')
            if self.calls_started >= self.config.max_total_calls or (protected_final and self.calls_started >= self.config.max_total_calls-1):
                status = "PROBE_SKIPPED_BUDGET" if logical["priority"] == "P3" else "LLM_GLOBAL_BUDGET_EXHAUSTED"
                if status == "LLM_GLOBAL_BUDGET_EXHAUSTED" and logical["priority"] == "P0" and not protected_final:
                    self.status = status
                self._deny(status, experimental=experimental)
                raise LLMBudgetError(status)
            if logical["attempts"] >= self.config.max_provider_attempts_per_logical:
                self._deny("PROVIDER_RETRY_EXHAUSTED", experimental=experimental)
                raise LLMBudgetError("PROVIDER_RETRY_EXHAUSTED")
            # A new attempt means the previously reserved one returned an error
            # that an inner provider/application retry decided to recover from.
            # Close that audit event before opening the next one: no dangling
            # STARTED attempts are left in a completed prediction audit.
            for event in reversed(self.attempt_events):
                if event["logical_id"] == logical_id and event["status"] == "STARTED":
                    event["status"] = "RETRIED"
                    event["latency_ms"] = None
                    self.calls_completed += 1
                    self.calls_failed += 1
                    break
            logical["attempts"] += 1
            self.calls_started += 1
            if logical["attempts"] > 1:
                self.retry_count += 1
            purpose = logical["purpose"]
            self.attempts_by_purpose[purpose] = self.attempts_by_purpose.get(purpose, 0) + 1
            self.attempt_events.append({
                "attempt_id": uuid.uuid4().hex, "logical_id": logical_id, "purpose": purpose, "priority": logical["priority"],
                "provider_attempt": logical["attempts"], "started_at": now.isoformat(),
                "status": "STARTED", "input_tokens": None, "output_tokens": None,
                "cached_input_tokens": None, "cache_miss_tokens": None,
                "reasoning_tokens": None, "estimated_cost": None, "currency": "USD",
                **logical.get("metadata", {}),
                # Batas yang BENAR-BENAR ditegakkan untuk panggilan ini — yaitu
                # `deadline_for`, BUKAN `absolute_deadline`: reserve final-selection
                # memotongnya untuk call non-final (lihat `deadline_for`). Direkam
                # di sumbernya supaya konsumen telemetri tak menurunkan ulang
                # aturannya; itulah yang membuat ringkasan canary 2026-09-20
                # melaporkan `provider_time_available_ms=76981` padahal panggilan
                # dipotong di 46981. Ditaruh SETELAH `metadata` agar field budget
                # ini tak bisa ditimpa oleh metadata logical call.
                "deadline_at": self.deadline_for(logical_id).isoformat(),
            })

    def check_backoff(self, *, logical_id: str, backoff_s: float) -> None:
        """Reject a retry before sleeping when no useful request can follow it."""
        with self._lock:
            logical = self._logical.get(logical_id)
            experimental = bool(logical and logical["priority"] in {"P2", "P3"})
            if logical is None or self.status != "ACTIVE":
                raise LLMBudgetError("LLM_REQUEST_CANCELLED")
            if self._now() + timedelta(seconds=backoff_s + self.config.estimated_request_s) >= self.deadline_for(logical_id):
                self._deny("LLM_RETRY_ABORTED_DEADLINE", experimental=experimental)
                raise LLMBudgetError("LLM_RETRY_ABORTED_DEADLINE")

    def assert_response_usable(self, *, logical_id: str) -> None:
        """Reject a late in-flight response after cancel, supersession, or expiry."""
        with self._lock:
            logical = self._logical.get(logical_id)
            experimental = bool(logical and logical["priority"] in {"P2", "P3"})
            if logical is None:
                raise LLMBudgetError("LLM_REQUEST_CANCELLED")
            self._refresh_temporal_state_locked(self._now())
            if self.status != "ACTIVE":
                status = self._terminal_status(self.status)
                self._deny(status, experimental=experimental)
                raise LLMBudgetError(status)
            if self._now() >= self.absolute_deadline:
                self.status = "LLM_DEADLINE_EXCEEDED"
                self._deny("LLM_DEADLINE_EXCEEDED", experimental=experimental)
                raise LLMBudgetError("LLM_DEADLINE_EXCEEDED")
            self._check_stage_locked(self._now(), logical_id)

    def response_lateness_ms(self) -> int:
        """How far past the immutable prediction deadline the response arrived."""
        with self._lock:
            return max(0, round((self._now() - self.absolute_deadline).total_seconds() * 1000))

    def complete(
        self, *, logical_id: str, success: bool, latency_ms: int = 0,
        error_status: str | None = None, provider_metadata: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            logical = self._logical.get(logical_id)
            if logical is not None and success:
                logical["completed"] = True
                self.logical_calls_completed += 1
            elif logical is not None:
                self.logical_calls_failed += 1
            if success:
                self.calls_completed += 1
            else:
                self.calls_failed += 1
            self.cumulative_latency_ms += max(0, int(latency_ms))
            for event in reversed(self.attempt_events):
                if event["logical_id"] == logical_id and event["status"] == "STARTED":
                    is_late_response = bool(provider_metadata and provider_metadata.get("late_response"))
                    event["status"] = (
                        "SUCCESS" if success else "LATE_RESPONSE" if is_late_response
                        else (error_status or "FAILED")
                    )
                    event["latency_ms"] = max(0, int(latency_ms))
                    if provider_metadata:
                        provider = provider_metadata.get("provider")
                        model = provider_metadata.get("response_model") or provider_metadata.get("requested_model")
                        pricing = PricingRegistry.load().estimate(
                            provider=provider, model=model,
                            input_tokens=provider_metadata.get("prompt_tokens"),
                            output_tokens=provider_metadata.get("completion_tokens"),
                            reasoning_tokens=provider_metadata.get("reasoning_tokens"),
                            cached_input_tokens=provider_metadata.get("cache_hit_tokens"),
                            at=event.get("started_at"),
                        )
                        event.update({
                            "input_tokens": provider_metadata.get("prompt_tokens"),
                            "output_tokens": provider_metadata.get("completion_tokens"),
                            "reasoning_tokens": provider_metadata.get("reasoning_tokens"),
                            "cached_input_tokens": provider_metadata.get("cache_hit_tokens"),
                            "cache_hit_tokens": provider_metadata.get("cache_hit_tokens"),  # legacy snapshot alias
                            "cache_miss_tokens": provider_metadata.get("cache_miss_tokens"),
                            "cache_hit": provider_metadata.get("cache_hit_tokens", 0) > 0 if provider_metadata.get("cache_hit_tokens") is not None else None,
                            "provider": provider,
                            "requested_model": provider_metadata.get("requested_model"),
                            "provider_model": provider_metadata.get("response_model"),
                            "provider_fingerprint": provider_metadata.get("system_fingerprint"),
                            "transport_protocol": provider_metadata.get("transport_protocol"),
                            "http_status": provider_metadata.get("http_status"),
                            "late_response": is_late_response,
                            "late_by_ms": provider_metadata.get("late_by_ms"),
                            **pricing,
                        })
                    if error_status:
                        event["error_class"] = normalize_error(error_status)
                    event["completed_at"] = self._now().isoformat()
                    break
            if logical is not None and (success or error_status):
                terminal = success or (error_status and not str(error_status).endswith("RETRIED"))
                if terminal:
                    related = [event for event in self.attempt_events if event["logical_id"] == logical_id]
                    costs = [event["estimated_cost"] for event in related if isinstance(event.get("estimated_cost"), (int, float))]
                    self.logical_events = [event for event in self.logical_events if event["logical_call_id"] != logical_id]
                    logical_started = datetime.fromisoformat(logical["started_at"])
                    logical_latency = max(0, round((self._now() - logical_started).total_seconds() * 1000))
                    self.logical_events.append({
                        "logical_call_id": logical_id, "purpose": logical["purpose"], "priority": logical["priority"],
                        "started_at": logical["started_at"], "completed_at": self._now().isoformat(),
                        "total_attempts": len(related), "retry_count": max(0, len(related) - 1),
                        "total_latency_ms": sum(int(event.get("latency_ms") or 0) for event in related),
                        "end_to_end_latency_ms": logical_latency,
                        "total_input_tokens": sum(event["input_tokens"] for event in related if isinstance(event.get("input_tokens"), int)) or None,
                        "total_output_tokens": sum(event["output_tokens"] for event in related if isinstance(event.get("output_tokens"), int)) or None,
                        "total_reasoning_tokens": sum(event["reasoning_tokens"] for event in related if isinstance(event.get("reasoning_tokens"), int)) or None,
                        "total_estimated_cost": round(sum(costs), 10) if costs and len(costs) == len(related) else None,
                        "final_status": "SUCCESS" if success else error_status, "budget_outcome": self.status,
                        "metadata": dict(logical.get("metadata") or {}),
                    })
            known_cost = sum(event.get("estimated_cost") or 0.0 for event in self.attempt_events)
            if self.config.soft_cost_limit_usd is not None and known_cost > self.config.soft_cost_limit_usd:
                self.cost_soft_limit_exceeded = True
            if error_status:
                self.error_breakdown[error_status] = self.error_breakdown.get(error_status, 0) + 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = self._now()
            self._refresh_temporal_state_locked(now)
            remaining_ms = 0 if self.temporal_status == "KICKOFF_DEADLINE_EXPIRED" else max(
                0, round((self.absolute_deadline - now).total_seconds() * 1000),
            )
            return {
                "prediction_id": self.prediction_id, "match_id": self.match_id, "budget_id": self.budget_id,
                "created_at": self.created_at.isoformat(), "absolute_deadline": self.absolute_deadline.isoformat(),
                "prediction_requested_at": (self.prediction_requested_at or self.created_at).isoformat(),
                "prediction_started_at": (self.prediction_started_at or self.created_at).isoformat(),
                "kickoff_at": self.kickoff_at.isoformat() if self.kickoff_at else None,
                "prematch_execution_deadline": self.prematch_execution_deadline.isoformat() if self.prematch_execution_deadline else None,
                "llm_wallclock_deadline": self.llm_wallclock_deadline.isoformat() if self.llm_wallclock_deadline else None,
                "temporal_status": self.temporal_status,
                "remaining_ms": remaining_ms,
                "deadline_lateness_ms": self.deadline_lateness_ms,
                "temporal_gate_bypassed": self.temporal_gate_bypassed,
                "max_total_calls": self.config.max_total_calls, "max_logical_calls": self.config.max_logical_calls,
                "final_selection_reserve_s": self.final_selection_reserve_s,
                "max_provider_attempts": self.config.max_provider_attempts_per_logical,
                "max_provider_attempts_per_logical": self.config.max_provider_attempts_per_logical,
                "calls_started": self.calls_started, "calls_completed": self.calls_completed,
                "calls_failed": self.calls_failed, "logical_calls_started": self.logical_calls_started,
                "logical_calls_completed": self.logical_calls_completed,
                "logical_calls_failed": self.logical_calls_failed,
                "retry_count": self.retry_count, "remaining_calls": max(0, self.config.max_total_calls - self.calls_started),
                "budget_exhausted_count": self.budget_exhausted_count, "deadline_aborted_count": self.deadline_aborted_count,
                "skipped_experiment_count": self.skipped_experiment_count, "cumulative_latency_ms": self.cumulative_latency_ms,
                "attempts_by_purpose": dict(self.attempts_by_purpose), "logical_by_purpose": dict(self.logical_by_purpose),
                "provider_error_breakdown": dict(self.error_breakdown), "status": self.status,
                "cost_soft_limit_exceeded": self.cost_soft_limit_exceeded,
                "soft_cost_limit_usd": self.config.soft_cost_limit_usd,
                "attempts": list(self.attempt_events),
                "logical_calls": list(self.logical_events),
            }


_registry_lock = threading.Lock()
_registry: dict[str, PredictionLLMBudget] = {}
_current_budget: ContextVar[PredictionLLMBudget | None] = ContextVar("prediction_llm_budget", default=None)
_current_logical_id: ContextVar[str | None] = ContextVar("prediction_llm_logical_id", default=None)


@contextmanager
def provider_attempt_context(budget: PredictionLLMBudget | None, logical_id: str):
    """Expose the admitted outer attempt to provider-internal retry code."""
    token_budget = _current_budget.set(budget)
    token_logical = _current_logical_id.set(logical_id)
    try:
        yield
    finally:
        _current_logical_id.reset(token_logical)
        _current_budget.reset(token_budget)


def reserve_nested_provider_attempt() -> None:
    """Account an internal provider fallback/truncation retry under the same cap."""
    budget, logical_id = _current_budget.get(), _current_logical_id.get()
    if budget is not None and logical_id is not None:
        budget.reserve_provider_attempt(logical_id=logical_id)


def provider_request_timeout() -> float | None:
    """Remaining absolute budget for an admitted physical HTTP request."""
    budget, logical_id = _current_budget.get(), _current_logical_id.get()
    if budget is None or logical_id is None:
        return None
    budget.assert_response_usable(logical_id=logical_id)
    return max(0.001, (budget.deadline_for(logical_id) - budget._now()).total_seconds())


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=ZoneInfo("Asia/Jakarta")).astimezone(timezone.utc)
    return value.astimezone(timezone.utc)


def prematch_temporal_gate_disabled() -> bool:
    """Audit escape hatch untuk gate prematch — DEFAULT MATI.

    Dibaca tiap panggilan (bukan konstanta saat import) supaya bisa di-flip
    tanpa restart dan bisa di-monkeypatch di test.

    Gate aslinya menegakkan DUA hal dari satu titik ini:
      1. `temporal_status` → `prediction_service` men-set analysis-only dan
         mematikan Turn 1;
      2. `prematch_execution_deadline` → `PredictionLLMBudget` menolak SETIAP
         admission provider (`admit_logical` melihat status non-ACTIVE).
    Mematikannya di salah satu saja tak berguna: yang satu memblokir jalur,
    yang satu memblokir panggilannya.

    Yang TIDAK dilonggarkan: `llm_wallclock_deadline` (90 s) tetap berlaku,
    jadi bypass ini menghapus batas KICKOFF, bukan batas waktu eksekusi.

    Pemanggil WAJIB memaksa `persist=False` saat bypass aktif — prediksi
    pasca-kickoff yang masuk korpus akan terbaca sebagai prediksi prematch dan
    mencemari akurasi/Platt/prior. Itu ditegakkan di `prediction_service` dan
    dijaga test, bukan diserahkan ke kedisiplinan pemanggil.
    """
    return os.getenv("PREMATCH_TEMPORAL_GATE_OFF", "0").strip().lower() in ("1", "true", "yes")


def evaluate_prematch_temporal_eligibility(
    *, kickoff_at: datetime | None, now: datetime | None = None,
    config: PredictionLLMBudgetConfig | None = None,
) -> dict[str, Any]:
    """Canonical UTC prematch contract shared by queue and runtime.

    The boundary is inclusive: a prediction starting exactly at
    ``kickoff - buffer`` is no longer a prematch prediction.
    """
    config = config or PredictionLLMBudgetConfig()
    started_at = _as_utc(now) if now is not None else datetime.now(timezone.utc)
    kickoff = _as_utc(kickoff_at)
    wallclock = started_at + timedelta(seconds=config.max_window_s)
    prematch_deadline = (
        kickoff - timedelta(seconds=config.kickoff_safety_margin_s)
        if kickoff is not None else None
    )
    expired = prematch_deadline is not None and started_at >= prematch_deadline
    lateness_ms = max(
        0,
        round((started_at - prematch_deadline).total_seconds() * 1000),
    ) if expired and prematch_deadline else 0

    bypassed = expired and prematch_temporal_gate_disabled()
    if bypassed:
        # Deadline DIHAPUS, bukan digeser: `_refresh_temporal_state_locked`
        # keluar lebih awal saat None, sehingga budget tetap ACTIVE dan
        # provider bisa dipanggil. `deadline_lateness_ms` SENGAJA tetap diisi
        # nilai sebenarnya — angka itu tetap benar dan jadi jejak bahwa run ini
        # bukan prematch, meski gatenya dilewati.
        prematch_deadline = None
        expired = False

    llm_deadline = min(wallclock, prematch_deadline) if prematch_deadline else wallclock
    return {
        "prediction_started_at": started_at,
        "kickoff_at": kickoff,
        "prematch_execution_deadline": prematch_deadline,
        "llm_wallclock_deadline": wallclock,
        "absolute_deadline": llm_deadline,
        "temporal_status": "KICKOFF_DEADLINE_EXPIRED" if expired else "ELIGIBLE",
        "remaining_ms": max(0, round((llm_deadline - started_at).total_seconds() * 1000)),
        "deadline_lateness_ms": lateness_ms,
        "temporal_gate_bypassed": bypassed,
    }


def get_or_create_budget(*, prediction_id: str | None, match_id: int | None, kickoff_at: datetime | None,
                         config: PredictionLLMBudgetConfig | None = None,
                         now: datetime | None = None,
                         prediction_requested_at: datetime | None = None) -> PredictionLLMBudget:
    config = config or PredictionLLMBudgetConfig()
    key = prediction_id or uuid.uuid4().hex
    with _registry_lock:
        existing = _registry.get(key)
        if existing is not None:
            return existing
        started_at = _as_utc(now) if now is not None else datetime.now(timezone.utc)
        temporal = evaluate_prematch_temporal_eligibility(
            kickoff_at=kickoff_at, now=started_at, config=config,
        )
        budget = PredictionLLMBudget(
            prediction_id=key, match_id=match_id, created_at=started_at,
            absolute_deadline=temporal["absolute_deadline"], config=config,
            prediction_requested_at=_as_utc(prediction_requested_at) or started_at,
            prediction_started_at=started_at, kickoff_at=temporal["kickoff_at"],
            prematch_execution_deadline=temporal["prematch_execution_deadline"],
            llm_wallclock_deadline=temporal["llm_wallclock_deadline"],
            temporal_status=temporal["temporal_status"],
            deadline_lateness_ms=temporal["deadline_lateness_ms"],
            temporal_gate_bypassed=bool(temporal.get("temporal_gate_bypassed")),
            status=temporal["temporal_status"] if temporal["temporal_status"] != "ELIGIBLE" else "ACTIVE",
        )
        _registry[key] = budget
        return budget


def cancel_prediction_budget(prediction_id: str, *, status: str = "LLM_REQUEST_CANCELLED") -> bool:
    """Cancel not-yet-started LLM work for an externally stale prediction.

    Transport cancellation is provider-specific and may not be available, but
    every admission after this point fails closed and any late response remains
    detached from the superseded prediction result.
    """
    with _registry_lock:
        budget = _registry.get(prediction_id)
    if budget is None:
        return False
    budget.cancel(status)
    return True
