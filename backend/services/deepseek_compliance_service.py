"""Persistence wrapper for Case 7 compliance snapshots."""
from __future__ import annotations

from typing import Any, Mapping

from backend.models.database import DeploymentComplianceAudit


def persist_compliance_audit(db, snapshot: Mapping[str, Any]) -> None:
    """Append a configured scope result; never changes prediction/treatment state."""
    db.add(DeploymentComplianceAudit(
        deployment_scope=str(snapshot["deployment_scope"]), jurisdiction=snapshot.get("jurisdiction"),
        provider=str(snapshot.get("provider") or "deepseek"), provider_terms_version=snapshot.get("provider_terms_version"),
        internal_policy_version=snapshot.get("internal_policy_version"), approval_id=snapshot.get("approval_id"),
        disclosure_version=snapshot.get("disclosure_version"), public_branding_mode=snapshot.get("public_branding_mode"),
        execution_capability_status=snapshot.get("execution_capability_status"),
        deepseek_policy_effect_allowed=bool(snapshot.get("deepseek_policy_effect_allowed")),
        statuses_json=list(snapshot.get("statuses") or []), treatment_id=snapshot.get("treatment_id"),
    ))
