"""Frozen, observational collection contract for Case 5 DeepSeek research.

This module never selects a market, changes a probability, or transitions a
treatment.  It only decides whether a prediction belongs to a pre-registered
shadow cohort and exposes stable treatment/denominator metadata.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from backend.core.eval.deepseek_case5 import canonical_treatment


COLLECTION_CONFIG_VERSION = "shadow_evidence_collection_v1"
PRIMARY_SIGNAL = "EVIDENCE_GROUNDED_1X2_CONTEXT"
LEGACY_SIGNAL = "LEGACY_UNGROUNDED_TURN1"


def _parse(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _read(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text())


def _identity(spec: Mapping[str, Any]) -> dict[str, Any]:
    # Claim/evidence registry are material experiment inputs.  Canonical Case 5
    # has no separate fields for them, so they are version-bound into the
    # policy identity rather than silently being ignored by the treatment hash.
    policy = "|".join((
        str(spec["policy_version"]),
        f"claim_registry={spec['claim_registry_version']}",
        f"evidence_contract={spec['evidence_contract_version']}",
    ))
    return canonical_treatment(
        provider=str(spec["provider"]), model=str(spec["model"]),
        model_fingerprint=spec.get("model_fingerprint") or "unknown",
        prompt_version=str(spec["prompt_version"]), schema_version=str(spec["schema_version"]),
        policy_version=policy, evidence_mode=str(spec["evidence_mode"]), odds_mode=str(spec["odds_mode"]),
        thinking_mode=spec["thinking_mode"], feature_snapshot_version=str(spec["feature_snapshot_version"]),
        market_policy_version=str(spec["market_policy_version"]), created_at=spec["collection_start_at"],
    )


def load_collection_config(*, path: str | Path | None = None) -> dict[str, Any]:
    path = path or os.getenv("SHADOW_COLLECTION_CONFIG", "config/deepseek_shadow_collection.json")
    config = _read(path)
    if config.get("config_version") != COLLECTION_CONFIG_VERSION:
        raise ValueError("INVALID_SHADOW_COLLECTION_CONFIG_VERSION")
    for name in ("primary_treatment",):
        spec = dict(config.get(name) or {})
        required = {"provider", "model", "prompt_version", "schema_version", "policy_version",
                    "claim_registry_version", "evidence_contract_version", "feature_snapshot_version",
                    "market_policy_version", "evidence_mode", "odds_mode", "thinking_mode", "collection_start_at"}
        missing = sorted(key for key in required if spec.get(key) in (None, ""))
        if missing:
            raise ValueError("INCOMPLETE_SHADOW_COLLECTION_TREATMENT:" + ",".join(missing))
        if spec.get("signal") != PRIMARY_SIGNAL:
            raise ValueError("PRIMARY_SIGNAL_MUST_BE_EVIDENCE_GROUNDED_1X2_CONTEXT")
        identity = _identity(spec)
        expected = spec.get("treatment_id")
        if expected and expected != identity["treatment_id"]:
            raise ValueError("SHADOW_COLLECTION_TREATMENT_ID_MISMATCH")
        spec["treatment_id"] = identity["treatment_id"]
        spec["identity"] = identity
        config[name] = spec
    return config


def collection_assignment(*, match_id: int | str | None, prediction_as_of: str | datetime | None,
                          config: Mapping[str, Any] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Return a deterministic, denominator-preserving assignment decision."""
    config = dict(config or load_collection_config())
    now = now or _now()
    spec = dict(config["primary_treatment"])
    as_of = _parse(prediction_as_of)
    start, end = _parse(spec["collection_start_at"]), _parse(spec.get("collection_end_at"))
    enabled = str(os.getenv("SHADOW_COLLECTION_ENABLED", str(config.get("enabled", False)))).lower() in {"1", "true", "yes"}
    reason = None
    if not enabled: reason = "COLLECTION_DISABLED"
    elif match_id is None: reason = "MATCH_ID_REQUIRED"
    elif as_of is None: reason = "PREDICTION_AS_OF_UNKNOWN"
    elif as_of < start or (end is not None and as_of >= end): reason = "OUTSIDE_COLLECTION_WINDOW"
    assigned = reason is None
    # Assignment is currently 100% primary.  The version/salt are still stored
    # so a future pre-registered comparison arm can be deterministic without
    # mixing this cohort.
    salt = str(config.get("assignment_salt") or spec["treatment_id"])
    bucket = int.from_bytes(hashlib.sha256(f"{salt}:{match_id}".encode()).digest()[:8], "big") % 1_000_000 if match_id is not None else None
    return {
        "assigned": assigned, "assignment_version": str(config.get("assignment_version") or "shadow_collection_assignment_v1"),
        "assignment_salt": salt, "assignment_bucket": bucket, "collection_start_at": start.isoformat(),
        "collection_end_at": end.isoformat() if end else None, "signal": PRIMARY_SIGNAL,
        "policy_effect": "NONE", "rollout": "shadow", "treatment": spec["identity"],
        "reason": reason, "collection_config_version": config["config_version"],
    }


def runtime_identity_status(assignment: Mapping[str, Any], observed: Mapping[str, Any]) -> str | None:
    """Detect configuration/model drift before a row can enter paired analysis."""
    expected = assignment.get("treatment") or {}
    aliases = {"provider": "provider", "model": "model", "prompt_version": "prompt_version",
               "schema_version": "schema_version", "policy_version": "policy_version",
               "evidence_mode": "evidence_mode", "odds_mode": "odds_mode",
               "feature_snapshot_version": "feature_snapshot_version", "market_policy_version": "market_policy_version",
               "thinking_mode": "thinking_mode"}
    for expected_key, observed_key in aliases.items():
        value = observed.get(observed_key)
        if value not in (None, "", "unknown") and str(value) != str(expected.get(expected_key)):
            return "TREATMENT_RUNTIME_IDENTITY_MISMATCH"
    fingerprint = observed.get("model_fingerprint")
    expected_fingerprint = expected.get("model_fingerprint")
    # A provider-supplied fingerprint is material.  An "unknown" frozen value
    # is allowed only while the provider itself cannot expose one; otherwise a
    # new treatment is required instead of silently inheriting the old cohort.
    if fingerprint not in (None, "", "unknown") and str(expected_fingerprint) != str(fingerprint):
        return "TREATMENT_RUNTIME_IDENTITY_MISMATCH"
    return None
