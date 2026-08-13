"""Fail-closed configuration and identity for the V3.2-512 shadow mirror."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from backend.core.deepseek_compact_candidate import candidate_identity_for_cap, load_compact_candidate_config
from backend.core.llm_evidence import evidence_sufficiency, evidence_snapshot_pit_status


V32_SHADOW_MIRROR_CONFIG_VERSION = "deepseek_v32_shadow_mirror_v1"
V32_SHADOW_MIRROR_TREATMENT_ID = "4211183af9572ad44224584b209c4e1629143a89d822d8247b85f30b98d63f2f"
V32_SHADOW_MIRROR_COLLECTION_VERSION = "v32_shadow_mirror_512_v1"


def _utc(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def load_v32_shadow_mirror_config(
    *, path: str | Path = "config/deepseek_v32_shadow_mirror.json",
) -> dict[str, Any]:
    config = json.loads(Path(path).read_text())
    if config.get("config_version") != V32_SHADOW_MIRROR_CONFIG_VERSION:
        raise ValueError("INVALID_V32_SHADOW_MIRROR_CONFIG_VERSION")
    expected = candidate_identity_for_cap(load_compact_candidate_config(), 512)
    if expected["treatment_id"] != V32_SHADOW_MIRROR_TREATMENT_ID:
        raise ValueError("V32_SHADOW_MIRROR_CODE_IDENTITY_DRIFT")
    if config.get("treatment_id") != expected["treatment_id"]:
        raise ValueError("V32_SHADOW_MIRROR_TREATMENT_MISMATCH")
    if int(config.get("physical_max_tokens") or 0) != 512:
        raise ValueError("V32_SHADOW_MIRROR_REQUIRES_512_TOKENS")
    if config.get("priority") != "P3":
        raise ValueError("V32_SHADOW_MIRROR_REQUIRES_P3")
    if config.get("production_effect") != "NONE" or config.get("shadow_only") is not True:
        raise ValueError("V32_SHADOW_MIRROR_PRODUCTION_EFFECT_FORBIDDEN")
    if int(config.get("minimum_evidence_items") or 0) < 2 \
            or int(config.get("minimum_semantic_categories") or 0) < 2:
        raise ValueError("V32_SHADOW_MIRROR_EVIDENCE_POLICY_WEAKENED")
    if config.get("collection_version") != V32_SHADOW_MIRROR_COLLECTION_VERSION:
        raise ValueError("V32_SHADOW_MIRROR_COLLECTION_VERSION_MISMATCH")
    config["treatment_identity"] = expected
    return config


def collection_active(config: Mapping[str, Any], *, now: datetime | None = None) -> bool:
    if config.get("enabled") is not True:
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    start, end = _utc(config.get("collection_start_at")), _utc(config.get("collection_end_at"))
    return bool((start is None or current >= start) and (end is None or current < end))


def shadow_observation_id(
    prediction_id: str, *, treatment_id: str = V32_SHADOW_MIRROR_TREATMENT_ID,
    collection_version: str = V32_SHADOW_MIRROR_COLLECTION_VERSION,
) -> str:
    if not prediction_id:
        raise ValueError("PREDICTION_ID_REQUIRED_FOR_V32_SHADOW_OBSERVATION")
    return hashlib.sha256(
        f"{prediction_id}:{treatment_id}:{collection_version}".encode("utf-8")
    ).hexdigest()


def evidence_snapshot_hash(snapshot: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(
        dict(snapshot), sort_keys=True, separators=(",", ":"), default=str,
    ).encode("utf-8")).hexdigest()


def mirror_eligibility(snapshot: Mapping[str, Any] | None, *, config: Mapping[str, Any]) -> dict[str, Any]:
    if not snapshot:
        return {"eligible": False, "reason": "EVIDENCE_SNAPSHOT_UNAVAILABLE"}
    if snapshot.get("mode") != "grounded_context_v2" or snapshot.get("odds_mode") != "blinded":
        return {"eligible": False, "reason": "EVIDENCE_CONTRACT_MISMATCH"}
    pit = evidence_snapshot_pit_status(dict(snapshot), use_case="1x2_context")
    if pit["pit_valid"] is not True:
        return {"eligible": False, "reason": pit["reason"], "pit": pit}
    composition = evidence_sufficiency(
        dict(snapshot), use_case="1x2_context",
        min_items=int(config["minimum_evidence_items"]),
        min_semantic_categories=int(config["minimum_semantic_categories"]),
    )
    if composition.get("provider_eligible") is not True:
        return {"eligible": False, "reason": composition.get("reason"), "pit": pit,
                "composition": composition}
    return {"eligible": True, "reason": None, "pit": pit, "composition": composition}
