"""Pure Phase-5 rollout assignment and paired UEFA lambda construction."""
from __future__ import annotations

import hashlib
import math
import os
from typing import Any, Mapping

from backend.core.prediction.uefa_phase_policy import UefaPhasePolicy


ROLLOUT_STATES = {"SHADOW", "CANARY", "FULL", "KILLED"}


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    to_dict = getattr(value, "to_dict", None)
    return dict(to_dict()) if callable(to_dict) else {}


def assignment_bucket(policy_checksum: str, match_id: int) -> float:
    """Stable percentile used for every retry of the same policy and match."""
    digest = hashlib.sha256(
        f"{str(policy_checksum)}:{int(match_id)}".encode()
    ).digest()
    return (int.from_bytes(digest[:8], byteorder="big") % 1_000_000) / 10_000.0


def _valid_authority(
    authority: Mapping[str, Any], candidate: Mapping[str, Any],
) -> bool:
    return bool(
        str(authority.get("policy_version") or "")
        == str(candidate.get("policy_version") or "")
        and str(authority.get("artifact_version") or "")
        == str(candidate.get("artifact_version") or "")
        and str(authority.get("artifact_checksum") or "")
        == str(candidate.get("artifact_checksum") or "")
    )


def configure_uefa_phase_rollout(
    *,
    match_id: int,
    candidate_policy: Mapping[str, Any] | UefaPhasePolicy,
    control_policy: Mapping[str, Any] | UefaPhasePolicy,
    rollout_authority: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Freeze one CONTROL/PHASE assignment without touching persistence."""
    candidate = _mapping(candidate_policy)
    control = _mapping(control_policy)
    authority = _mapping(rollout_authority)
    reasons = list(candidate.get("reason_codes") or [])
    state = str(authority.get("state") or "SHADOW").upper()
    if state not in ROLLOUT_STATES:
        state = "SHADOW"
        reasons.append("UEFA_PHASE_ROLLOUT_STATE_INVALID")
    bucket = assignment_bucket(
        str(candidate.get("policy_checksum") or ""), int(match_id),
    )
    candidate_ready = bool(
        candidate.get("status") == "ACTIVE"
        and candidate.get("evidence_mode") == "FORWARD_PIT"
        and candidate.get("phase_adjustment_applied") is True
    )
    authority_valid = _valid_authority(authority, candidate)
    assigned = False
    percent = 0.0
    if state == "FULL" and authority_valid and candidate_ready:
        assigned = True
        percent = 100.0
    elif state == "CANARY" and authority_valid and candidate_ready:
        try:
            percent = float(authority.get("canary_percent") or 0.0)
        except (TypeError, ValueError):
            percent = 0.0
        if math.isfinite(percent) and 0.0 < percent <= 10.0:
            assigned = bucket < percent
        else:
            percent = 0.0
            reasons.append("UEFA_PHASE_CANARY_PERCENT_INVALID")
    if not authority_valid and state in {"CANARY", "FULL"}:
        reasons.append("UEFA_PHASE_ROLLOUT_AUTHORITY_DRIFT")
    if state == "KILLED":
        reasons.append("UEFA_PHASE_ROLLOUT_KILLED")
    if os.getenv("UEFA_PHASE_POLICY_KILL_SWITCH", "0").strip().casefold() in {
        "1", "true", "yes", "on",
    }:
        assigned = False
        reasons.append("UEFA_PHASE_POLICY_KILL_SWITCH_ACTIVE")
    if not candidate_ready:
        assigned = False
        reasons.append("UEFA_PHASE_CANDIDATE_NOT_READY")

    selected = candidate if assigned else control
    rollout_status = (
        f"{state}_APPLIED" if assigned
        else "CONTROL_APPLIED" if candidate_ready
        else "CONTROL_FALLBACK"
    )
    payload = {
        **candidate,
        "status": candidate.get("status", "GENERIC_FALLBACK"),
        "rollout_status": rollout_status,
        "effective_arm": "PHASE" if assigned else "CONTROL",
        "configured_authority": authority,
        "assignment": {
            "assigned": assigned,
            "bucket_percent": round(bucket, 4),
            "canary_percent": percent,
            "authority_valid": authority_valid,
        },
        "candidate_policy": candidate,
        "control_policy": control,
        "source_lambda_factors": dict(
            selected.get("source_lambda_factors") or {}
        ),
        "lambda_factors": dict(selected.get("lambda_factors") or {}),
        "one_x_two_prior": dict(selected.get("one_x_two_prior") or {}),
        "btts_logit_delta": float(selected.get("btts_logit_delta") or 0.0),
        "btts_threshold": float(selected.get("btts_threshold") or 50.0),
        "over_2_5_logit_delta": float(
            selected.get("over_2_5_logit_delta") or 0.0
        ),
        "venue_blend": float(selected.get("venue_blend") or 0.0),
        # Structural phase facts remain available to the prompt in CONTROL;
        # only the numeric mutation is governed by the assigned arm.
        "prompt_facts": list(candidate.get("prompt_facts") or []),
        "reason_codes": list(dict.fromkeys(reasons)),
        "production_effect": (
            "PHASE_AND_MARKETS" if assigned else "GENERIC_UEFA_ONLY"
        ),
        "used_for_final_prediction": assigned,
        "phase_adjustment_applied": assigned,
        "evidence_eligible": bool(candidate_ready and authority_valid),
    }
    return payload


def paired_uefa_lambdas(
    base_lambda: Mapping[str, Any], policy: Mapping[str, Any],
) -> dict[str, dict[str, float]]:
    """Build CONTROL and PHASE lambdas from one identical production baseline.

    Venue neutrality is applied at the policy boundary by shrinking both sides
    toward their shared mean.  This replaces the former upstream stats mutation
    and makes the counterfactual auditable and exactly reproducible.
    """
    try:
        home = float(base_lambda["home"])
        away = float(base_lambda["away"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("UEFA_PHASE_BASE_LAMBDA_REQUIRED") from exc
    if not all(math.isfinite(value) and value > 0 for value in (home, away)):
        raise ValueError("UEFA_PHASE_BASE_LAMBDA_INVALID")
    candidate = _mapping(policy.get("candidate_policy")) or dict(policy)
    blend = max(0.0, min(1.0, float(candidate.get("venue_blend") or 0.0)))
    neutral = (home + away) / 2.0
    venue_home = home * (1.0 - blend) + neutral * blend
    venue_away = away * (1.0 - blend) + neutral * blend
    factors = _mapping(candidate.get("lambda_factors"))
    phase_home = venue_home * float(factors.get("home", 1.0))
    phase_away = venue_away * float(factors.get("away", 1.0))

    def bounded(value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("UEFA_PHASE_CANDIDATE_LAMBDA_INVALID")
        return round(max(0.3, min(4.5, value)), 3)

    return {
        "control": {"home": round(home, 3), "away": round(away, 3)},
        "phase": {"home": bounded(phase_home), "away": bounded(phase_away)},
    }


def phase_family(match_state: Mapping[str, Any]) -> str:
    stage = str(match_state.get("stage_code") or "").upper()
    match_format = str(match_state.get("match_format") or "").upper()
    if match_format == "SINGLE_LEG_FINAL":
        return "FINAL"
    if stage == "QUALIFYING":
        return "QUALIFYING"
    if stage == "LEAGUE_PHASE":
        return "LEAGUE"
    if stage == "KNOCKOUT_PHASE":
        return "KNOCKOUT"
    return "UNKNOWN"


__all__ = (
    "ROLLOUT_STATES",
    "assignment_bucket",
    "configure_uefa_phase_rollout",
    "paired_uefa_lambdas",
    "phase_family",
)
