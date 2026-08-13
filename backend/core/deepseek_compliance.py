"""Case 7 deployment-scope and public-exposure guardrails.

This is a configured compliance-control layer, not legal advice or a legality
classifier.  It does not change a prediction or economic decision; it only
controls whether DeepSeek policy effect/public presentation is allowed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


DEPLOYMENT_SCOPES = frozenset({"RESEARCH_INTERNAL", "PAPER_TRADING", "PRIVATE_ANALYTICS", "PUBLIC_ANALYTICS", "PUBLIC_BETTING_RELATED"})
SENSITIVE_SCOPES = frozenset({"PUBLIC_ANALYTICS", "PUBLIC_BETTING_RELATED"})
FAIL_CLOSED_STATUSES = frozenset({"COMPLIANCE_SCOPE_NOT_APPROVED", "COMPLIANCE_REVALIDATION_REQUIRED", "PROVIDER_TERMS_VERSION_UNKNOWN", "PROVIDER_BRAND_SCOPE_VIOLATION", "JURISDICTION_NOT_CONFIGURED", "PUBLIC_AI_DISCLOSURE_MISSING", "EXECUTION_BOUNDARY_VIOLATION", "PUBLIC_INTERNAL_AUTHORIZATION_BOUNDARY_REQUIRED"})
_PRIVATE_KEYS = re.compile(r"(?:api[_-]?key|authorization|secret|password|payment|bank|bookmaker[_-]?account|user[_-]?id|email|phone)", re.I)
_DISALLOWED_BRAND = re.compile(r"(?:powered by\s+deepseek(?:\s+betting)?|deepseek\s+(?:best bet|official prediction|recommended bet|approved pick)|partnered with\s+deepseek|certified by\s+deepseek)", re.I)
_INTERNAL_KEYS = frozenset({"provider", "model", "actual_model", "requested_model", "model_fingerprint", "system_fingerprint", "prompt", "messages", "treatment_id", "prompt_version", "schema_version", "policy_version", "llm_runtime", "provider_debug", "api_key", "authorization", "paper_trading_experiment", "production_canary"})


def _read_json(path: str | Path, fallback: Mapping[str, Any]) -> dict[str, Any]:
    file = Path(path)
    return json.loads(file.read_text()) if file.exists() else dict(fallback)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: str | None) -> datetime | None:
    if not value: return None
    try: return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError: return None


@dataclass(frozen=True)
class ComplianceRuntimeConfig:
    deployment_scope: str = "RESEARCH_INTERNAL"
    jurisdiction: str | None = None
    provider: str = "deepseek"
    terms_document_id: str | None = None
    provider_terms_version: str | None = None
    provider_terms_last_reviewed_at: str | None = None
    provider_terms_review_due_at: str | None = None
    internal_policy_version: str | None = None
    public_branding_mode: str = "provider_neutral"
    disclosure_version: str | None = None
    execution_capability_status: str = "DISABLED"

    @property
    def sensitive(self) -> bool:
        return self.deployment_scope in SENSITIVE_SCOPES


def load_runtime_config(*, env: Mapping[str, str] | None = None, terms_path: str | Path = "config/deepseek_provider_policy.json",
                        disclosure_path: str | Path = "config/public_ai_disclosure.json") -> ComplianceRuntimeConfig:
    # An explicit empty mapping is used by tests/diagnostics to validate the
    # documented safe defaults.  Do not silently replace it with process
    # environment (which may intentionally run PAPER_TRADING).
    env = os.environ if env is None else env
    scope = str(env.get("DEPLOYMENT_SCOPE", "RESEARCH_INTERNAL")).upper()
    if scope not in DEPLOYMENT_SCOPES: raise ValueError(f"INVALID_DEPLOYMENT_SCOPE:{scope}")
    terms = _read_json(terms_path, {})
    disclosure = _read_json(disclosure_path, {})
    return ComplianceRuntimeConfig(
        deployment_scope=scope, jurisdiction=(env.get("DEPLOYMENT_JURISDICTION") or None),
        provider=str(terms.get("provider") or "deepseek"), terms_document_id=terms.get("terms_document_id"),
        provider_terms_version=terms.get("provider_terms_version"),
        provider_terms_last_reviewed_at=terms.get("provider_terms_last_reviewed_at"),
        provider_terms_review_due_at=terms.get("provider_terms_review_due_at"),
        internal_policy_version=terms.get("internal_policy_version"),
        public_branding_mode=str(env.get("PUBLIC_BRANDING_MODE", terms.get("public_branding_mode", "provider_neutral"))),
        disclosure_version=disclosure.get("disclosure_version"),
        execution_capability_status=str(env.get("EXECUTION_CAPABILITY_STATUS", "DISABLED")),
    )


def canonical_approval(data: Mapping[str, Any]) -> dict[str, Any]:
    fields = ("approval_id", "deployment_scope", "jurisdiction", "provider", "provider_terms_version", "internal_policy_version", "approved_at", "expires_at", "approved_by", "notes_hash")
    missing = [field for field in fields if data.get(field) in (None, "")]
    if missing: raise ValueError("INCOMPLETE_COMPLIANCE_APPROVAL:" + ",".join(missing))
    out = {field: str(data[field]) for field in fields}
    if out["provider"] != "deepseek": raise ValueError("APPROVAL_PROVIDER_MISMATCH")
    return out


def load_approval(path: str | Path | None = None, *, env: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    env = os.environ if env is None else env; artifact = path or env.get("COMPLIANCE_APPROVAL_ARTIFACT")
    if not artifact: return None
    return canonical_approval(_read_json(artifact, {}))


def validate_compliance(config: ComplianceRuntimeConfig, approval: Mapping[str, Any] | None = None,
                        *, now: datetime | None = None) -> dict[str, Any]:
    """Return explicit status; sensitive scopes are fail-closed, research is not."""
    now = now or _utc_now(); statuses: list[str] = []
    if config.execution_capability_status != "DISABLED": statuses.append("EXECUTION_BOUNDARY_VIOLATION")
    if config.public_branding_mode != "provider_neutral" and config.sensitive: statuses.append("PROVIDER_BRAND_SCOPE_VIOLATION")
    if config.sensitive and not config.jurisdiction: statuses.append("JURISDICTION_NOT_CONFIGURED")
    if config.sensitive and not config.provider_terms_version: statuses.append("PROVIDER_TERMS_VERSION_UNKNOWN")
    if config.sensitive and not config.disclosure_version: statuses.append("PUBLIC_AI_DISCLOSURE_MISSING")
    # This repository has no formal authenticated internal/admin boundary yet.
    # Do not let a valid terms artifact accidentally expose provider-backed
    # diagnostics to the public before that separate governance work exists.
    if config.sensitive: statuses.append("PUBLIC_INTERNAL_AUTHORIZATION_BOUNDARY_REQUIRED")
    due = _parse(config.provider_terms_review_due_at)
    if config.sensitive and due and due < now: statuses.append("COMPLIANCE_REVALIDATION_REQUIRED")
    if config.sensitive:
        if approval is None:
            statuses.append("COMPLIANCE_SCOPE_NOT_APPROVED")
        else:
            try:
                artifact = canonical_approval(approval)
                expired = (_parse(artifact["expires_at"]) or now) <= now
                drift = any((artifact[key] != str(getattr(config, key))) for key in ("deployment_scope", "jurisdiction", "provider", "provider_terms_version", "internal_policy_version"))
                if expired or drift: statuses.append("COMPLIANCE_REVALIDATION_REQUIRED")
            except ValueError:
                statuses.append("COMPLIANCE_SCOPE_NOT_APPROVED")
    # Indonesia gets no automatic bypass. A complete, valid external artifact
    # above is still required; this layer makes no legal conclusion.
    if config.deployment_scope == "PUBLIC_BETTING_RELATED" and (config.jurisdiction or "").upper() == "ID" and approval is None:
        if "COMPLIANCE_SCOPE_NOT_APPROVED" not in statuses: statuses.append("COMPLIANCE_SCOPE_NOT_APPROVED")
    blocked = any(status in FAIL_CLOSED_STATUSES for status in statuses)
    return {"deployment_scope": config.deployment_scope, "jurisdiction": config.jurisdiction,
            "provider": config.provider, "provider_terms_version": config.provider_terms_version,
            "internal_policy_version": config.internal_policy_version, "approval_id": (approval or {}).get("approval_id"),
            "disclosure_version": config.disclosure_version, "public_branding_mode": config.public_branding_mode,
            "execution_capability_status": config.execution_capability_status, "statuses": sorted(set(statuses)),
            "deepseek_policy_effect_allowed": not blocked, "public_exposure_allowed": not blocked and config.sensitive,
            "paper_trading": config.deployment_scope == "PAPER_TRADING", "real_money_execution": False}


def startup_validation() -> dict[str, Any]:
    config = load_runtime_config(); result = validate_compliance(config, load_approval())
    # Invalid sensitive deployments intentionally do not crash the analytical
    # engine. Runtime callers use the explicit disabled result instead.
    return result


def compliance_policy_effect() -> dict[str, Any]:
    result = startup_validation()
    return {"policy_effect": "TREATMENT_ALLOWED" if result["deepseek_policy_effect_allowed"] else "PYTHON_ONLY",
            "reason": None if result["deepseek_policy_effect_allowed"] else (result["statuses"][0] if result["statuses"] else "COMPLIANCE_SCOPE_NOT_APPROVED"),
            "compliance": result}


def validate_public_branding(value: Any) -> str | None:
    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    return "PROVIDER_BRAND_SCOPE_VIOLATION" if _DISALLOWED_BRAND.search(text) else None


def sanitize_provider_payload(value: Any) -> Any:
    """Data minimisation for provider-bound metadata; match/context stays intact."""
    if isinstance(value, Mapping):
        return {key: sanitize_provider_payload(item) for key, item in value.items() if not _PRIVATE_KEYS.search(str(key))}
    if isinstance(value, list): return [sanitize_provider_payload(item) for item in value]
    return value


def public_analysis_view(payload: Mapping[str, Any], *, config: ComplianceRuntimeConfig | None = None) -> dict[str, Any]:
    """Provider-neutral public projection; internal diagnostics never leak by default."""
    config = config or load_runtime_config()
    public = {key: value for key, value in payload.items() if key not in _INTERNAL_KEYS}
    public = sanitize_provider_payload(public)
    if "best_bet" in public and config.sensitive:
        public["top_model_candidate"] = public.pop("best_bet")
        public["candidate_label"] = "highest modeled value candidate"
    disclosure = _read_json("config/public_ai_disclosure.json", {})
    if config.sensitive:
        public["ai_disclosure"] = {"version": disclosure.get("disclosure_version"), "text": disclosure.get("public_text")}
    if validate_public_branding(public):
        return {"status": "PROVIDER_BRAND_SCOPE_VIOLATION", "ai_disclosure": public.get("ai_disclosure")}
    return public


def internal_diagnostic_view(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Explicitly separate authorized diagnostic representation from public view."""
    return dict(payload)


def execution_boundary_status(module_source: str) -> str | None:
    forbidden = ("place_bet(", "submit_bet(", "withdraw(", "deposit(", "wagering_account", "bookmaker_execution")
    return "EXECUTION_BOUNDARY_VIOLATION" if any(token in module_source.lower() for token in forbidden) else None


def compliance_audit_snapshot(*, treatment_id: str | None = None) -> dict[str, Any]:
    result = startup_validation()
    return {**result, "treatment_id": treatment_id, "audit_at": _utc_now().isoformat(),
            "notes": "Configured compliance control; not a legal conclusion."}
