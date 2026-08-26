"""Pure cross-division lambda counterfactual for domestic-cup research."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import json
import math
import os
from pathlib import Path
from typing import Any, Mapping

from backend.core.math.poisson import _compute_poisson_markets
from backend.core.prediction.domestic_cup_policy import (
    _select_strength_profile,
    _strength_candidate,
)
from backend.services.domestic_cup_input_scope import PredictionInputScope


STRENGTH_SHADOW_POLICY_VERSION = "domestic_cup_strength_shadow_v2"
DEFAULT_ARTIFACT_PATH = (
    Path(__file__).resolve().parents[3]
    / "config"
    / "domestic_cup_profiles_v1.json"
)


def load_strength_artifact(path: str | Path | None = None) -> dict[str, Any]:
    selected = Path(
        path
        or os.getenv("DOMESTIC_CUP_STRENGTH_ARTIFACT", str(DEFAULT_ARTIFACT_PATH))
    ).expanduser()
    if not selected.exists():
        return {
            "coefficient_version": None,
            "status": "INSUFFICIENT_EVIDENCE",
            "beta_per_level": None,
            "reason_codes": ["STRENGTH_ARTIFACT_MISSING"],
        }
    try:
        payload = json.loads(selected.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "coefficient_version": None,
            "status": "INSUFFICIENT_EVIDENCE",
            "beta_per_level": None,
            "reason_codes": [f"STRENGTH_ARTIFACT_INVALID:{type(exc).__name__}"],
        }
    global_profile = dict(dict(payload.get("profiles") or {}).get("global") or {})
    beta = global_profile.get("beta_per_level", payload.get("beta_per_level"))
    try:
        beta_value = float(beta)
    except (TypeError, ValueError):
        beta_value = None
    if beta_value is None or not math.isfinite(beta_value):
        payload["status"] = "INSUFFICIENT_EVIDENCE"
        payload["beta_per_level"] = None
        payload["reason_codes"] = list(dict.fromkeys([
            *(payload.get("reason_codes") or []),
            "STRENGTH_ARTIFACT_BETA_INVALID",
        ]))
    else:
        payload["beta_per_level"] = beta_value
        if global_profile:
            global_profile["beta_per_level"] = beta_value
            payload.setdefault("profiles", {})["global"] = global_profile
    payload["artifact_path"] = str(selected.resolve())
    return payload


def shadow_observation_id(prediction_id: str) -> str:
    import hashlib

    material = f"{STRENGTH_SHADOW_POLICY_VERSION}:{prediction_id}".encode()
    return hashlib.sha256(material).hexdigest()


def _finite_lambda(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def build_strength_shadow(
    *,
    input_scope: PredictionInputScope,
    competition_context: Mapping[str, Any] | None,
    production_poisson: Mapping[str, Any] | None,
    kickoff_at: datetime | None,
    captured_at: datetime,
    artifact: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a detached counterfactual; never mutate production inputs."""
    frozen_poisson = deepcopy(dict(production_poisson or {}))
    config = deepcopy(dict(artifact or load_strength_artifact()))
    context = dict(competition_context or {})
    reasons: list[str] = []

    if not input_scope.domestic_cup:
        reasons.append("NOT_DOMESTIC_CUP")
    if input_scope.mode != "active":
        reasons.append("PARENT_INPUT_SCOPE_NOT_ACTIVE")
    if not input_scope.home.uses_parent_league:
        reasons.append("HOME_PARENT_SCOPE_INELIGIBLE")
    if not input_scope.away.uses_parent_league:
        reasons.append("AWAY_PARENT_SCOPE_INELIGIBLE")
    home_level = input_scope.home.pyramid_level
    away_level = input_scope.away.pyramid_level
    if home_level is None or away_level is None:
        reasons.append("PYRAMID_LEVEL_MISSING")
    division_gap = (
        abs(home_level - away_level)
        if home_level is not None and away_level is not None else None
    )
    if division_gap in (None, 0):
        reasons.append("CROSS_DIVISION_GAP_REQUIRED")
    is_pre_kickoff = bool(kickoff_at and captured_at < kickoff_at)
    if not is_pre_kickoff:
        reasons.append("PRE_KICKOFF_CAPTURE_REQUIRED")

    production_home = _finite_lambda(frozen_poisson.get("lambda_home"))
    production_away = _finite_lambda(frozen_poisson.get("lambda_away"))
    if production_home is None or production_away is None:
        reasons.append("PRODUCTION_LAMBDA_UNAVAILABLE")
    artifact_status = str(config.get("status") or "INSUFFICIENT_EVIDENCE")
    beta = config.get("beta_per_level")
    if artifact_status not in {"RESEARCH_ONLY", "SHADOW"} or beta is None:
        reasons.extend(config.get("reason_codes") or ["STRENGTH_ARTIFACT_NOT_READY"])

    signed_home = (
        away_level - home_level
        if home_level is not None and away_level is not None else None
    )
    signed_away = -signed_home if signed_home is not None else None
    eligible = not reasons
    candidate_lambda = None
    candidate_probabilities = None
    profile_selection = _select_strength_profile(
        input_scope.to_dict(), context, config,
    )
    if eligible:
        candidate_lambda = _strength_candidate(
            {"home": production_home, "away": production_away},
            input_scope.to_dict(),
            config,
            context,
        )
        candidate_home = candidate_lambda["home"]
        candidate_away = candidate_lambda["away"]
        candidate_probabilities = _compute_poisson_markets(
            candidate_home, candidate_away)["p1x2"]

    status = "CAPTURED" if eligible else (
        "INSUFFICIENT_EVIDENCE"
        if any(code.startswith("STRENGTH_ARTIFACT") for code in reasons)
        else "INELIGIBLE"
    )
    return {
        "policy_version": STRENGTH_SHADOW_POLICY_VERSION,
        "coefficient_version": config.get("coefficient_version"),
        "profile_selection": profile_selection,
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
        "features": {
            "competition_key": input_scope.match_competition,
            "season_key": input_scope.season_key,
            "home_parent_competition_key": input_scope.home.competition_key,
            "away_parent_competition_key": input_scope.away.competition_key,
            "home_pyramid_level": home_level,
            "away_pyramid_level": away_level,
            "division_gap": division_gap,
            "signed_gap_home": signed_home,
            "signed_gap_away": signed_away,
            "higher_division_side": context.get("higher_division_side", "UNKNOWN"),
            "venue_mode": context.get("venue_mode", "UNKNOWN"),
            "context_resolution_status": context.get("resolution_status"),
        },
        "production_lambda": (
            {"home": production_home, "away": production_away}
            if production_home is not None and production_away is not None else None
        ),
        "candidate_lambda": candidate_lambda,
        "production_probabilities": deepcopy(frozen_poisson.get("p1x2")),
        "candidate_probabilities": candidate_probabilities,
    }


__all__ = (
    "DEFAULT_ARTIFACT_PATH",
    "STRENGTH_SHADOW_POLICY_VERSION",
    "build_strength_shadow",
    "load_strength_artifact",
    "shadow_observation_id",
)
