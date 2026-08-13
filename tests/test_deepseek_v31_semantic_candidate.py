"""V3.1 atomic semantic claims: producer refinement, validator unchanged."""
from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.deepseek_latency_candidate import load_latency_candidate_config
from backend.core.deepseek_semantic_candidate import (
    benchmark_summary_v31,
    load_semantic_candidate_config,
)
from backend.core.llm_evidence import (
    CLAIM_REGISTRY,
    EvidenceValidationError,
    atomic_claim_registry,
    compact_semantic_evidence,
    validate_atomic_claim_assessment,
)
from backend.tools.benchmark_deepseek_v31_semantic import _validity as benchmark_validity


ACTIVE_V2 = "477744fd11ccb7fcc15f72a9f3f9b8dce81922a52318142b5bd0ca5ebae14494"
FAILED_V3 = "7895ec8de54981b717d0af4a3a98c93ec36642f7b4497259222ecff6c15dd66a"


def _item(evidence_id: str, path: str, semantic: str, value: float) -> dict:
    return {
        "evidence_id": evidence_id,
        "path": path,
        "semantic_type": semantic,
        "category": "raw",
        "value": value,
        "availability_status": "available",
        "quality_status": "valid",
        "observed_at": "2026-08-12T09:00:00+00:00",
        "valid_at": "2026-08-12T09:00:00+00:00",
        "expires_at": None,
        "model_usage_role": "CORROBORATIVE_MODEL_INPUT",
    }


@pytest.fixture
def snapshot() -> dict:
    items = [
        _item("home-xg", "stats.home.xg", "xg_metric", 1.26),
        _item("away-xg", "stats.away.xg", "xg_metric", 1.11),
        _item("home-xga", "stats.home.xga", "xga_metric", 1.33),
        _item("away-xga", "stats.away.xga", "xga_metric", 0.89),
        _item("secret-odds", "odds.1x2.home", "odds_quote", 1.91),
    ]
    items[-1]["model_usage_role"] = "ECONOMIC_HIDDEN"
    return {
        "evidence_snapshot_id": "snapshot-1",
        "prediction_as_of": "2026-08-12T10:00:00+00:00",
        "feature_snapshot_version": "prediction_features_v1",
        "mode": "grounded_context_v2",
        "odds_mode": "blinded",
        "items": items,
        "prompt_evidence_ids": ["home-xg", "away-xg", "home-xga", "away-xga"],
        "raw_evidence_items": [item["evidence_id"] for item in items],
        "derived_evidence_items": [],
        "context_only_items": [],
    }


def _payload(claims: list[dict]) -> dict:
    return {
        "subject_id": "candidate-1",
        "evidence_snapshot_id": "snapshot-1",
        "assessment": "support",
        "target_outcome": "Home",
        "reason_codes": [claim["claim_type"] for claim in claims],
        "claims": claims,
        "analysis": "Atomic grounded synthesis.",
    }


def _claim(claim_type: str, subject: str, evidence_ids: list[str], direction: str = "supports") -> dict:
    return {
        "claim_type": claim_type,
        "subject": subject,
        "evidence_ids": evidence_ids,
        "direction": direction,
        "summary": "One semantic proposition.",
    }


def test_atomic_registry_is_projection_of_canonical_registry_not_parallel_taxonomy():
    registry = atomic_claim_registry("1x2_context")
    assert set(registry) == {
        code for code, rule in CLAIM_REGISTRY.items() if "1x2_context" in rule["use_cases"]
    }
    assert registry["TEAM_ATTACKING_STRENGTH"]["allowed_semantics"] == sorted(
        CLAIM_REGISTRY["TEAM_ATTACKING_STRENGTH"]["semantic_types"]
    )
    assert "xga_metric" not in registry["TEAM_ATTACKING_STRENGTH"]["allowed_semantics"]
    assert "xga_metric" in registry["TEAM_DEFENSIVE_WEAKNESS"]["allowed_semantics"]


def test_atomic_attack_and_defense_claims_validate_separately(snapshot):
    payload = _payload([
        _claim("TEAM_ATTACKING_STRENGTH", "home", ["home-xg"]),
        _claim("TEAM_DEFENSIVE_WEAKNESS", "away", ["away-xga"]),
    ])
    result = validate_atomic_claim_assessment(
        payload, subject_id="candidate-1", evidence_snapshot=snapshot,
        use_case="1x2_context", target_outcome="Home",
    )
    assert result["policy_eligible"] is True
    assert [claim["claim_type"] for claim in result["claims"]] == [
        "TEAM_ATTACKING_STRENGTH", "TEAM_DEFENSIVE_WEAKNESS",
    ]


def test_attack_claim_cannot_mix_xg_and_xga(snapshot):
    payload = _payload([
        _claim("TEAM_ATTACKING_STRENGTH", "home", ["home-xg", "away-xga"]),
    ])
    with pytest.raises(EvidenceValidationError, match="EVIDENCE_CLAIM_MISMATCH"):
        validate_atomic_claim_assessment(
            payload, subject_id="candidate-1", evidence_snapshot=snapshot,
            use_case="1x2_context", target_outcome="Home",
        )


def test_claim_subject_must_match_evidence_subject(snapshot):
    payload = _payload([
        _claim("TEAM_ATTACKING_STRENGTH", "home", ["away-xg"]),
    ])
    with pytest.raises(EvidenceValidationError, match="EVIDENCE_CLAIM_SUBJECT_MISMATCH"):
        validate_atomic_claim_assessment(
            payload, subject_id="candidate-1", evidence_snapshot=snapshot,
            use_case="1x2_context", target_outcome="Home",
        )


def test_compact_semantic_evidence_has_hints_and_never_contains_odds(snapshot):
    items = compact_semantic_evidence(snapshot, use_case="1x2_context")
    assert items == [
        {"evidence_id": "home-xg", "semantic": "xg_metric", "subject": "home",
         "role": "CORROBORATIVE_MODEL_INPUT", "value": 1.26},
        {"evidence_id": "away-xg", "semantic": "xg_metric", "subject": "away",
         "role": "CORROBORATIVE_MODEL_INPUT", "value": 1.11},
        {"evidence_id": "home-xga", "semantic": "xga_metric", "subject": "home",
         "role": "CORROBORATIVE_MODEL_INPUT", "value": 1.33},
        {"evidence_id": "away-xga", "semantic": "xga_metric", "subject": "away",
         "role": "CORROBORATIVE_MODEL_INPUT", "value": 0.89},
    ]
    assert "secret-odds" not in json.dumps(items)
    assert "1.91" not in json.dumps(items)


def test_v31_identity_is_new_research_shadow_and_generation_bound():
    v3 = load_latency_candidate_config()
    v31 = load_semantic_candidate_config()
    treatment = v31["treatment"]
    extensions = treatment["identity"]["material_extensions"]
    assert v3["treatment"]["treatment_id"] == FAILED_V3
    assert treatment["treatment_id"] not in {ACTIVE_V2, FAILED_V3}
    assert treatment["thinking_mode"] is False
    assert extensions["physical_max_tokens"] == 512
    assert extensions["physical_token_policy_version"] == "critical_context_nonthinking_v1"
    assert extensions["temperature"] == 0.1
    assert extensions["top_p"] == 0.9
    assert extensions["claim_contract_version"] == "atomic_semantic_claim_v1"
    assert v31["runtime_authorization"] == "RESEARCH_SHADOW_ONLY"
    assert v31["production_assignment_allowed"] is False


def test_v31_benchmark_cannot_claim_eligibility_from_one_snapshot():
    rows = [
        {"status": "VALID", "schema_valid": True, "semantic_valid": True,
         "evidence_refs_valid": True, "odds_leakage": False, "finish_reason": "stop",
         "latency_ms": 3000, "completion_tokens": 350, "assessment": "support",
         "target_outcome": "Home", "archived_snapshot_id": "only-one",
         "production_effect": False}
        for _ in range(5)
    ]
    report = benchmark_summary_v31(rows, v2_rows=[{
        "status": "VALID", "assessment": "support", "target_outcome": "Home",
        "archived_snapshot_id": "only-one", "latency_ms": 47050,
        "completion_tokens": 5785, "production_effect": False,
    }])
    assert report["semantic_valid_rate"] == 1.0
    assert report["recommendation"] == "KEEP_V2"
    assert "ARCHIVED_SNAPSHOT_DIVERSITY_BELOW_3" in report["recommendation_reasons"]


def test_v31_producer_sends_atomic_contract_and_exact_generation_policy(monkeypatch, snapshot):
    from backend.services import llm_service

    captured: dict = {}
    response = _payload([
        _claim("TEAM_ATTACKING_STRENGTH", "home", ["home-xg"]),
        _claim("TEAM_DEFENSIVE_WEAKNESS", "away", ["away-xga"]),
    ])

    def fake_chat(**kwargs):
        captured.update(kwargs)
        return json.dumps(response), None

    monkeypatch.setattr(llm_service, "chat_structured_logprobs", fake_chat)
    monkeypatch.setattr(llm_service, "get_last_request_metadata", lambda: {
        "thinking_type": "disabled", "max_tokens": 512,
        "response_format": "json_object", "temperature": 0.1, "top_p": 0.9,
    })
    monkeypatch.setattr(llm_service, "get_last_response_metadata", lambda: {
        "provider": "deepseek", "response_model": "deepseek-v4-flash",
        "system_fingerprint": "fp-test", "completion_tokens": 190,
        "reasoning_tokens": 0, "finish_reason": "stop",
    })

    result = llm_service._candidate_semantic_assessment_v31(
        candidate={
            "subject_id": "candidate-1", "selection": "Home",
            "python_probabilities": {"home": 0.5, "draw": 0.3, "away": 0.2},
            "odds": 9.87654321, "python_expected_return": 8.7654321,
        },
        evidence_snapshot=snapshot, use_case="1x2_context",
        model="deepseek-v4-flash",
    )

    assert result["validation_status"] == "VALID"
    assert result["research_only"] is True
    assert result["production_effect"] is False
    assert captured["allow_thinking"] is False
    assert captured["allow_strict_tool"] is False
    assert captured["options"] == {
        "temperature": 0.1, "top_p": 0.9, "num_predict": 512, "num_ctx": 2048,
    }
    claim_schema = captured["json_schema"]["properties"]["claims"]["items"]
    assert claim_schema["required"] == [
        "claim_type", "subject", "evidence_ids", "direction", "summary",
    ]
    prompt = captured["messages"][1]["content"]
    assert "Each claim is ONE atomic proposition" in prompt
    assert '"semantic":"xg_metric"' in prompt
    assert '"subject":"home"' in prompt
    assert "secret-odds" not in prompt
    assert "9.87654321" not in prompt
    assert "8.7654321" not in prompt


def test_v31_semantic_mismatch_is_rejected_not_rewritten(monkeypatch, snapshot):
    from backend.services import llm_service

    response = _payload([
        _claim("TEAM_ATTACKING_STRENGTH", "home", ["home-xg", "away-xga"]),
    ])
    monkeypatch.setattr(
        llm_service, "chat_structured_logprobs",
        lambda **_kwargs: (json.dumps(response), None),
    )
    monkeypatch.setattr(llm_service, "get_last_request_metadata", lambda: {
        "thinking_type": "disabled", "max_tokens": 512,
    })
    monkeypatch.setattr(llm_service, "get_last_response_metadata", lambda: {
        "provider": "deepseek", "response_model": "deepseek-v4-flash",
        "system_fingerprint": "fp-test", "finish_reason": "stop",
    })

    result = llm_service._candidate_semantic_assessment_v31(
        candidate={"subject_id": "candidate-1", "selection": "Home"},
        evidence_snapshot=snapshot, use_case="1x2_context",
        model="deepseek-v4-flash",
    )

    assert result["validation_status"] == "EVIDENCE_CLAIM_MISMATCH"
    assert result["raw"]["assessment"] == "unavailable"
    assert result["invalid_payload_diagnostic"]["claims"][0]["claim_type"] == (
        "TEAM_ATTACKING_STRENGTH"
    )
    assert result["production_effect"] is False


def test_benchmark_counts_validator_enriched_valid_payload_as_provider_schema_valid(snapshot):
    raw = validate_atomic_claim_assessment(
        _payload([_claim("TEAM_ATTACKING_STRENGTH", "home", ["home-xg"])]),
        subject_id="candidate-1", evidence_snapshot=snapshot,
        use_case="1x2_context", target_outcome="Home",
    )
    validity = benchmark_validity({"validation_status": "VALID", "raw": raw}, {
        "prompt_evidence_ids": ["home-xg", "away-xg", "home-xga", "away-xga"],
        "odds_hidden": True, "candidate": {"selection": "Home"},
        "archived_snapshot_id": "snapshot-1",
    })
    assert validity == {
        "schema_valid": True,
        "semantic_valid": True,
        "evidence_refs_valid": True,
        "claimed_evidence_ids": ["home-xg"],
        "odds_leakage": False,
        "pit_valid": True,
    }
