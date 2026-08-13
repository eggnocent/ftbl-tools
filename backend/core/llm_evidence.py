"""Strict, point-in-time evidence contracts for shadow DeepSeek signals.

This is the single seam between prediction data and LLM decision support.  Its
small interface builds an immutable evidence snapshot and validates structured
claims against it; callers never need to reimplement temporal, provenance, or
semantic checks.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any


VALID_AVAILABILITY = {"available", "unavailable", "unknown", "not_applicable"}
VALID_QUALITY = {"valid", "stale", "invalid"}
VALID_CATEGORIES = {"raw", "derived"}
VALID_LINEUP_CERTAINTY = {"confirmed", "probable", "stale", "unknown", "not_applicable"}
VALID_DIRECTIONS = {"supports", "opposes", "mixed"}
CLAIM_REGISTRY_VERSION = "evidence_claim_registry_v1"
ATOMIC_CLAIM_CONTRACT_VERSION = "atomic_semantic_claim_v1"
COMPACT_ATOMIC_CLAIM_CONTRACT_VERSION = "compact_atomic_semantic_claim_v1"
GROUNDED_CONTEXT_V2 = "grounded_context_v2"
MODEL_USAGE_ROLES = frozenset({
    "NOVEL_CONTEXT", "CORROBORATIVE_MODEL_INPUT", "ECONOMIC_HIDDEN", "UNAVAILABLE",
})

# Point-in-time contract for sources that can enter a historical DeepSeek
# treatment.  This is intentionally conservative: mutable TeamStats has no
# universal observation timestamp, so its values are unavailable in strict
# replay unless an immutable source contract supplies one.  No database update
# time, ingestion time, current time, or kickoff time is substituted.
FEATURE_REGISTRY: dict[str, dict[str, Any]] = {
    "stats.home.xg": {"source": "team_stats", "mutable": True, "requires_observed_at": True, "historical_safe": False, "already_used_by_python_model": True, "fallback_policy": "omit_if_provenance_unknown"},
    "stats.away.xg": {"source": "team_stats", "mutable": True, "requires_observed_at": True, "historical_safe": False, "already_used_by_python_model": True, "fallback_policy": "omit_if_provenance_unknown"},
    "stats.home.xga": {"source": "team_stats", "mutable": True, "requires_observed_at": True, "historical_safe": False, "already_used_by_python_model": True, "fallback_policy": "omit_if_provenance_unknown"},
    "stats.away.xga": {"source": "team_stats", "mutable": True, "requires_observed_at": True, "historical_safe": False, "already_used_by_python_model": True, "fallback_policy": "omit_if_provenance_unknown"},
    "schedule.*": {"source": "match_history", "mutable": False, "requires_observed_at": True, "historical_safe": True, "already_used_by_python_model": True, "fallback_policy": "omit_if_provenance_unknown"},
    "lineup.*": {"source": "lineup_provider", "mutable": True, "requires_observed_at": True, "historical_safe": False, "already_used_by_python_model": False, "fallback_policy": "omit_if_provenance_unknown"},
    "odds.*": {"source": "odds_quote", "mutable": True, "requires_observed_at": True, "historical_safe": False, "already_used_by_python_model": True, "fallback_policy": "exclude_candidate_if_provenance_unknown"},
    "fixture.kickoff": {"source": "fixture", "mutable": False, "requires_observed_at": False, "historical_safe": True, "already_used_by_python_model": False, "fallback_policy": "available"},
    "result.final_score": {"source": "settlement", "mutable": False, "requires_observed_at": False, "historical_safe": False, "already_used_by_python_model": False, "fallback_policy": "never_pre_match"},
}


def feature_contract(path: str) -> dict[str, Any]:
    """Return the declared provenance contract (supports dotted wildcards)."""
    if path in FEATURE_REGISTRY:
        return dict(FEATURE_REGISTRY[path])
    for pattern, contract in FEATURE_REGISTRY.items():
        if pattern.endswith(".*") and path.startswith(pattern[:-1]):
            return dict(contract)
    return {"source": "unknown", "mutable": True, "requires_observed_at": True,
            "historical_safe": False, "already_used_by_python_model": False,
            "fallback_policy": "omit_if_provenance_unknown"}

# Registry is intentionally declarative.  A claim has no authority unless its
# code, use-case, evidence semantics, and minimum evidence count all match.
CLAIM_REGISTRY: dict[str, dict[str, Any]] = {
    "TEAM_ATTACKING_STRENGTH": {
        "use_cases": {"1x2_context", "ah_candidate", "ou_candidate"},
        "min_evidence": 1,
        "semantic_types": {"xg_metric", "attack_metric", "lineup_status", "derived_attack_metric"},
        "derived_allowed": True,
    },
    "TEAM_DEFENSIVE_WEAKNESS": {
        "use_cases": {"1x2_context", "ah_candidate", "ou_candidate"},
        "min_evidence": 1,
        "semantic_types": {"xga_metric", "shots_allowed", "defensive_absence", "lineup_status"},
        "derived_allowed": True,
    },
    "LINEUP_AVAILABILITY_RISK": {
        "use_cases": {"1x2_context", "ah_candidate", "ou_candidate"},
        "min_evidence": 1,
        "semantic_types": {"lineup_status", "injury_status", "defensive_absence"},
        "derived_allowed": False,
    },
    "FATIGUE_CONTEXT": {
        "use_cases": {"1x2_context", "ah_candidate", "ou_candidate"},
        "min_evidence": 1,
        "semantic_types": {"fatigue_metric", "schedule_metric"},
        "derived_allowed": True,
    },
    "LOW_SCORING_CONTEXT": {
        "use_cases": {"ou_candidate"},
        "min_evidence": 1,
        "semantic_types": {"tempo_metric", "weather_context", "derived_defensive_metric"},
        "derived_allowed": True,
    },
    "MARKET_PRICE_CONTEXT": {
        "use_cases": {"ah_candidate", "ou_candidate"},
        "min_evidence": 1,
        "semantic_types": {"odds_quote"},
        "derived_allowed": False,
    },
}


class EvidenceValidationError(ValueError):
    """Stable fail-closed evidence status consumable by audit/evaluation."""


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        value = value.isoformat()
    if not isinstance(value, str):
        raise EvidenceValidationError("EVIDENCE_INVALID")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EvidenceValidationError("EVIDENCE_INVALID") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _value_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "float"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, tuple)):
        return "list"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def build_evidence_snapshot(
    *,
    prediction_as_of: str | datetime,
    evidence_specs: list[dict[str, Any]],
    feature_snapshot_version: str = "prediction_features_v1",
    mode: str = "full",
    odds_mode: str = "include",
    historical_strict: bool = False,
) -> dict[str, Any]:
    """Construct an immutable point-in-time snapshot from typed evidence specs.

    Existing live sources that lack a provider timestamp are explicitly marked
    as observed at the prediction capture.  Historical replay is stricter: a
    missing source timestamp becomes ``unknown`` and cannot support a claim.
    """
    as_of = _iso(prediction_as_of)
    if mode not in {"full", "context_only", GROUNDED_CONTEXT_V2} or odds_mode not in {"include", "blinded"}:
        raise EvidenceValidationError("EVIDENCE_INVALID")
    staged: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for raw in evidence_specs:
        path = raw.get("path")
        if not isinstance(path, str) or not path or path in seen_paths:
            raise EvidenceValidationError("EVIDENCE_INVALID")
        seen_paths.add(path)
        contract = feature_contract(path)
        category = str(raw.get("category") or "raw")
        availability = str(raw.get("availability_status") or ("available" if raw.get("value") is not None else "unavailable"))
        quality = str(raw.get("quality_status") or "valid")
        if category not in VALID_CATEGORIES or availability not in VALID_AVAILABILITY or quality not in VALID_QUALITY:
            raise EvidenceValidationError("EVIDENCE_INVALID")
        observed_at = _iso(raw.get("observed_at")) if raw.get("observed_at") else None
        if observed_at is None:
            if historical_strict:
                availability = "unknown"
            else:
                observed_at = as_of
        valid_at = _iso(raw.get("valid_at")) if raw.get("valid_at") else observed_at
        expires_at = _iso(raw.get("expires_at")) if raw.get("expires_at") else None
        certainty = str(raw.get("lineup_certainty") or "not_applicable")
        if certainty not in VALID_LINEUP_CERTAINTY:
            raise EvidenceValidationError("EVIDENCE_INVALID")
        if certainty == "stale":
            quality = "stale"
        if raw.get("value") is None and availability == "available":
            availability = "unavailable"
        staged.append({
            "path": path,
            "value": raw.get("value"),
            "value_type": raw.get("value_type") or _value_type(raw.get("value")),
            "semantic_type": str(raw.get("semantic_type") or "unknown"),
            "category": category,
            "source": str(raw.get("source") or "unknown"),
            "observed_at": observed_at,
            "valid_at": valid_at,
            "expires_at": expires_at,
            "quality_status": quality,
            "availability_status": availability,
            "lineup_certainty": certainty,
            # Source registry is the conservative default.  A caller may make
            # an item more restrictive, but omission must never relabel a known
            # Python input as novel context.
            "already_used_by_python_model": bool(
                contract.get("already_used_by_python_model", False)
                or raw.get("already_used_by_python_model", False)
            ),
            "provenance_contract": contract,
            "feature_version": raw.get("feature_version"),
            "derived_from_paths": list(raw.get("derived_from_paths") or []),
            "conflict_group": raw.get("conflict_group"),
            "polarity": raw.get("polarity"),
        })
    base_id = _hash({
        "prediction_as_of": as_of,
        "feature_snapshot_version": feature_snapshot_version,
        "mode": mode,
        "odds_mode": odds_mode,
        "historical_strict": historical_strict,
        "items": staged,
    })
    by_path: dict[str, str] = {}
    items: list[dict[str, Any]] = []
    for item in staged:
        item = dict(item)
        item["snapshot_id"] = base_id
        item["derived_from"] = [by_path[path] for path in item.pop("derived_from_paths") if path in by_path]
        if item["category"] == "derived" and (not item["feature_version"] or not item["derived_from"]):
            item["quality_status"] = "invalid"
        item["evidence_id"] = _hash({key: value for key, value in item.items() if key != "evidence_id"})
        by_path[item["path"]] = item["evidence_id"]
        items.append(item)
    as_of_dt = _dt(as_of)
    for item in items:
        status = _item_status(item, as_of_dt)
        if status is not None:
            role = "UNAVAILABLE"
        elif odds_mode == "blinded" and item["semantic_type"] == "odds_quote":
            role = "ECONOMIC_HIDDEN"
        elif item["already_used_by_python_model"]:
            role = "CORROBORATIVE_MODEL_INPUT"
        else:
            role = "NOVEL_CONTEXT"
        item["model_usage_role"] = role
    prompt_ids = [
        item["evidence_id"] for item in items
        if item["availability_status"] == "available"
        and item["quality_status"] == "valid"
        and _item_status(item, as_of_dt) is None
        and (mode != "context_only" or not item["already_used_by_python_model"])
        and (odds_mode != "blinded" or item["semantic_type"] != "odds_quote")
        and item["model_usage_role"] not in {"ECONOMIC_HIDDEN", "UNAVAILABLE"}
    ]
    return {
        "evidence_snapshot_id": base_id,
        "prediction_as_of": as_of,
        "feature_snapshot_version": feature_snapshot_version,
        "mode": mode,
        "odds_mode": odds_mode,
        "items": items,
        "prompt_evidence_ids": prompt_ids,
        "raw_evidence_items": [item["evidence_id"] for item in items if item["category"] == "raw"],
        "derived_evidence_items": [item["evidence_id"] for item in items if item["category"] == "derived"],
        "context_only_items": [item["evidence_id"] for item in items if item["model_usage_role"] == "NOVEL_CONTEXT"],
    }


def evidence_for_prompt(snapshot: dict[str, Any], *, use_case: str) -> list[dict[str, Any]]:
    """Return only valid, allowed EvidenceItems, retaining their IDs and types."""
    allowed_types = set().union(*(
        spec["semantic_types"] for spec in CLAIM_REGISTRY.values() if use_case in spec["use_cases"]
    ))
    ids = set(snapshot.get("prompt_evidence_ids") or [])
    return [
        item for item in snapshot.get("items") or []
        if item.get("evidence_id") in ids and item.get("semantic_type") in allowed_types
    ]


def evidence_sufficiency(
    snapshot: dict[str, Any], *, use_case: str, min_items: int = 2,
    min_semantic_categories: int = 2,
) -> dict[str, Any]:
    """Describe whether a V2 prompt has enough grounded, PIT-valid diversity.

    Counts are computed only from the exact prompt-visible EvidenceItems.  This
    means stale/lookahead data and odds-hidden economic fields can never make a
    provider call eligible merely because they exist in the immutable snapshot.
    """
    items = evidence_for_prompt(snapshot, use_case=use_case)
    novel = sum(1 for item in items if item.get("model_usage_role") == "NOVEL_CONTEXT")
    corroborative = sum(
        1 for item in items if item.get("model_usage_role") == "CORROBORATIVE_MODEL_INPUT"
    )
    categories = sorted({str(item.get("semantic_type")) for item in items if item.get("semantic_type")})
    reason = None
    if len(items) < int(min_items):
        reason = "EVIDENCE_INSUFFICIENT_ITEMS"
    elif len(categories) < int(min_semantic_categories):
        reason = "EVIDENCE_INSUFFICIENT_CATEGORIES"
    regime = "novel_context_present" if novel else "corroborative_only" if corroborative else "unavailable"
    return {
        "provider_eligible": reason is None,
        "reason": reason,
        "grounded_evidence_count": len(items),
        "novel_evidence_count": novel,
        "corroborative_evidence_count": corroborative,
        "evidence_categories": categories,
        "mutation_cap_basis": "NOVEL_CONTEXT_PRESENT" if novel else "CORROBORATIVE_ONLY" if corroborative else "UNAVAILABLE",
        "evidence_regime": regime,
    }


def evidence_snapshot_pit_status(snapshot: dict[str, Any], *, use_case: str) -> dict[str, Any]:
    """Validate that every prompt-visible item is truly usable at prediction time.

    The snapshot builder normally guarantees this.  The explicit check keeps
    persisted/replayed mirror inputs fail-closed if their prompt ID list is
    corrupted or was produced by an older contract.
    """
    as_of = _dt(snapshot.get("prediction_as_of"))
    if as_of is None:
        return {"pit_valid": False, "reason": "PIT_PREDICTION_AS_OF_INVALID", "invalid_ids": []}
    items = {str(item.get("evidence_id")): item for item in snapshot.get("items") or []}
    invalid: list[dict[str, str]] = []
    for evidence_id in snapshot.get("prompt_evidence_ids") or []:
        item = items.get(str(evidence_id))
        status = "EVIDENCE_MISSING" if item is None else _item_status(item, as_of)
        if status is None and item.get("model_usage_role") in {"ECONOMIC_HIDDEN", "UNAVAILABLE"}:
            status = "EVIDENCE_HIDDEN_OR_UNAVAILABLE"
        if status is None and snapshot.get("odds_mode") == "blinded" \
                and item.get("semantic_type") == "odds_quote":
            status = "ODDS_LEAKAGE"
        if status:
            invalid.append({"evidence_id": str(evidence_id), "status": status})
    # Ensure the allowed use-case projection cannot silently omit a forged
    # prompt ID and still pass the minimum-count check.
    allowed_ids = {str(item.get("evidence_id")) for item in evidence_for_prompt(snapshot, use_case=use_case)}
    prompt_ids = {str(value) for value in snapshot.get("prompt_evidence_ids") or []}
    for evidence_id in sorted(prompt_ids - allowed_ids):
        if not any(entry["evidence_id"] == evidence_id for entry in invalid):
            invalid.append({"evidence_id": evidence_id, "status": "EVIDENCE_SEMANTIC_NOT_ALLOWED"})
    return {
        "pit_valid": not invalid,
        "reason": invalid[0]["status"] if invalid else None,
        "invalid_ids": invalid,
    }


def allowed_claim_codes(use_case: str) -> list[str]:
    """Claim vocabulary exposed to the LLM for one bounded use case."""
    return sorted(code for code, rule in CLAIM_REGISTRY.items() if use_case in rule["use_cases"])


def evidence_subject(item: dict[str, Any]) -> str:
    """Derive the canonical home/away/match subject from an evidence path.

    Subject is prompt metadata, not a new evidence fact.  It is computed from
    the immutable feature path and never guessed from free text or values.
    """
    explicit = item.get("subject")
    if explicit in {"home", "away", "match"}:
        return str(explicit)
    parts = str(item.get("path") or "").split(".")
    if "home" in parts:
        return "home"
    if "away" in parts:
        return "away"
    return "match"


def atomic_claim_registry(use_case: str) -> dict[str, dict[str, Any]]:
    """Machine-readable producer view projected from ``CLAIM_REGISTRY``.

    This deliberately does not create a second taxonomy.  The canonical claim
    codes and semantic sets remain the same objects consumed by
    :func:`validate_claim_assessment`; V3.1 merely exposes them to the model.
    """
    return {
        code: {
            "allowed_semantics": sorted(rule["semantic_types"]),
            "min_evidence": int(rule["min_evidence"]),
            "derived_allowed": bool(rule["derived_allowed"]),
            "allowed_subjects": ["home", "away", "match"],
        }
        for code, rule in sorted(CLAIM_REGISTRY.items())
        if use_case in rule["use_cases"]
    }


def compact_semantic_evidence(snapshot: dict[str, Any], *, use_case: str) -> list[dict[str, Any]]:
    """Minimal prompt view with semantic/subject hints and no hidden economics."""
    return [
        {
            "evidence_id": item["evidence_id"],
            "semantic": item["semantic_type"],
            "subject": evidence_subject(item),
            "role": item["model_usage_role"],
            "value": item["value"],
        }
        for item in evidence_for_prompt(snapshot, use_case=use_case)
    ]


def atomic_claim_schema(use_case: str) -> dict[str, Any]:
    """V3.1 provider schema; canonical semantic validation still runs after parse."""
    claim_codes = allowed_claim_codes(use_case)
    return {
        "type": "object",
        "properties": {
            "subject_id": {"type": "string"},
            "evidence_snapshot_id": {"type": "string"},
            "assessment": {"type": "string", "enum": ["support", "oppose", "neutral", "unavailable"]},
            "target_outcome": {"type": "string", "enum": ["Home", "Draw", "Away"]},
            "reason_codes": {"type": "array", "items": {"type": "string", "enum": claim_codes}},
            "claims": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "claim_type": {"type": "string", "enum": claim_codes},
                    "subject": {"type": "string", "enum": ["home", "away", "match"]},
                    "evidence_ids": {"type": "array", "items": {"type": "string"}},
                    "direction": {"type": "string", "enum": sorted(VALID_DIRECTIONS)},
                    "summary": {"type": "string", "maxLength": 160},
                },
                "required": ["claim_type", "subject", "evidence_ids", "direction", "summary"],
                "additionalProperties": False,
            }},
            "analysis": {"type": "string", "maxLength": 240},
        },
        "required": [
            "subject_id", "evidence_snapshot_id", "assessment", "target_outcome",
            "reason_codes", "claims", "analysis",
        ],
        "additionalProperties": False,
    }


def compact_atomic_claim_schema(use_case: str) -> dict[str, Any]:
    """V3.2 minimal provider output; provenance stays request-bound externally."""
    claim_codes = allowed_claim_codes(use_case)
    return {
        "type": "object",
        "properties": {
            "assessment": {
                "type": "string", "enum": ["support", "oppose", "neutral", "unavailable"],
            },
            "target_outcome": {"type": "string", "enum": ["Home", "Draw", "Away"]},
            "claims": {
                "type": "array", "maxItems": 3,
                "items": {
                    "type": "object",
                    "properties": {
                        "claim_type": {"type": "string", "enum": claim_codes},
                        "subject": {"type": "string", "enum": ["home", "away", "match"]},
                        "evidence_ids": {"type": "array", "items": {"type": "string"}},
                        "direction": {"type": "string", "enum": ["supports", "opposes"]},
                    },
                    "required": ["claim_type", "subject", "evidence_ids", "direction"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["assessment", "target_outcome", "claims"],
        "additionalProperties": False,
    }


def validate_atomic_claim_assessment(
    payload: Any,
    *,
    subject_id: str,
    evidence_snapshot: dict[str, Any],
    use_case: str,
    target_outcome: str | None = None,
) -> dict[str, Any]:
    """Validate V3.1 atomics, then delegate semantics to the canonical validator.

    The projection renames fields and drops explanatory metadata only.  It does
    not reassign claim types, evidence IDs, directions, subjects, or infer model
    intent; semantic mismatch therefore remains a hard invalid result.
    """
    required = {
        "subject_id", "evidence_snapshot_id", "assessment", "target_outcome",
        "reason_codes", "claims", "analysis",
    }
    if not isinstance(payload, dict) or set(payload) != required:
        raise EvidenceValidationError("EVIDENCE_INVALID")
    if not isinstance(payload.get("analysis"), str) or len(payload["analysis"]) > 240:
        raise EvidenceValidationError("EVIDENCE_INVALID")
    items = {str(item.get("evidence_id")): item for item in evidence_snapshot.get("items") or []}
    canonical_claims: list[dict[str, Any]] = []
    provider_claims: list[dict[str, Any]] = []
    subject_checks: list[tuple[str, set[str]]] = []
    for claim in payload.get("claims") or []:
        claim_required = {"claim_type", "subject", "evidence_ids", "direction", "summary"}
        if not isinstance(claim, dict) or set(claim) != claim_required:
            raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
        claim_type = claim.get("claim_type")
        subject = claim.get("subject")
        evidence_ids = claim.get("evidence_ids")
        summary = claim.get("summary")
        if claim_type not in allowed_claim_codes(use_case) or subject not in {"home", "away", "match"}:
            raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
        if not isinstance(summary, str) or not summary.strip() or len(summary) > 160:
            raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
        if not isinstance(evidence_ids, list) or not evidence_ids or len(evidence_ids) != len(set(evidence_ids)):
            raise EvidenceValidationError("EVIDENCE_INSUFFICIENT")
        referenced_subjects: set[str] = set()
        for evidence_id in evidence_ids:
            item = items.get(str(evidence_id))
            if item is None:
                # Canonical validator uses the same mismatch status.  Fail here
                # only so subject checks never operate on an unknown item.
                raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
            referenced_subjects.add(evidence_subject(item))
        subject_checks.append((str(subject), referenced_subjects))
        canonical_claims.append({
            "claim_code": claim_type,
            "direction": claim.get("direction"),
            "evidence_ids": list(evidence_ids),
        })
        provider_claims.append(dict(claim))
    canonical_payload = {
        "subject_id": payload.get("subject_id"),
        "evidence_snapshot_id": payload.get("evidence_snapshot_id"),
        "assessment": payload.get("assessment"),
        "target_outcome": payload.get("target_outcome"),
        "reason_codes": payload.get("reason_codes"),
        "claims": canonical_claims,
        "analysis": payload.get("analysis"),
    }
    validated = validate_claim_assessment(
        canonical_payload, subject_id=subject_id, evidence_snapshot=evidence_snapshot,
        use_case=use_case, target_outcome=target_outcome,
    )
    # Canonical semantic compatibility is deliberately evaluated first, so a
    # mixed xG/xGA attack claim retains the established CLAIM_MISMATCH status.
    # Subject is an additional V3.1 constraint, never a replacement validator.
    for subject, referenced_subjects in subject_checks:
        if subject in {"home", "away"}:
            if not referenced_subjects <= {subject, "match"}:
                raise EvidenceValidationError("EVIDENCE_CLAIM_SUBJECT_MISMATCH")
        else:
            side_subjects = referenced_subjects & {"home", "away"}
            if len(side_subjects) == 1 and "match" not in referenced_subjects:
                raise EvidenceValidationError("EVIDENCE_CLAIM_SUBJECT_MISMATCH")
    enriched_claims = []
    for provider_claim, canonical_claim in zip(provider_claims, validated["claims"]):
        enriched_claims.append({
            **provider_claim,
            "claim_conflict_status": canonical_claim.get("claim_conflict_status", "NONE"),
        })
    return {
        **payload,
        "claims": enriched_claims,
        "canonical_claims": validated["claims"],
        "policy_eligible": True,
        "claim_contract_version": ATOMIC_CLAIM_CONTRACT_VERSION,
    }


def validate_compact_atomic_claim_assessment(
    payload: Any,
    *,
    subject_id: str,
    evidence_snapshot: dict[str, Any],
    use_case: str,
    target_outcome: str | None = None,
) -> dict[str, Any]:
    """Validate compact V3.2 output through the unchanged atomic authority.

    Request-bound subject/snapshot identity and redundant reason-code fields are
    restored only in the validation envelope.  No claim type, subject,
    direction, or evidence reference is rewritten or inferred.
    """
    required = {"assessment", "target_outcome", "claims"}
    if not isinstance(payload, dict) or set(payload) != required:
        raise EvidenceValidationError("EVIDENCE_INVALID")
    claims = payload.get("claims")
    if not isinstance(claims, list):
        raise EvidenceValidationError("EVIDENCE_INVALID")
    if len(claims) > 3:
        raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
    compact_claim_fields = {"claim_type", "subject", "evidence_ids", "direction"}
    for claim in claims:
        if not isinstance(claim, dict) or set(claim) != compact_claim_fields:
            raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
        if claim.get("direction") not in {"supports", "opposes"}:
            raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
    reason_codes = list(dict.fromkeys(str(claim.get("claim_type")) for claim in claims))
    atomic_payload = {
        "subject_id": subject_id,
        "evidence_snapshot_id": evidence_snapshot.get("evidence_snapshot_id"),
        "assessment": payload.get("assessment"),
        "target_outcome": payload.get("target_outcome"),
        "reason_codes": reason_codes,
        "claims": [
            {
                **claim,
                # Required only by the V3.1 envelope; it is deterministic
                # structural metadata and never provider-authored narrative.
                "summary": str(claim.get("claim_type")),
            }
            for claim in claims
        ],
        "analysis": "",
    }
    validated = validate_atomic_claim_assessment(
        atomic_payload, subject_id=subject_id, evidence_snapshot=evidence_snapshot,
        use_case=use_case, target_outcome=target_outcome,
    )
    return {
        **payload,
        "claims": [dict(claim) for claim in claims],
        "subject_id": subject_id,
        "evidence_snapshot_id": evidence_snapshot.get("evidence_snapshot_id"),
        "reason_codes": reason_codes,
        "canonical_claims": validated["canonical_claims"],
        "policy_eligible": True,
        "claim_contract_version": COMPACT_ATOMIC_CLAIM_CONTRACT_VERSION,
    }


def _item_status(item: dict[str, Any], prediction_as_of: datetime) -> str | None:
    if item.get("availability_status") != "available" or item.get("value") is None:
        return "EVIDENCE_MISSING"
    if item.get("quality_status") == "stale":
        return "EVIDENCE_STALE"
    if item.get("quality_status") != "valid":
        return "EVIDENCE_INVALID"
    observed_at, valid_at, expires_at = _dt(item.get("observed_at")), _dt(item.get("valid_at")), _dt(item.get("expires_at"))
    if observed_at is None or valid_at is None:
        return "EVIDENCE_MISSING"
    if observed_at > prediction_as_of or valid_at > prediction_as_of:
        return "EVIDENCE_LOOKAHEAD_VIOLATION"
    if expires_at is not None and expires_at < prediction_as_of:
        return "EVIDENCE_STALE"
    return None


def validate_claim_assessment(
    payload: Any,
    *,
    subject_id: str,
    evidence_snapshot: dict[str, Any],
    use_case: str,
    target_outcome: str | None = None,
) -> dict[str, Any]:
    """Validate machine-verifiable claims; free text has zero policy authority."""
    required = {"subject_id", "evidence_snapshot_id", "assessment", "claims", "analysis"}
    is_v2 = evidence_snapshot.get("mode") == GROUNDED_CONTEXT_V2
    if is_v2:
        required.update({"target_outcome", "reason_codes"})
    if not isinstance(payload, dict) or set(payload) != required:
        raise EvidenceValidationError("EVIDENCE_INVALID")
    if payload.get("subject_id") != subject_id:
        raise EvidenceValidationError("LLM_CANDIDATE_MISMATCH")
    if payload.get("evidence_snapshot_id") != evidence_snapshot.get("evidence_snapshot_id"):
        raise EvidenceValidationError("EVIDENCE_SNAPSHOT_MISMATCH")
    if payload.get("assessment") not in {"support", "oppose", "neutral", "unavailable"}:
        raise EvidenceValidationError("EVIDENCE_INVALID")
    if not isinstance(payload.get("claims"), list) or not isinstance(payload.get("analysis"), str):
        raise EvidenceValidationError("EVIDENCE_INVALID")
    if is_v2:
        if payload.get("target_outcome") not in {"Home", "Draw", "Away"}:
            raise EvidenceValidationError("EVIDENCE_INVALID")
        if target_outcome and payload.get("target_outcome") != target_outcome:
            raise EvidenceValidationError("LLM_CANDIDATE_MISMATCH")
        reason_codes = payload.get("reason_codes")
        if not isinstance(reason_codes, list) or len(reason_codes) != len(set(reason_codes)):
            raise EvidenceValidationError("EVIDENCE_INVALID")
        if any(code not in allowed_claim_codes(use_case) for code in reason_codes):
            raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
    items = {item.get("evidence_id"): item for item in evidence_snapshot.get("items") or []}
    prompt_ids = set(evidence_snapshot.get("prompt_evidence_ids") or [])
    as_of = _dt(evidence_snapshot.get("prediction_as_of"))
    if as_of is None:
        raise EvidenceValidationError("EVIDENCE_INVALID")
    normalized_claims: list[dict[str, Any]] = []
    for claim in payload["claims"]:
        if not isinstance(claim, dict) or set(claim) != {"claim_code", "direction", "evidence_ids"}:
            raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
        rule = CLAIM_REGISTRY.get(claim.get("claim_code"))
        if rule is None or use_case not in rule["use_cases"] or claim.get("direction") not in VALID_DIRECTIONS:
            raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
        evidence_ids = claim.get("evidence_ids")
        if not isinstance(evidence_ids, list) or len(set(evidence_ids)) < rule["min_evidence"]:
            raise EvidenceValidationError("EVIDENCE_INSUFFICIENT")
        referenced: list[dict[str, Any]] = []
        for evidence_id in evidence_ids:
            if evidence_id not in items:
                raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
            item = items[evidence_id]
            status = _item_status(item, as_of)
            if status:
                raise EvidenceValidationError(status)
            if evidence_id not in prompt_ids:
                # It exists in the immutable snapshot but is withheld by the
                # contract (context-only/odds-blinded); it cannot be smuggled
                # back into a claim.
                raise EvidenceValidationError("EVIDENCE_MISSING")
            if item.get("semantic_type") not in rule["semantic_types"]:
                raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
            if item.get("category") == "derived" and not rule["derived_allowed"]:
                raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
            referenced.append(item)
        groups = {item.get("conflict_group") for item in referenced if item.get("conflict_group")}
        conflict = any(
            item.get("conflict_group") in groups and item.get("polarity") not in {None, referenced[0].get("polarity")}
            for item in items.values()
        )
        normalized_claims.append({**claim, "claim_conflict_status": "CONFLICT_PRESENT" if conflict else "NONE"})
    if payload["assessment"] != "unavailable" and not normalized_claims:
        raise EvidenceValidationError("EVIDENCE_INSUFFICIENT")
    if is_v2 and set(payload["reason_codes"]) != {claim["claim_code"] for claim in normalized_claims}:
        raise EvidenceValidationError("EVIDENCE_CLAIM_MISMATCH")
    return {**payload, "claims": normalized_claims, "policy_eligible": True}
