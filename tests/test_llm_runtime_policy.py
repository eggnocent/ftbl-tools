import pytest

from backend.core import llm_runtime_policy as policy


def _valid_payload(**overrides):
    payload = {
        "analysis": "The deterministic model has a modest home edge.",
        "overall_assessment": "Home advantage",
        "pick_1x2": "Home",
        "conviction_1x2": "moderate",
        "ah_side": "Home",
        "conviction_ah": "moderate",
        "ou_lean": "Over",
        "conviction_ou": "lean",
    }
    payload.update(overrides)
    return payload


def test_turn1_contract_rejects_unknown_fields_and_invalid_enums():
    with pytest.raises(policy.LLMContractError):
        policy.validate_turn1_payload(_valid_payload(pick_1x2="Maybe"))
    with pytest.raises(policy.LLMContractError):
        policy.validate_turn1_payload(_valid_payload(extra="not allowed"))


def test_turn1_contract_returns_normalized_valid_payload():
    payload = policy.validate_turn1_payload(_valid_payload(analysis="  valid analysis  "))
    assert payload["analysis"] == "valid analysis"
    assert payload["pick_1x2"] == "Home"


def test_execute_canonical_retries_transient_failure(monkeypatch):
    calls = []

    def fake_call():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("HTTP 429 rate limit")
        return "ok"

    monkeypatch.setattr(policy, "_BASE_BACKOFF_S", 0)
    result, runtime = policy.execute_canonical(fake_call)

    assert result == "ok"
    assert runtime["status"] == "VALID"
    assert runtime["attempt"] == 2


def test_execute_canonical_defers_non_retryable_provider_failure(monkeypatch):
    monkeypatch.setattr(policy, "_failure_times", [])
    monkeypatch.setattr(policy, "_open_until", 0.0)
    with pytest.raises(policy.LLMDeferredError) as exc:
        policy.execute_canonical(lambda: (_ for _ in ()).throw(RuntimeError("HTTP 400 bad request")))
    assert exc.value.status == "PROVIDER_FAILED"


def test_input_fingerprint_is_stable_and_does_not_expose_prompt():
    messages = [{"role": "user", "content": "secret-ish prompt"}]
    fingerprint = policy.input_fingerprint(messages)
    assert len(fingerprint) == 64
    assert "secret" not in fingerprint


def test_runtime_health_exposes_versioned_operational_state():
    health = policy.runtime_health()
    assert health["policy_version"]
    assert health["prompt_version"]
    assert health["schema_version"]
    assert health["circuit"] in {"CLOSED", "OPEN"}


@pytest.mark.parametrize("status,expected", [
    ("PROVIDER_RETRY_EXHAUSTED", "UNAVAILABLE"), ("SCHEMA_INVALID", "SCHEMA_INVALID"),
    ("CIRCUIT_OPEN", "CIRCUIT_OPEN"), ("LLM_GLOBAL_BUDGET_EXHAUSTED", "BUDGET_EXHAUSTED"),
    ("LLM_DEADLINE_EXCEEDED", "DEADLINE_EXCEEDED"), ("PROVIDER_FAILED", "UNAVAILABLE"),
])
def test_shadow_failure_policy_publishes_python_baseline(status, expected):
    decision = policy.resolve_llm_failure_policy(status, "provider unavailable", required_for_prediction=False)
    assert decision["publish_python_baseline"] is True
    assert decision["prediction_status"] == "PUBLISHED"
    assert decision["prediction_authority"] == "PYTHON"
    assert decision["llm_effect"] == "NONE"
    assert decision["llm_status"] == expected


def test_llm_required_mode_is_explicit_opt_in_only():
    assert policy.llm_required_for_prediction(env={}) is False
    assert policy.llm_required_for_prediction(env={"LLM_REQUIRED_FOR_PREDICTION": "true"}) is True
    decision = policy.resolve_llm_failure_policy("CIRCUIT_OPEN", required_for_prediction=True)
    assert decision["publish_python_baseline"] is False
    assert decision["prediction_status"] == "DEFERRED_PROVIDER"


def test_half_open_allows_only_one_probe(monkeypatch):
    monkeypatch.setattr(policy, "_open_until", 1.0)
    monkeypatch.setattr(policy, "_half_open_inflight", False)
    monkeypatch.setattr(policy.time, "monotonic", lambda: 2.0)
    assert policy._circuit_status(2.0) == "HALF_OPEN"
    assert policy._circuit_status(2.0) == "OPEN"
    policy._record_success()
