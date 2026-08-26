"""Pure domestic-cup match-state counterfactual.

The candidate replaces the legacy knockout-state stage from a captured
pre-state lambda.  It never mutates the published production payload and is
never authorized to select or publish a bet.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any, Mapping

from backend.core.math.poisson import _compute_poisson_markets


MATCH_STATE_SHADOW_POLICY_VERSION = "domestic_cup_match_state_shadow_v1"
DEFAULT_ARTIFACT_PATH = (
    Path(__file__).resolve().parents[3]
    / "config"
    / "domestic_cup_match_state_shadow_v1.json"
)


def load_match_state_artifact(path: str | Path | None = None) -> dict[str, Any]:
    selected = Path(
        path
        or os.getenv("DOMESTIC_CUP_MATCH_STATE_ARTIFACT", str(DEFAULT_ARTIFACT_PATH))
    ).expanduser()
    if not selected.exists():
        return {
            "coefficient_version": None,
            "status": "INSUFFICIENT_EVIDENCE",
            "state_log_effects": {},
            "neutral_log_effects": {},
            "reason_codes": ["MATCH_STATE_ARTIFACT_MISSING"],
        }
    try:
        payload = json.loads(selected.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "coefficient_version": None,
            "status": "INSUFFICIENT_EVIDENCE",
            "state_log_effects": {},
            "neutral_log_effects": {},
            "reason_codes": [f"MATCH_STATE_ARTIFACT_INVALID:{type(exc).__name__}"],
        }
    payload["artifact_path"] = str(selected.resolve())
    if payload.get("production_allowed") is True:
        payload["status"] = "INSUFFICIENT_EVIDENCE"
        payload["reason_codes"] = list(dict.fromkeys([
            *(payload.get("reason_codes") or []),
            "MATCH_STATE_ARTIFACT_PRODUCTION_FLAG_FORBIDDEN",
        ]))
    return payload


def shadow_observation_id(prediction_id: str) -> str:
    material = f"{MATCH_STATE_SHADOW_POLICY_VERSION}:{prediction_id}".encode()
    return hashlib.sha256(material).hexdigest()


def _finite_lambda(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def _effect_pair(value: Any) -> tuple[float, float] | None:
    if not isinstance(value, Mapping):
        return None
    home = value.get("home")
    away = value.get("away")
    try:
        parsed = (float(home), float(away))
    except (TypeError, ValueError):
        return None
    return parsed if all(math.isfinite(item) for item in parsed) else None


def compact_probabilities(markets: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(markets, Mapping):
        return None
    p1x2 = markets.get("p1x2")
    btts = markets.get("p_btts")
    totals = markets.get("ou_table")
    if not isinstance(p1x2, Mapping):
        return None
    return {
        "p1x2": deepcopy(dict(p1x2)),
        "btts": deepcopy(dict(btts)) if isinstance(btts, Mapping) else None,
        "over_2_5": totals.get("2.5") if isinstance(totals, Mapping) else None,
    }


def _market_payload(home: float, away: float) -> dict[str, Any]:
    return compact_probabilities(_compute_poisson_markets(home, away)) or {}


def build_match_state_shadow(
    *,
    match_state: Mapping[str, Any] | None,
    production_poisson: Mapping[str, Any] | None,
    kickoff_at: datetime | None,
    captured_at: datetime,
    artifact: Mapping[str, Any] | None = None,
    capture_mode: str | None = None,
) -> dict[str, Any]:
    """Build a detached candidate from the pre-legacy-state lambda capture."""
    frozen_poisson = deepcopy(dict(production_poisson or {}))
    state = deepcopy(dict(match_state or {}))
    config = deepcopy(dict(artifact or load_match_state_artifact()))
    selected_mode = (
        capture_mode
        or os.getenv("DOMESTIC_CUP_MATCH_STATE_SHADOW_MODE", "capture")
    ).strip().casefold()
    reasons: list[str] = []

    if selected_mode != "capture":
        reasons.append("MATCH_STATE_SHADOW_DISABLED")
    if not state:
        reasons.append("MATCH_STATE_UNAVAILABLE")
    tie_state = str(state.get("tie_state") or "UNKNOWN")
    venue_mode = str(state.get("venue_mode") or "UNKNOWN")
    if tie_state in {"UNKNOWN", "TWO_LEG_SECOND_AGGREGATE_UNAVAILABLE"}:
        reasons.append("MATCH_STATE_TIE_STATE_INELIGIBLE")
    if venue_mode == "UNKNOWN":
        reasons.append("MATCH_STATE_VENUE_INELIGIBLE")
    is_pre_kickoff = bool(kickoff_at and captured_at < kickoff_at)
    if not is_pre_kickoff:
        reasons.append("PRE_KICKOFF_CAPTURE_REQUIRED")

    pre_state = frozen_poisson.get("pre_match_state_lambda")
    if not isinstance(pre_state, Mapping):
        pre_state = {}
    control_home = _finite_lambda(pre_state.get("home"))
    control_away = _finite_lambda(pre_state.get("away"))
    if control_home is None or control_away is None:
        reasons.append("PRE_MATCH_STATE_LAMBDA_UNAVAILABLE")
    published_home = _finite_lambda(frozen_poisson.get("lambda_home"))
    published_away = _finite_lambda(frozen_poisson.get("lambda_away"))

    artifact_status = str(config.get("status") or "INSUFFICIENT_EVIDENCE")
    state_effect = _effect_pair(
        (config.get("state_log_effects") or {}).get(tie_state)
    )
    neutral_effect = _effect_pair(
        (config.get("neutral_log_effects") or {}).get(venue_mode)
    )
    if artifact_status not in {"RESEARCH_ONLY", "SHADOW"}:
        reasons.extend(
            config.get("reason_codes") or ["MATCH_STATE_ARTIFACT_NOT_READY"]
        )
    elif state_effect is None or neutral_effect is None:
        reasons.append("MATCH_STATE_ARTIFACT_FACTOR_MISSING")

    eligible = not reasons
    candidate_lambda = None
    candidate_probabilities = None
    applied_components: list[dict[str, Any]] = []
    control_probabilities = None
    if control_home is not None and control_away is not None:
        control_probabilities = _market_payload(control_home, control_away)
    if eligible and state_effect is not None and neutral_effect is not None:
        total_home = state_effect[0] + neutral_effect[0]
        total_away = state_effect[1] + neutral_effect[1]
        candidate_home = round(max(0.3, min(4.5, control_home * math.exp(total_home))), 3)
        candidate_away = round(max(0.3, min(4.5, control_away * math.exp(total_away))), 3)
        candidate_lambda = {"home": candidate_home, "away": candidate_away}
        candidate_probabilities = _market_payload(candidate_home, candidate_away)
        applied_components = [
            {
                "component": "tie_state",
                "value": tie_state,
                "home_log_effect": state_effect[0],
                "away_log_effect": state_effect[1],
            },
            {
                "component": "venue_mode",
                "value": venue_mode,
                "home_log_effect": neutral_effect[0],
                "away_log_effect": neutral_effect[1],
            },
        ]

    if selected_mode != "capture":
        status = "DISABLED"
    elif artifact_status not in {"RESEARCH_ONLY", "SHADOW"} or any(
        str(code).startswith("MATCH_STATE_ARTIFACT") for code in reasons
    ):
        status = "INSUFFICIENT_EVIDENCE"
    elif not eligible:
        status = "INELIGIBLE"
    elif candidate_lambda == {"home": round(control_home, 3), "away": round(control_away, 3)}:
        status = "REFERENCE_STATE"
    else:
        status = "CAPTURED"

    return {
        "policy_version": MATCH_STATE_SHADOW_POLICY_VERSION,
        "coefficient_version": config.get("coefficient_version"),
        "artifact_status": artifact_status,
        "eligible": eligible,
        "status": status,
        "reason_codes": list(dict.fromkeys(str(code) for code in reasons)),
        "production_effect": "NONE",
        "used_for_final_prediction": False,
        "production_allowed": False,
        "is_pre_kickoff": is_pre_kickoff,
        "captured_at": captured_at.isoformat(),
        "kickoff_at": kickoff_at.isoformat() if kickoff_at else None,
        "state": state,
        "applied_components": applied_components,
        "published_production_lambda": (
            {"home": published_home, "away": published_away}
            if published_home is not None and published_away is not None else None
        ),
        "published_production_probabilities": compact_probabilities(frozen_poisson),
        "control_lambda": (
            {"home": control_home, "away": control_away}
            if control_home is not None and control_away is not None else None
        ),
        "control_probabilities": control_probabilities,
        "candidate_lambda": candidate_lambda,
        "candidate_probabilities": candidate_probabilities,
    }


__all__ = (
    "DEFAULT_ARTIFACT_PATH",
    "MATCH_STATE_SHADOW_POLICY_VERSION",
    "build_match_state_shadow",
    "compact_probabilities",
    "load_match_state_artifact",
    "shadow_observation_id",
)
