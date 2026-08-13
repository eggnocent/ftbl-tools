"""Research-only V3 latency candidate and physical-request guardrails."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core import llm_provider
from backend.core.deepseek_latency_candidate import (
    candidate_cap_report,
    load_latency_candidate_config,
    research_benchmark_summary,
)


class _Response:
    def __init__(self, content: str):
        self.model = "deepseek-v4-flash"
        self.system_fingerprint = "fp-test"
        self.usage = SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=80,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
            prompt_cache_hit_tokens=0,
            prompt_cache_miss_tokens=100,
        )
        self.choices = [SimpleNamespace(
            finish_reason="stop",
            logprobs=None,
            message=SimpleNamespace(content=content),
        )]


def _patch_physical_client(monkeypatch, capture: list[dict]):
    content = json.dumps({
        "subject_id": "candidate-1",
        "evidence_snapshot_id": "snapshot-1",
        "assessment": "support",
        "target_outcome": "Home",
        "reason_codes": ["REST_ADVANTAGE"],
        "claims": [{
            "claim_code": "REST_ADVANTAGE",
            "direction": "supports",
            "evidence_ids": ["evidence-1"],
        }],
        "analysis": "Grounded support.",
    })

    def create(**kwargs):
        capture.append(kwargs)
        return _Response(content)

    client = SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=create),
    ))
    monkeypatch.setattr(llm_provider, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(llm_provider, "_DEEPSEEK_DIALECT", True)
    monkeypatch.setattr(llm_provider, "DEEPSEEK_THINKING_ENABLED", True)
    monkeypatch.setattr(llm_provider, "DEEPSEEK_THINKING_TOKEN_HEADROOM", 20_000)
    monkeypatch.setattr(llm_provider, "_get_openai_client", lambda: client)


def test_v3_physical_request_is_nonthinking_exact_cap_and_not_strict_tool(monkeypatch):
    capture: list[dict] = []
    _patch_physical_client(monkeypatch, capture)

    llm_provider.chat_structured_logprobs(
        model="deepseek-v4-flash",
        messages=[{"role": "user", "content": "Return JSON."}],
        options={"temperature": 0.1, "top_p": 0.9, "num_predict": 512},
        json_schema={"type": "object"},
        want_logprobs=False,
        allow_thinking=False,
        allow_strict_tool=False,
    )

    assert len(capture) == 1
    request = capture[0]
    assert request["extra_body"] == {"thinking": {"type": "disabled"}}
    assert request["max_tokens"] == 512
    assert request["response_format"] == {"type": "json_object"}
    assert request["temperature"] == 0.1
    assert request["top_p"] == 0.9
    assert "tools" not in request
    assert llm_provider.get_last_request_metadata()["max_tokens"] == 512


def test_v2_default_request_behavior_is_unchanged(monkeypatch):
    capture: list[dict] = []
    _patch_physical_client(monkeypatch, capture)

    llm_provider.chat_structured_logprobs(
        model="deepseek-v4-flash",
        messages=[{"role": "user", "content": "Return JSON."}],
        options={"temperature": 0.1, "top_p": 0.9, "num_predict": 350},
        json_schema={"type": "object"},
        want_logprobs=False,
        allow_thinking=True,
    )

    assert capture[0]["extra_body"] == {"thinking": {"type": "enabled"}}
    assert capture[0]["max_tokens"] == 20_350


def test_v3_identity_binds_generation_policy_and_starts_research_shadow():
    config = load_latency_candidate_config()
    treatment = config["treatment"]
    extensions = treatment["identity"]["material_extensions"]

    assert treatment["treatment_id"] != (
        "477744fd11ccb7fcc15f72a9f3f9b8dce81922a52318142b5bd0ca5ebae14494"
    )
    assert treatment["thinking_mode"] is False
    assert extensions["reasoning_effort_policy"] == "disabled"
    assert extensions["physical_token_policy_version"] == "critical_context_nonthinking_v1"
    assert extensions["physical_max_tokens"] == 512
    assert extensions["temperature"] == 0.1
    assert extensions["top_p"] == 0.9
    assert extensions["structured_output_mode"] == "json_object"
    assert config["runtime_authorization"] == "RESEARCH_SHADOW_ONLY"
    assert config["production_assignment_allowed"] is False


def test_token_policy_change_produces_new_treatment_identity(tmp_path: Path):
    original_path = Path("config/deepseek_latency_candidate_v3.json")
    changed = json.loads(original_path.read_text())
    original_id = load_latency_candidate_config(path=original_path)["treatment"]["treatment_id"]
    changed["treatment"]["physical_max_tokens"] = 768
    changed["treatment"].pop("treatment_id", None)
    changed_path = tmp_path / "changed.json"
    changed_path.write_text(json.dumps(changed))

    changed_id = load_latency_candidate_config(path=changed_path)["treatment"]["treatment_id"]
    assert changed_id != original_id


def test_candidate_cap_requires_repeated_valid_untruncated_trials():
    rows = [
        {"arm": "V3", "physical_max_tokens": 350, "schema_valid": True,
         "semantic_valid": True, "evidence_refs_valid": True, "finish_reason": "length"},
        {"arm": "V3", "physical_max_tokens": 350, "schema_valid": False,
         "semantic_valid": False, "evidence_refs_valid": False, "finish_reason": "length"},
        *[
            {"arm": "V3", "physical_max_tokens": 512, "schema_valid": True,
             "semantic_valid": True, "evidence_refs_valid": True, "finish_reason": "stop"}
            for _ in range(3)
        ],
        *[
            {"arm": "V3", "physical_max_tokens": 768, "schema_valid": True,
             "semantic_valid": True, "evidence_refs_valid": True, "finish_reason": "stop"}
            for _ in range(3)
        ],
    ]
    report = candidate_cap_report(rows, required_trials=3)
    assert report["chosen_cap"] == 512
    assert report["caps"]["350"]["technically_acceptable"] is False
    assert report["caps"]["512"]["technically_acceptable"] is True


def test_benchmark_summary_is_research_only_and_cannot_publish():
    rows = [
        {"arm": "V2_EQUIVALENT", "archived_snapshot_id": "s1", "latency_ms": 47_000,
         "schema_valid": True, "semantic_valid": True, "evidence_refs_valid": True,
         "status": "VALID",
         "assessment": "support", "target_outcome": "Home", "completion_tokens": 5785,
         "reasoning_tokens": 5282, "finish_reason": "stop", "production_effect": False},
        {"arm": "V3", "archived_snapshot_id": "s1", "physical_max_tokens": 512,
         "latency_ms": 2_000, "schema_valid": True, "semantic_valid": True,
         "status": "VALID",
         "evidence_refs_valid": True, "assessment": "support", "target_outcome": "Home",
         "completion_tokens": 120, "reasoning_tokens": 0, "finish_reason": "stop",
         "production_effect": False},
    ]
    summary = research_benchmark_summary(rows)
    assert summary["research_only"] is True
    assert summary["production_mutations"] == 0
    assert summary["agreement"]["assessment_rate"] == 1.0
    assert summary["agreement"]["target_outcome_rate"] == 1.0


def test_invalid_benchmark_row_with_production_effect_fails_closed():
    with pytest.raises(ValueError, match="BENCHMARK_PRODUCTION_EFFECT_FORBIDDEN"):
        research_benchmark_summary([{"arm": "V3", "production_effect": True}])


def test_v3_candidate_keeps_v2_schema_evidence_refs_and_blinds_economics(monkeypatch):
    from backend.services import llm_service

    captured: dict = {}
    snapshot = {
        "evidence_snapshot_id": "snapshot-1",
        "prediction_as_of": "2026-08-12T10:00:00+00:00",
        "feature_snapshot_version": "prediction_features_v1",
        "mode": "grounded_context_v2",
        "odds_mode": "blinded",
        "items": [
            {
                "evidence_id": "evidence-xg", "semantic_type": "xg_metric",
                "category": "raw", "value": 1.4, "availability_status": "available",
                "quality_status": "valid", "observed_at": "2026-08-12T09:00:00+00:00",
                "valid_at": "2026-08-12T09:00:00+00:00", "expires_at": None,
                "model_usage_role": "CORROBORATIVE_MODEL_INPUT",
            },
            {
                "evidence_id": "evidence-rest", "semantic_type": "fatigue_metric",
                "category": "derived", "value": 6, "availability_status": "available",
                "quality_status": "valid", "observed_at": "2026-08-12T09:00:00+00:00",
                "valid_at": "2026-08-12T09:00:00+00:00", "expires_at": None,
                "model_usage_role": "CORROBORATIVE_MODEL_INPUT",
            },
            {
                "evidence_id": "secret-odds", "semantic_type": "odds_quote",
                "category": "raw", "value": {"home": 9.87654321},
                "availability_status": "available", "quality_status": "valid",
                "observed_at": "2026-08-12T09:00:00+00:00",
                "valid_at": "2026-08-12T09:00:00+00:00", "expires_at": None,
                "model_usage_role": "ECONOMIC_HIDDEN",
            },
        ],
        "prompt_evidence_ids": ["evidence-xg", "evidence-rest"],
        "raw_evidence_items": ["evidence-xg", "secret-odds"],
        "derived_evidence_items": ["evidence-rest"],
        "context_only_items": [],
    }
    response = {
        "subject_id": "candidate-1", "evidence_snapshot_id": "snapshot-1",
        "assessment": "support", "target_outcome": "Home",
        "reason_codes": ["TEAM_ATTACKING_STRENGTH", "FATIGUE_CONTEXT"],
        "claims": [
            {"claim_code": "TEAM_ATTACKING_STRENGTH", "direction": "supports",
             "evidence_ids": ["evidence-xg"]},
            {"claim_code": "FATIGUE_CONTEXT", "direction": "supports",
             "evidence_ids": ["evidence-rest"]},
        ],
        "analysis": "Grounded corroborative support.",
    }

    def fake_chat(**kwargs):
        captured.update(kwargs)
        return json.dumps(response), None

    monkeypatch.setattr(llm_service, "chat_structured_logprobs", fake_chat)
    monkeypatch.setattr(llm_service, "get_last_request_metadata", lambda: {
        "thinking_type": "disabled", "max_tokens": 512, "response_format": "json_object",
    })
    monkeypatch.setattr(llm_service, "get_last_response_metadata", lambda: {
        "provider": "deepseek", "response_model": "deepseek-v4-flash",
        "system_fingerprint": "fp-test", "completion_tokens": 120, "reasoning_tokens": 0,
    })
    result = llm_service._candidate_shadow_assessment(
        candidate={
            "subject_id": "candidate-1", "selection": "Home", "market": "1x2_context",
            "odds": 9.87654321, "python_expected_return": 8.7654321,
        },
        evidence_snapshot=snapshot, use_case="1x2_context", model="deepseek-v4-flash",
        priority="P3", generation_policy={
            "temperature": 0.1, "top_p": 0.9, "physical_max_tokens": 512,
            "allow_thinking": False, "allow_strict_tool": False,
            "purpose": "latency_benchmark_v3", "runtime_authorization": "RESEARCH_SHADOW_ONLY",
            "production_assignment_allowed": False,
        },
    )

    assert result["validation_status"] == "VALID"
    assert result["raw"]["claims"][0]["evidence_ids"] == ["evidence-xg"]
    assert captured["allow_thinking"] is False
    assert captured["allow_strict_tool"] is False
    prompt = captured["messages"][1]["content"]
    assert "secret-odds" not in prompt
    assert "9.87654321" not in prompt
    assert "8.7654321" not in prompt
