"""V3.2 compact atomic output remains strict and research-only."""
from __future__ import annotations

import os
import sys
import json
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.llm_evidence import (
    CLAIM_REGISTRY,
    EvidenceValidationError,
    compact_atomic_claim_schema,
    validate_compact_atomic_claim_assessment,
)
from backend.core.deepseek_compact_candidate import (
    candidate_identity_for_cap,
    classify_benchmark_response,
    compact_cap_report,
    load_compact_candidate_config,
)


def _item(evidence_id: str, path: str, semantic: str, value: float) -> dict:
    return {
        "evidence_id": evidence_id, "path": path, "semantic_type": semantic,
        "category": "raw", "value": value, "availability_status": "available",
        "quality_status": "valid", "observed_at": "2026-08-12T09:00:00+00:00",
        "valid_at": "2026-08-12T09:00:00+00:00", "expires_at": None,
        "model_usage_role": "CORROBORATIVE_MODEL_INPUT",
    }


@pytest.fixture
def snapshot() -> dict:
    items = [
        _item("home-xg", "stats.home.xg", "xg_metric", 1.26),
        _item("away-xga", "stats.away.xga", "xga_metric", 0.89),
        _item("home-rest", "schedule.home.rest", "fatigue_metric", 7),
    ]
    return {
        "evidence_snapshot_id": "snapshot-1",
        "prediction_as_of": "2026-08-12T10:00:00+00:00",
        "feature_snapshot_version": "prediction_features_v1",
        "mode": "grounded_context_v2", "odds_mode": "blinded", "items": items,
        "prompt_evidence_ids": [item["evidence_id"] for item in items],
        "raw_evidence_items": [item["evidence_id"] for item in items],
        "derived_evidence_items": [], "context_only_items": [],
    }


def _claim(claim_type: str, subject: str, evidence_id: str) -> dict:
    return {
        "claim_type": claim_type, "subject": subject,
        "evidence_ids": [evidence_id], "direction": "supports",
    }


def test_compact_schema_has_no_narrative_and_caps_claims_at_three():
    schema = compact_atomic_claim_schema("1x2_context")

    assert set(schema["properties"]) == {"assessment", "target_outcome", "claims"}
    assert schema["required"] == ["assessment", "target_outcome", "claims"]
    claims = schema["properties"]["claims"]
    assert claims["maxItems"] == 3
    assert set(claims["items"]["properties"]) == {
        "claim_type", "subject", "evidence_ids", "direction",
    }
    assert claims["items"]["additionalProperties"] is False
    assert schema["additionalProperties"] is False


def test_compact_validator_rejects_more_than_three_claims(snapshot):
    payload = {
        "assessment": "support", "target_outcome": "Home",
        "claims": [
            _claim("TEAM_ATTACKING_STRENGTH", "home", "home-xg"),
            _claim("TEAM_DEFENSIVE_WEAKNESS", "away", "away-xga"),
            _claim("FATIGUE_CONTEXT", "home", "home-rest"),
            _claim("TEAM_ATTACKING_STRENGTH", "home", "home-xg"),
        ],
    }
    with pytest.raises(EvidenceValidationError, match="EVIDENCE_CLAIM_MISMATCH"):
        validate_compact_atomic_claim_assessment(
            payload, subject_id="candidate-1", evidence_snapshot=snapshot,
            use_case="1x2_context", target_outcome="Home",
        )


def test_compact_validator_delegates_semantics_to_unchanged_registry(snapshot):
    before = {
        key: {**value, "use_cases": set(value["use_cases"]),
              "semantic_types": set(value["semantic_types"])}
        for key, value in CLAIM_REGISTRY.items()
    }
    payload = {
        "assessment": "support", "target_outcome": "Home",
        "claims": [
            _claim("TEAM_ATTACKING_STRENGTH", "home", "home-xg"),
            _claim("TEAM_DEFENSIVE_WEAKNESS", "away", "away-xga"),
        ],
    }
    result = validate_compact_atomic_claim_assessment(
        payload, subject_id="candidate-1", evidence_snapshot=snapshot,
        use_case="1x2_context", target_outcome="Home",
    )
    assert result["policy_eligible"] is True
    assert result["claims"] == payload["claims"]
    assert result["subject_id"] == "candidate-1"
    assert result["evidence_snapshot_id"] == "snapshot-1"
    assert CLAIM_REGISTRY == before


def test_compact_validator_does_not_rewrite_semantic_mismatch(snapshot):
    payload = {
        "assessment": "support", "target_outcome": "Home",
        "claims": [_claim("TEAM_ATTACKING_STRENGTH", "away", "away-xga")],
    }
    with pytest.raises(EvidenceValidationError, match="EVIDENCE_CLAIM_MISMATCH"):
        validate_compact_atomic_claim_assessment(
            payload, subject_id="candidate-1", evidence_snapshot=snapshot,
            use_case="1x2_context", target_outcome="Home",
        )


def test_each_physical_cap_has_distinct_research_only_treatment_identity():
    config = load_compact_candidate_config()
    identities = {
        cap: candidate_identity_for_cap(config, cap) for cap in (512, 640, 768, 1024)
    }
    historical = {
        "477744fd11ccb7fcc15f72a9f3f9b8dce81922a52318142b5bd0ca5ebae14494",
        "7895ec8de54981b717d0af4a3a98c93ec36642f7b4497259222ecff6c15dd66a",
        "75b8e5478c4273d8f5d5ac2c3a4f315a8c1ab933193d0649d1977855d54dafc9",
    }
    assert len({identity["treatment_id"] for identity in identities.values()}) == 4
    assert not ({identity["treatment_id"] for identity in identities.values()} & historical)
    for cap, identity in identities.items():
        extensions = identity["material_extensions"]
        assert identity["thinking_mode"] is False
        assert extensions["physical_max_tokens"] == cap
        assert extensions["max_claim_count"] == 3
        assert extensions["compact_output_policy_version"] == "compact_atomic_output_v1"
        assert extensions["production_assignment_allowed"] is False
    assert config["runtime_authorization"] == "RESEARCH_SHADOW_ONLY"
    assert config["production_assignment_allowed"] is False


def test_compact_research_call_uses_exact_cap_without_narrative_or_economics(monkeypatch, snapshot):
    from backend.services import llm_service

    captured: dict = {}
    response = {
        "assessment": "support", "target_outcome": "Home",
        "claims": [
            _claim("TEAM_ATTACKING_STRENGTH", "home", "home-xg"),
            _claim("TEAM_DEFENSIVE_WEAKNESS", "away", "away-xga"),
        ],
    }

    def fake_chat(**kwargs):
        captured.update(kwargs)
        return json.dumps(response), None

    monkeypatch.setattr(llm_service, "chat_structured_logprobs", fake_chat)
    monkeypatch.setattr(llm_service, "get_last_request_metadata", lambda: {
        "thinking_type": "disabled", "max_tokens": 640,
        "response_format": "json_object", "temperature": 0.1, "top_p": 0.9,
    })
    monkeypatch.setattr(llm_service, "get_last_response_metadata", lambda: {
        "provider": "deepseek", "response_model": "deepseek-v4-flash",
        "system_fingerprint": "fp-test", "completion_tokens": 145,
        "reasoning_tokens": 0, "finish_reason": "stop",
    })
    config = load_compact_candidate_config()
    result = llm_service._candidate_compact_assessment_v32(
        candidate={
            "subject_id": "candidate-1", "selection": "Home",
            "odds": 9.87654321, "python_expected_return": 8.7654321,
        },
        evidence_snapshot=snapshot, use_case="1x2_context",
        model="deepseek-v4-flash", physical_max_tokens=640, config=config,
    )

    assert result["validation_status"] == "VALID"
    assert result["production_effect"] is False
    assert result["treatment_id"] == candidate_identity_for_cap(config, 640)["treatment_id"]
    assert captured["allow_thinking"] is False
    assert captured["allow_strict_tool"] is False
    assert captured["options"] == {
        "temperature": 0.1, "top_p": 0.9, "num_predict": 640, "num_ctx": 2048,
    }
    assert set(captured["json_schema"]["properties"]) == {
        "assessment", "target_outcome", "claims",
    }
    prompt = captured["messages"][1]["content"]
    assert "maximum 3 claims" in prompt
    assert "do not explain reasoning outside JSON" in prompt
    assert "9.87654321" not in prompt
    assert "8.7654321" not in prompt


def test_length_finish_reason_is_recorded_as_length_truncated():
    assert classify_benchmark_response(
        finish_reason="length", schema_valid=False, semantic_valid=False,
        evidence_valid=False,
    ) == "LENGTH_TRUNCATED"


def test_smallest_reliable_cap_is_selected_without_production_effect():
    rows = [{
        "physical_max_tokens": 512, "classification": "LENGTH_TRUNCATED",
        "schema_valid": False, "semantic_valid": False, "evidence_valid": False,
        "odds_leakage": False, "pit_valid": True, "production_effect": False,
    }]
    for cap in (640, 768, 1024):
        rows.extend({
            "physical_max_tokens": cap, "classification": "VALID",
            "schema_valid": True, "semantic_valid": True, "evidence_valid": True,
            "odds_leakage": False, "pit_valid": True, "production_effect": False,
            "visible_tokens": 180, "latency_ms": 2500,
        } for _ in range(3))
    report = compact_cap_report(rows, required_trials_per_cap=3)
    assert report["chosen_cap"] == 640
    assert report["production_effect"] is False


def test_v32_physical_request_uses_exact_cap_and_no_thinking_headroom(monkeypatch):
    from backend.core import llm_provider

    captured: list[dict] = []
    response = SimpleNamespace(
        model="deepseek-v4-flash", system_fingerprint="fp-test",
        usage=SimpleNamespace(
            prompt_tokens=100, completion_tokens=80,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
            prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=100,
        ),
        choices=[SimpleNamespace(
            finish_reason="stop", logprobs=None,
            message=SimpleNamespace(content='{"assessment":"neutral","target_outcome":"Home","claims":[]}'),
        )],
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **kwargs: captured.append(kwargs) or response,
    )))
    monkeypatch.setattr(llm_provider, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(llm_provider, "_DEEPSEEK_DIALECT", True)
    monkeypatch.setattr(llm_provider, "DEEPSEEK_THINKING_ENABLED", True)
    monkeypatch.setattr(llm_provider, "DEEPSEEK_THINKING_TOKEN_HEADROOM", 20_000)
    monkeypatch.setattr(llm_provider, "_get_openai_client", lambda: client)

    llm_provider.chat_structured_logprobs(
        model="deepseek-v4-flash", messages=[{"role": "user", "content": "JSON"}],
        options={"temperature": 0.1, "top_p": 0.9, "num_predict": 640},
        json_schema=compact_atomic_claim_schema("1x2_context"),
        want_logprobs=False, allow_thinking=False, allow_strict_tool=False,
    )

    assert captured[0]["max_tokens"] == 640
    assert captured[0]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert "tools" not in captured[0]
