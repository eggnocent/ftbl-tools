from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import backend.core.llm_runtime_policy as runtime
from backend.core.llm_runtime_policy import LLMContractError, LLMDeferredError, execute_canonical
from backend.core.prediction_llm_budget import (
    LLMBudgetError,
    PredictionLLMBudget,
    PredictionLLMBudgetConfig,
    cancel_prediction_budget,
    evaluate_prematch_temporal_eligibility,
    get_or_create_budget,
    reserve_nested_provider_attempt,
)


def _budget(*, calls=4, logical=4, deadline_s=60, reserved=1, attempts=2):
    now = datetime.now(timezone.utc)
    return PredictionLLMBudget(
        prediction_id="prediction-1", match_id=12, created_at=now,
        absolute_deadline=now + timedelta(seconds=deadline_s),
        config=PredictionLLMBudgetConfig(
            max_total_calls=calls, max_logical_calls=logical,
            max_provider_attempts_per_logical=attempts, max_window_s=60,
            kickoff_safety_margin_s=0, estimated_request_s=1, minimum_provider_budget_s=0,
            canonical_reserved_slots=reserved,
        ),
    )


def test_global_provider_cap_includes_retries(monkeypatch):
    budget = _budget(calls=2, attempts=2)
    monkeypatch.setattr(runtime, "_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(runtime, "_BASE_BACKOFF_S", 0)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("timeout")
        return "ok"

    assert execute_canonical(flaky, budget=budget, purpose="canonical", priority="P0", logical_id="canonical")[0] == "ok"
    audit = budget.snapshot()
    assert audit["calls_started"] == 2
    assert audit["retry_count"] == 1


def test_job_retry_cannot_exceed_same_global_budget():
    budget = _budget(calls=1, logical=3, reserved=0)
    assert execute_canonical(lambda: "ok", budget=budget, purpose="canonical", priority="P0", logical_id="job-attempt-1")[0] == "ok"
    with pytest.raises(LLMDeferredError, match="LLM_GLOBAL_BUDGET_EXHAUSTED"):
        execute_canonical(lambda: "should-not-send", budget=budget, purpose="canonical", priority="P0", logical_id="job-attempt-2")
    assert budget.snapshot()["calls_started"] == 1


def test_concurrent_reservations_are_atomic():
    budget = _budget(calls=3, logical=10, reserved=0)

    def reserve(i):
        logical = f"candidate-{i}"
        try:
            budget.admit_logical(purpose="candidate", priority="P2", logical_id=logical)
            budget.reserve_provider_attempt(logical_id=logical)
            return True
        except LLMBudgetError:
            return False

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(reserve, range(10)))
    assert sum(results) == 3
    assert budget.snapshot()["calls_started"] == 3


def test_deadline_prevents_first_call_and_retry_backoff(monkeypatch):
    expired = _budget(deadline_s=-1)
    with pytest.raises(LLMBudgetError, match="LLM_DEADLINE_EXCEEDED"):
        expired.admit_logical(purpose="canonical", priority="P0", logical_id="x")

    budget = _budget(deadline_s=0.5, attempts=2)
    monkeypatch.setattr(runtime, "_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(runtime, "_BASE_BACKOFF_S", 1)
    with pytest.raises(LLMDeferredError, match="LLM_RETRY_ABORTED_DEADLINE"):
        execute_canonical(lambda: (_ for _ in ()).throw(TimeoutError("timeout")), budget=budget, purpose="canonical", priority="P0", logical_id="retry")
    assert budget.snapshot()["deadline_aborted_count"] >= 1


def test_priority_reserves_capacity_and_probe_is_skipped():
    budget = _budget(calls=2, logical=3, reserved=1)
    budget.admit_logical(purpose="shadow_context", priority="P1", logical_id="context")
    budget.reserve_provider_attempt(logical_id="context")
    with pytest.raises(LLMBudgetError, match="PROBE_SKIPPED_BUDGET"):
        budget.admit_logical(purpose="consensus_probe", priority="P3", logical_id="probe")
    budget.admit_logical(purpose="canonical", priority="P0", logical_id="canonical")
    budget.reserve_provider_attempt(logical_id="canonical")
    assert budget.snapshot()["skipped_experiment_count"] == 1


def test_p0_remains_admissible_after_an_early_p3_context_call():
    """A context/research call may run first, but can never block Turn 1."""
    budget = _budget(calls=3, logical=2, reserved=1)
    budget.admit_logical(purpose="context_brief", priority="P3", logical_id="context")
    budget.reserve_provider_attempt(logical_id="context")
    # Only the reserved P0 logical capacity remains; P0 must get it.
    budget.admit_logical(purpose="canonical", priority="P0", logical_id="canonical")
    budget.reserve_provider_attempt(logical_id="canonical")
    with pytest.raises(LLMBudgetError, match="LLM_GLOBAL_BUDGET_EXHAUSTED"):
        budget.admit_logical(purpose="candidate", priority="P2", logical_id="candidate")
    assert budget.snapshot()["status"] == "ACTIVE"


def test_provider_internal_fallback_is_counted_as_a_physical_attempt():
    budget = _budget(calls=2, attempts=2)

    def internal_fallback_then_success():
        reserve_nested_provider_attempt()
        return "ok"

    assert execute_canonical(
        internal_fallback_then_success, budget=budget, purpose="canonical",
        priority="P0", logical_id="canonical",
    )[0] == "ok"
    audit = budget.snapshot()
    assert audit["calls_started"] == 2
    assert audit["calls_completed"] == 2
    assert [event["status"] for event in audit["attempts"]] == ["RETRIED", "SUCCESS"]


def test_attempt_audit_accepts_provider_usage_metadata():
    budget = _budget(calls=1)
    budget.admit_logical(purpose="canonical", priority="P0", logical_id="canonical")
    budget.reserve_provider_attempt(logical_id="canonical")
    budget.complete(
        logical_id="canonical", success=True,
        provider_metadata={"prompt_tokens": 12, "completion_tokens": 7,
                           "cache_hit_tokens": 3, "response_model": "deepseek-v4-flash"},
    )
    event = budget.snapshot()["attempts"][0]
    assert event["input_tokens"] == 12
    assert event["output_tokens"] == 7
    assert event["cache_hit_tokens"] == 3
    assert event["provider_model"] == "deepseek-v4-flash"


def test_cancellation_idempotency_and_non_retryable_schema(monkeypatch):
    budget = _budget(calls=3)
    assert budget.admit_logical(purpose="candidate", priority="P2", logical_id="same") is False
    budget.reserve_provider_attempt(logical_id="same")
    budget.complete(logical_id="same", success=True)
    assert budget.admit_logical(purpose="candidate", priority="P2", logical_id="same") is True
    budget.cancel("LLM_REQUEST_SUPERSEDED")
    with pytest.raises(LLMBudgetError, match="LLM_REQUEST_SUPERSEDED"):
        budget.admit_logical(purpose="candidate", priority="P2", logical_id="new")

    schema_budget = _budget(calls=3)
    monkeypatch.setattr(runtime, "_MAX_ATTEMPTS", 3)
    with pytest.raises(LLMContractError):
        execute_canonical(lambda: (_ for _ in ()).throw(LLMContractError("invalid schema")), budget=schema_budget, purpose="canonical", priority="P0", logical_id="schema")
    assert schema_budget.snapshot()["calls_started"] == 1
    assert schema_budget.snapshot()["retry_count"] == 0


def test_superseded_registry_budget_blocks_late_admission():
    prediction_id = "superseded-budget-test"
    budget = get_or_create_budget(prediction_id=prediction_id, match_id=9, kickoff_at=None)
    assert cancel_prediction_budget(prediction_id, status="LLM_REQUEST_SUPERSEDED") is True
    with pytest.raises(LLMBudgetError, match="LLM_REQUEST_SUPERSEDED"):
        budget.admit_logical(purpose="candidate", priority="P2", logical_id="late")


def test_inflight_response_is_rejected_after_cancellation():
    budget = _budget(calls=1)

    def cancelled_before_response_returns():
        budget.cancel("LLM_REQUEST_CANCELLED")
        return "late-response"

    with pytest.raises(LLMDeferredError) as exc:
        execute_canonical(
            cancelled_before_response_returns, budget=budget, purpose="canonical",
            priority="P0", logical_id="canonical",
        )
    assert exc.value.status == "LLM_REQUEST_CANCELLED"
    assert budget.snapshot()["calls_started"] == 1


def test_late_response_is_rejected_but_retains_complete_provider_telemetry(monkeypatch):
    budget = _budget(calls=1, deadline_s=60)
    metadata = {
        "provider": "deepseek", "transport_protocol": "openai_compatible",
        "requested_model": "deepseek-v4-flash", "response_model": "deepseek-v4-flash",
        "system_fingerprint": "fp-live", "prompt_tokens": 4650,
        "completion_tokens": 8684, "reasoning_tokens": 8400,
        "cache_hit_tokens": 384, "cache_miss_tokens": 4266, "http_status": 200,
    }
    monkeypatch.setattr(runtime, "get_last_response_metadata", lambda: dict(metadata))

    def response_received_after_deadline():
        budget.absolute_deadline = datetime.now(timezone.utc) - timedelta(milliseconds=250)
        return "late-provider-payload"

    with pytest.raises(LLMDeferredError) as exc:
        execute_canonical(
            response_received_after_deadline, budget=budget, purpose="1x2_context",
            priority="P0", logical_id="context",
        )
    assert exc.value.status == "LLM_DEADLINE_EXCEEDED"
    attempt = budget.snapshot()["attempts"][0]
    assert attempt["status"] == "LATE_RESPONSE"
    assert attempt["error_class"] == "DEADLINE_EXCEEDED"
    assert attempt["provider"] == "deepseek"
    assert attempt["transport_protocol"] == "openai_compatible"
    assert attempt["provider_model"] == "deepseek-v4-flash"
    assert attempt["provider_fingerprint"] == "fp-live"
    assert attempt["input_tokens"] == 4650
    assert attempt["output_tokens"] == 8684
    assert attempt["reasoning_tokens"] == 8400
    assert attempt["cached_input_tokens"] == 384
    assert attempt["http_status"] == 200
    assert attempt["late_by_ms"] >= 250


def test_legacy_p3_probe_budget_skip_does_not_change_completed_p0_context():
    budget = _budget(calls=1, logical=2, reserved=0)
    assert execute_canonical(
        lambda: "context", budget=budget, purpose="1x2_context",
        priority="P0", logical_id="context",
    )[0] == "context"
    with pytest.raises(LLMBudgetError, match="PROBE_SKIPPED_BUDGET"):
        budget.admit_logical(
            purpose="canonical_turn1", priority="P3", logical_id="legacy_probe",
        )
    snapshot = budget.snapshot()
    assert snapshot["logical_calls_completed"] == 1
    assert snapshot["skipped_experiment_count"] == 1


def test_circuit_open_happens_before_budget_attempt(monkeypatch):
    budget = _budget(calls=2)
    monkeypatch.setattr(runtime, "_circuit_status", lambda _now: "OPEN")
    with pytest.raises(LLMDeferredError) as exc:
        execute_canonical(lambda: "never", budget=budget, purpose="canonical", priority="P0", logical_id="circuit")
    assert exc.value.status == "CIRCUIT_OPEN"
    assert budget.snapshot()["calls_started"] == 0


def test_prematch_deadline_contract_is_utc_aware_and_never_exposes_negative_budget():
    config = PredictionLLMBudgetConfig(
        max_window_s=90, kickoff_safety_margin_s=180, estimated_request_s=15,
    )
    kickoff = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)

    safe = evaluate_prematch_temporal_eligibility(
        kickoff_at=kickoff, now=kickoff - timedelta(seconds=181), config=config,
    )
    boundary = evaluate_prematch_temporal_eligibility(
        kickoff_at=kickoff, now=kickoff - timedelta(seconds=180), config=config,
    )
    jakarta_input = evaluate_prematch_temporal_eligibility(
        kickoff_at=datetime(2026, 8, 14, 19, 0, tzinfo=timezone(timedelta(hours=7))),
        now=kickoff - timedelta(seconds=181), config=config,
    )
    naive_jakarta_input = evaluate_prematch_temporal_eligibility(
        kickoff_at=datetime(2026, 8, 14, 19, 0),
        now=kickoff - timedelta(seconds=181), config=config,
    )
    dst_kickoff = datetime(2026, 11, 1, 1, 0, tzinfo=ZoneInfo("America/New_York"))
    dst_input = evaluate_prematch_temporal_eligibility(
        kickoff_at=dst_kickoff,
        now=dst_kickoff.astimezone(timezone.utc) - timedelta(seconds=181), config=config,
    )

    assert safe["temporal_status"] == "ELIGIBLE"
    assert safe["remaining_ms"] >= 0
    assert boundary["temporal_status"] == "KICKOFF_DEADLINE_EXPIRED"
    assert boundary["remaining_ms"] == 0
    assert boundary["deadline_lateness_ms"] == 0
    assert jakarta_input["prematch_execution_deadline"] == safe["prematch_execution_deadline"]
    assert naive_jakarta_input["prematch_execution_deadline"] == safe["prematch_execution_deadline"]
    assert dst_input["temporal_status"] == "ELIGIBLE"
    assert dst_input["kickoff_at"] == dst_kickoff.astimezone(timezone.utc)


def test_stale_budget_is_not_active_and_provider_admission_is_temporally_denied():
    now = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)
    config = PredictionLLMBudgetConfig(max_window_s=90, kickoff_safety_margin_s=180, estimated_request_s=15)
    budget = get_or_create_budget(
        prediction_id="temporal-expired-budget", match_id=12,
        kickoff_at=now + timedelta(seconds=179), config=config, now=now,
    )
    budget._now = lambda: now

    snapshot = budget.snapshot()
    assert snapshot["status"] == "KICKOFF_DEADLINE_EXPIRED"
    assert snapshot["temporal_status"] == "KICKOFF_DEADLINE_EXPIRED"
    assert snapshot["remaining_ms"] == 0
    with pytest.raises(LLMBudgetError, match="KICKOFF_DEADLINE_EXPIRED"):
        budget.admit_logical(purpose="1x2_context", priority="P0", logical_id="context")
    assert budget.snapshot()["calls_started"] == 0


def test_eligible_budget_with_too_little_provider_headroom_is_distinct_from_temporal_expiry():
    now = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)
    config = PredictionLLMBudgetConfig(max_window_s=90, kickoff_safety_margin_s=180, estimated_request_s=15)
    budget = get_or_create_budget(
        prediction_id="tiny-provider-budget", match_id=12,
        kickoff_at=now + timedelta(seconds=194), config=config, now=now,
    )
    budget._now = lambda: now

    assert budget.snapshot()["temporal_status"] == "ELIGIBLE"
    with pytest.raises(LLMBudgetError, match="INSUFFICIENT_REMAINING_BUDGET"):
        budget.admit_logical(purpose="1x2_context", priority="P0", logical_id="context")
    assert budget.snapshot()["status"] == "ACTIVE"


def test_valid_queue_time_can_expire_before_worker_starts():
    queued_at = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)
    config = PredictionLLMBudgetConfig(max_window_s=90, kickoff_safety_margin_s=180, estimated_request_s=15)
    budget = get_or_create_budget(
        prediction_id="queued-then-stale", match_id=12,
        kickoff_at=queued_at + timedelta(minutes=10), config=config, now=queued_at,
        prediction_requested_at=queued_at,
    )
    # Freeze the initial observation at enqueue time; otherwise snapshot()
    # consults wall-clock time and makes this queue-delay scenario nondeterministic.
    budget._now = lambda: queued_at
    assert budget.snapshot()["temporal_status"] == "ELIGIBLE"

    worker_started_at = queued_at + timedelta(minutes=8)
    budget._now = lambda: worker_started_at
    assert budget.current_temporal_status() == "KICKOFF_DEADLINE_EXPIRED"
    with pytest.raises(LLMBudgetError, match="KICKOFF_DEADLINE_EXPIRED"):
        budget.admit_logical(purpose="1x2_context", priority="P0", logical_id="context")
    snapshot = budget.snapshot()
    assert snapshot["prediction_requested_at"] == queued_at.isoformat()
    assert snapshot["prediction_started_at"] == queued_at.isoformat()
    assert snapshot["remaining_ms"] == 0
