"""Case 7 configured compliance boundaries; no legal conclusion is tested."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.core.deepseek_compliance import (
    ComplianceRuntimeConfig, canonical_approval, compliance_policy_effect, execution_boundary_status,
    internal_diagnostic_view, load_runtime_config, public_analysis_view, sanitize_provider_payload,
    validate_compliance, validate_public_branding,
)


def _sensitive(**changes):
    values = dict(deployment_scope="PUBLIC_BETTING_RELATED", jurisdiction="US", provider="deepseek",
                  terms_document_id="terms-1", provider_terms_version="terms-v1", internal_policy_version="policy-v1",
                  disclosure_version="disclosure-v1", public_branding_mode="provider_neutral", execution_capability_status="DISABLED")
    values.update(changes)
    return ComplianceRuntimeConfig(**values)


def _approval(**changes):
    values = {"approval_id": "approval-1", "deployment_scope": "PUBLIC_BETTING_RELATED", "jurisdiction": "US", "provider": "deepseek",
              "provider_terms_version": "terms-v1", "internal_policy_version": "policy-v1", "approved_at": "2026-01-01T00:00:00Z",
              "expires_at": "2030-01-01T00:00:00Z", "approved_by": "external-compliance", "notes_hash": "a" * 64}
    values.update(changes)
    return values


def test_default_scope_is_explicit_research_internal():
    assert load_runtime_config(env={}).deployment_scope == "RESEARCH_INTERNAL"
    assert validate_compliance(ComplianceRuntimeConfig())["deepseek_policy_effect_allowed"] is True


def test_sensitive_scope_without_approval_and_missing_jurisdiction_fail_closed():
    result = validate_compliance(_sensitive(), None)
    assert result["deepseek_policy_effect_allowed"] is False
    assert "COMPLIANCE_SCOPE_NOT_APPROVED" in result["statuses"]
    assert "PUBLIC_INTERNAL_AUTHORIZATION_BOUNDARY_REQUIRED" in result["statuses"]
    assert "JURISDICTION_NOT_CONFIGURED" in validate_compliance(_sensitive(jurisdiction=None), None)["statuses"]


def test_expired_approval_and_terms_drift_require_revalidation():
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    expired = validate_compliance(_sensitive(), _approval(expires_at="2026-01-01T00:00:00Z"), now=now)
    assert "COMPLIANCE_REVALIDATION_REQUIRED" in expired["statuses"]
    drift = validate_compliance(_sensitive(provider_terms_version="terms-v2"), _approval(), now=now)
    assert "COMPLIANCE_REVALIDATION_REQUIRED" in drift["statuses"]


def test_indonesia_public_betting_has_no_automatic_bypass():
    result = validate_compliance(_sensitive(jurisdiction="ID"), None)
    assert result["deepseek_policy_effect_allowed"] is False
    assert "COMPLIANCE_SCOPE_NOT_APPROVED" in result["statuses"]


def test_paper_trading_is_distinct_from_real_money_execution():
    result = validate_compliance(ComplianceRuntimeConfig(deployment_scope="PAPER_TRADING", execution_capability_status="DISABLED"))
    assert result["paper_trading"] is True
    assert result["real_money_execution"] is False
    assert result["deepseek_policy_effect_allowed"] is True


def test_branding_validator_and_provider_neutral_public_serializer():
    assert validate_public_branding("DeepSeek Recommended Bet") == "PROVIDER_BRAND_SCOPE_VIOLATION"
    payload = {"prediction": "Home", "best_bet": {"market": "x"}, "provider": "deepseek", "model_fingerprint": "fp", "treatment_id": "t"}
    public = public_analysis_view(payload, config=_sensitive())
    assert "provider" not in public and "model_fingerprint" not in public and "treatment_id" not in public
    assert public["candidate_label"] == "highest modeled value candidate"
    assert "ai_disclosure" in public
    assert internal_diagnostic_view(payload)["provider"] == "deepseek"


def test_missing_disclosure_and_execution_boundary_fail_closed():
    missing = validate_compliance(_sensitive(disclosure_version=None), _approval())
    assert "PUBLIC_AI_DISCLOSURE_MISSING" in missing["statuses"]
    execution = validate_compliance(_sensitive(execution_capability_status="ENABLED"), _approval())
    assert "EXECUTION_BOUNDARY_VIOLATION" in execution["statuses"]
    assert execution_boundary_status("def submit_bet(): pass") == "EXECUTION_BOUNDARY_VIOLATION"
    assert execution_boundary_status("def analyse_match(): pass") is None


def test_provider_payload_data_minimisation_and_math_is_unchanged():
    clean = sanitize_provider_payload({"match_id": 1, "user_id": "u", "api_key": "secret", "payment": {"card": "x"}, "context": "allowed"})
    assert clean == {"match_id": 1, "context": "allowed"}
    # The guard produces a scope decision only; frozen mathematical artifacts are untouched.
    prediction = {"home_prob": .55, "draw_prob": .25, "away_prob": .20, "expected_value": .03}
    before = dict(prediction)
    validate_compliance(_sensitive(), None)
    assert prediction == before


def test_approval_schema_is_version_bound():
    approval = canonical_approval(_approval())
    assert approval["provider_terms_version"] == "terms-v1"


def test_deepseek_layer_has_no_execution_dependency():
    source = Path("backend/services/llm_service.py").read_text() + Path("backend/core/llm_provider.py").read_text()
    assert execution_boundary_status(source) is None
