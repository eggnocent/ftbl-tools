"""Canonical domestic-cup prediction policy.

The module owns candidate construction and publication authority behind one
pure interface.  Database persistence and operator governance are adapters at
separate seams; callers only supply frozen point-in-time inputs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import math
import os
from typing import Any, Mapping

from backend.core.math.ensemble import (
    _compute_ensemble_markets,
    compact_market_probabilities,
)


DOMESTIC_CUP_POLICY_VERSION = "domestic_cup_policy_v3"
_POLICY_MANIFEST = {
    "version": DOMESTIC_CUP_POLICY_VERSION,
    "arms": ["CONTROL", "STRENGTH", "MATCH_STATE", "JOINT"],
    "lambda_bounds": [0.3, 4.5],
    "component_order": ["strength", "match_state"],
    "evidence_mode_gate": "exact_forward_pit",
    "market_engine": "production_ensemble_v1",
    "market_model_context_gate": "exact_production_context_v1",
    "strength_profile_fallback": ["competition", "format_family", "global", "control"],
    "assignment_hash": "domestic_cup_policy_v2_stable",
}
DOMESTIC_CUP_POLICY_CHECKSUM = hashlib.sha256(
    json.dumps(_POLICY_MANIFEST, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


@dataclass(frozen=True)
class DomesticCupPolicyDecision:
    match_id: int
    policy_version: str
    policy_checksum: str
    status: str
    effective_arm: str
    configured_authority: Mapping[str, Any]
    assignment: Mapping[str, Any]
    input_scope: Mapping[str, Any]
    match_state: Mapping[str, Any]
    legacy_published_lambda: Mapping[str, float]
    candidate_lambdas: Mapping[str, Mapping[str, float] | None]
    candidate_probabilities: Mapping[str, Mapping[str, Any] | None]
    published_lambda: Mapping[str, float]
    published_probabilities: Mapping[str, Any]
    profile_selection: Mapping[str, Any] = field(default_factory=dict)
    applied_components: tuple[str, ...] = ()
    artifact_versions: Mapping[str, str | None] = field(default_factory=dict)
    reason_codes: tuple[str, ...] = ()
    production_effect: str = "NONE"
    used_for_final_prediction: bool = False
    is_pre_kickoff: bool = False
    captured_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_id": self.match_id,
            "policy_version": self.policy_version,
            "policy_checksum": self.policy_checksum,
            "status": self.status,
            "effective_arm": self.effective_arm,
            "configured_authority": dict(self.configured_authority),
            "assignment": dict(self.assignment),
            "input_scope": dict(self.input_scope),
            "match_state": dict(self.match_state),
            "legacy_published_lambda": dict(self.legacy_published_lambda),
            "candidate_lambdas": dict(self.candidate_lambdas),
            "candidate_probabilities": dict(self.candidate_probabilities),
            "published_lambda": dict(self.published_lambda),
            "published_probabilities": dict(self.published_probabilities),
            "profile_selection": dict(self.profile_selection),
            "applied_components": list(self.applied_components),
            "artifact_versions": dict(self.artifact_versions),
            "reason_codes": list(self.reason_codes),
            "production_effect": self.production_effect,
            "used_for_final_prediction": self.used_for_final_prediction,
            "is_pre_kickoff": self.is_pre_kickoff,
            "captured_at": self.captured_at.isoformat() if self.captured_at else None,
        }


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    to_dict = getattr(value, "to_dict", None)
    return dict(to_dict()) if callable(to_dict) else {}


def _lambda_pair(value: Mapping[str, Any] | None) -> dict[str, float] | None:
    raw = dict(value or {})
    try:
        pair = {"home": float(raw["home"]), "away": float(raw["away"])}
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(item) and item > 0 for item in pair.values()):
        return None
    return pair


def _bounded(value: float) -> float:
    return round(max(0.3, min(4.5, value)), 3)


def _market_model_context_valid(
    value: Mapping[str, Any] | None,
    scope: Mapping[str, Any],
) -> bool:
    """Require the exact metadata consumed by the production ensemble."""
    if not isinstance(value, Mapping):
        return False
    required = {
        "var_home", "var_away", "n_matches", "is_cup", "is_nt", "match_league",
    }
    if not required.issubset(value):
        return False
    if value.get("is_cup") is not True or value.get("is_nt") is not False:
        return False
    expected_league = str(scope.get("match_competition") or "").strip().casefold()
    actual_league = str(value.get("match_league") or "").strip().casefold()
    if not expected_league or actual_league != expected_league:
        return False
    for key in ("var_home", "var_away"):
        raw = value.get(key)
        if raw is None:
            continue
        try:
            parsed = float(raw)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(parsed) or parsed < 0:
            return False
    raw_matches = value.get("n_matches")
    if raw_matches is not None:
        try:
            parsed_matches = float(raw_matches)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(parsed_matches) or parsed_matches < 0:
            return False
    return True


def _probabilities(
    pair: Mapping[str, float] | None,
    market_context: Mapping[str, Any],
) -> dict[str, Any] | None:
    if pair is None:
        return None
    markets = _compute_ensemble_markets(
        pair["home"],
        pair["away"],
        market_context.get("var_home"),
        market_context.get("var_away"),
        is_cup=bool(market_context.get("is_cup")),
        n_matches=market_context.get("n_matches"),
        is_nt=bool(market_context.get("is_nt")),
        match_league=market_context.get("match_league"),
    )
    return compact_market_probabilities(
        markets,
        market_context=market_context,
    )


def _profile_eligible(value: Mapping[str, Any] | None) -> bool:
    profile = _mapping(value)
    return bool(
        profile.get("eligible") is True
        and str(profile.get("status") or "").upper() in {
            "READY", "RESEARCH_ONLY", "SHADOW",
        }
    )


def _select_strength_profile(
    scope: Mapping[str, Any],
    state: Mapping[str, Any],
    artifact: Mapping[str, Any],
) -> dict[str, Any]:
    profiles = _mapping(artifact.get("profiles"))
    competition_profiles = _mapping(profiles.get("competitions"))
    family_profiles = _mapping(profiles.get("format_families"))
    competition = str(scope.get("match_competition") or "").strip()
    family = str(
        state.get("format_family") or scope.get("format_family") or ""
    ).strip()
    candidates = (
        ("COMPETITION", competition, competition_profiles.get(competition)),
        ("FORMAT_FAMILY", family, family_profiles.get(family)),
        ("GLOBAL", "GLOBAL", profiles.get("global")),
    )
    for level, key, raw in candidates:
        if key and _profile_eligible(raw):
            profile = _mapping(raw)
            try:
                beta = float(profile["beta_per_level"])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(beta):
                return {
                    "status": "SELECTED",
                    "level": level,
                    "profile_key": str(profile.get("profile_key") or key),
                    "competition_key": competition or None,
                    "format_family": family or None,
                    "beta_per_level": beta,
                    "effects": _mapping(profile.get("effects")),
                }
    try:
        legacy_beta = float(artifact["beta_per_level"])
    except (KeyError, TypeError, ValueError):
        legacy_beta = math.nan
    if not profiles and math.isfinite(legacy_beta):
        return {
            "status": "SELECTED",
            "level": "LEGACY_GLOBAL",
            "profile_key": "LEGACY_GLOBAL",
            "competition_key": competition or None,
            "format_family": family or None,
            "beta_per_level": legacy_beta,
            "effects": {},
        }
    return {
        "status": "CONTROL_FALLBACK",
        "level": "CONTROL",
        "profile_key": None,
        "competition_key": competition or None,
        "format_family": family or None,
        "reason_codes": ["DOMESTIC_CUP_STRENGTH_PROFILE_UNAVAILABLE"],
    }


def _profile_effects(
    selection: Mapping[str, Any], state: Mapping[str, Any],
) -> tuple[float, float]:
    configured = _mapping(selection.get("effects"))
    keys: list[str] = []
    if state.get("venue_mode") == "NEUTRAL":
        keys.append("neutral")
    if state.get("tie_format") == "TWO_LEG":
        keys.append("two_leg")
    if state.get("leg_number") == 2:
        keys.append("second_leg")
    home = away = 0.0
    for key in keys:
        effect = _mapping(configured.get(key))
        try:
            home += float(effect.get("home", 0.0))
            away += float(effect.get("away", 0.0))
        except (TypeError, ValueError):
            continue
    return home, away


def _strength_candidate(
    base: Mapping[str, float] | None,
    scope: Mapping[str, Any],
    artifact: Mapping[str, Any],
    state: Mapping[str, Any] | None = None,
) -> dict[str, float] | None:
    if base is None or artifact.get("status") not in {"RESEARCH_ONLY", "SHADOW"}:
        return None
    try:
        home_level = int(_mapping(scope.get("home")).get("pyramid_level"))
        away_level = int(_mapping(scope.get("away")).get("pyramid_level"))
    except (KeyError, TypeError, ValueError):
        return None
    selection = _select_strength_profile(scope, _mapping(state), artifact)
    try:
        beta = float(selection["beta_per_level"])
    except (KeyError, TypeError, ValueError):
        return None
    if home_level == away_level or not math.isfinite(beta):
        return None
    home_effect, away_effect = _profile_effects(selection, _mapping(state))
    return {
        "home": _bounded(base["home"] * math.exp(
            beta * (away_level - home_level) + home_effect
        )),
        "away": _bounded(base["away"] * math.exp(
            beta * (home_level - away_level) + away_effect
        )),
    }


def _state_effect(
    state: Mapping[str, Any], artifact: Mapping[str, Any],
) -> tuple[float, float] | None:
    if artifact.get("status") not in {"RESEARCH_ONLY", "SHADOW"}:
        return None
    tie = _mapping(artifact.get("state_log_effects")).get(state.get("tie_state"))
    venue = _mapping(artifact.get("neutral_log_effects")).get(state.get("venue_mode"))
    try:
        home = float(_mapping(tie)["home"]) + float(_mapping(venue)["home"])
        away = float(_mapping(tie)["away"]) + float(_mapping(venue)["away"])
    except (KeyError, TypeError, ValueError):
        return None
    return (home, away) if math.isfinite(home) and math.isfinite(away) else None


def _state_candidate(
    base: Mapping[str, float] | None,
    state: Mapping[str, Any],
    artifact: Mapping[str, Any],
) -> dict[str, float] | None:
    effect = _state_effect(state, artifact)
    if base is None or effect is None:
        return None
    return {
        "home": _bounded(base["home"] * math.exp(effect[0])),
        "away": _bounded(base["away"] * math.exp(effect[1])),
    }


def _bucket_percent(match_id: int) -> float:
    digest = hashlib.sha256(
        f"domestic_cup_policy_v2:{int(match_id)}".encode()
    ).digest()
    return (int.from_bytes(digest[:8], byteorder="big") % 1_000_000) / 10_000.0


def _authority_valid(
    component: str,
    config: Mapping[str, Any],
    artifact_versions: Mapping[str, str | None],
) -> bool:
    if config.get("policy_checksum") != DOMESTIC_CUP_POLICY_CHECKSUM:
        return False
    expected = _mapping(config.get("artifact_versions"))
    required = (
        ("strength", "match_state") if component == "joint" else (component,)
    )
    return all(
        artifact_versions.get(key) is not None
        and expected.get(key) == artifact_versions.get(key)
        for key in required
    )


def _assigned(
    component: str,
    config: Mapping[str, Any],
    match_id: int,
    artifact_versions: Mapping[str, str | None],
) -> bool:
    state = str(config.get("state") or "SHADOW").upper()
    if state not in {"CANARY", "FULL"}:
        return False
    if not _authority_valid(component, config, artifact_versions):
        return False
    if state == "FULL":
        return True
    try:
        percent = float(config.get("canary_percent", 0.0))
    except (TypeError, ValueError):
        return False
    if not math.isfinite(percent) or not 0.0 < percent <= 10.0:
        return False
    starts = {"strength": 0.0, "match_state": 10.0, "joint": 20.0}
    bucket = _bucket_percent(match_id)
    return starts[component] <= bucket < starts[component] + percent


def evaluate_domestic_cup_policy(
    *,
    match_id: int,
    kickoff_at: datetime | None,
    captured_at: datetime,
    input_scope: Mapping[str, Any] | Any,
    match_state: Mapping[str, Any] | Any,
    pre_match_state_lambda: Mapping[str, Any] | None,
    legacy_published_lambda: Mapping[str, Any] | None,
    strength_artifact: Mapping[str, Any] | None,
    match_state_artifact: Mapping[str, Any] | None,
    rollout_authority: Mapping[str, Any] | None,
    market_model_context: Mapping[str, Any] | None = None,
) -> DomesticCupPolicyDecision:
    """Build every candidate but publish only an explicitly authorized arm."""
    scope = _mapping(input_scope)
    state = _mapping(match_state)
    legacy = _lambda_pair(legacy_published_lambda) or {"home": 1.3, "away": 1.3}
    pre_state = _lambda_pair(pre_match_state_lambda)
    strength_config = dict(strength_artifact or {})
    state_config = dict(match_state_artifact or {})
    authority = dict(rollout_authority or {})
    market_context_valid = _market_model_context_valid(market_model_context, scope)
    market_context = dict(market_model_context or {})

    profile_selection = _select_strength_profile(scope, state, strength_config)
    strength = _strength_candidate(legacy, scope, strength_config, state)
    match_state_candidate = _state_candidate(pre_state, state, state_config)
    joint_strength = _strength_candidate(pre_state, scope, strength_config, state)
    joint = _state_candidate(joint_strength, state, state_config)
    candidates = {
        "control": legacy,
        "strength": strength,
        "match_state": match_state_candidate,
        "joint": joint,
    }
    probabilities = (
        {
            key: _probabilities(value, market_context)
            for key, value in candidates.items()
        }
        if market_context_valid
        else {key: None for key in candidates}
    )

    artifact_versions = {
        "strength": strength_config.get("coefficient_version"),
        "match_state": state_config.get("coefficient_version"),
    }
    is_pre_kickoff = bool(kickoff_at and captured_at < kickoff_at)
    assignment = {
        component: _assigned(
            component,
            _mapping(authority.get(component)),
            int(match_id),
            artifact_versions,
        )
        for component in ("strength", "match_state", "joint")
    }
    reasons: list[str] = []
    if profile_selection.get("level") in {"FORMAT_FAMILY", "GLOBAL"}:
        reasons.append("DOMESTIC_CUP_PROFILE_POOLED_FALLBACK")
    if profile_selection.get("level") == "CONTROL":
        reasons.extend(profile_selection.get("reason_codes") or [])
    if os.getenv("DOMESTIC_CUP_KILL_SWITCH", "0").strip().lower() in {
        "1", "true", "yes", "on",
    }:
        assignment = {key: False for key in assignment}
        reasons.append("DOMESTIC_CUP_POLICY_KILL_SWITCH_ACTIVE")
    if not is_pre_kickoff:
        assignment = {key: False for key in assignment}
        reasons.append("DOMESTIC_CUP_POLICY_PRE_KICKOFF_REQUIRED")
    if not market_context_valid:
        assignment = {key: False for key in assignment}
        reasons.append("DOMESTIC_CUP_MARKET_MODEL_CONTEXT_REQUIRED")

    format_runtime_eligible = bool(
        state.get("format_resolution_status") == "READY"
        and state.get("format_evidence_mode") == "FORWARD_PIT"
    )
    strength_runtime_eligible = bool(
        scope.get("domestic_cup") is True
        and str(scope.get("mode") or "").casefold() == "active"
        and _mapping(scope.get("home")).get("scope_source") == "PARENT_LEAGUE"
        and _mapping(scope.get("away")).get("scope_source") == "PARENT_LEAGUE"
        and scope.get("evidence_mode") == "FORWARD_PIT"
        and market_context_valid
        and strength is not None
        and format_runtime_eligible
        and state.get("parent_resolution_status") == "READY"
    )
    state_runtime_eligible = bool(
        state.get("resolution_status") == "READY"
        and state.get("evidence_mode") == "FORWARD_PIT"
        and format_runtime_eligible
        and market_context_valid
        and match_state_candidate is not None
    )
    if not format_runtime_eligible and any(
        candidate is not None for candidate in (strength, match_state_candidate)
    ):
        reasons.append("DOMESTIC_CUP_FORMAT_FORWARD_EVIDENCE_REQUIRED")
    if scope.get("evidence_mode") != "FORWARD_PIT" and strength is not None:
        reasons.append("DOMESTIC_CUP_STRENGTH_FORWARD_EVIDENCE_REQUIRED")
    if (
        match_state_candidate is not None
        and (
            state.get("evidence_mode") != "FORWARD_PIT"
            or state.get("resolution_status") != "READY"
        )
    ):
        reasons.append("DOMESTIC_CUP_MATCH_STATE_FORWARD_EVIDENCE_REQUIRED")
    if (
        scope.get("evidence_mode") == "RECONSTRUCTED"
        or state.get("evidence_mode") == "RECONSTRUCTED"
    ):
        reasons.append("DOMESTIC_CUP_POLICY_RECONSTRUCTED_DIAGNOSTIC")
    if assignment["strength"] and not strength_runtime_eligible:
        assignment["strength"] = False
        reasons.append("DOMESTIC_CUP_STRENGTH_FORWARD_EVIDENCE_REQUIRED")
    if assignment["match_state"] and not state_runtime_eligible:
        assignment["match_state"] = False
        reasons.append("DOMESTIC_CUP_MATCH_STATE_FORWARD_EVIDENCE_REQUIRED")
    if assignment["joint"] and not (
        strength_runtime_eligible and state_runtime_eligible and joint is not None
    ):
        assignment["joint"] = False
        reasons.append("DOMESTIC_CUP_JOINT_FORWARD_EVIDENCE_REQUIRED")
    if assignment["strength"] and assignment["match_state"] and not assignment["joint"]:
        assignment["strength"] = False
        assignment["match_state"] = False
        reasons.append("DOMESTIC_CUP_JOINT_AUTHORITY_REQUIRED")

    selected = "CONTROL"
    if assignment["joint"] and joint is not None:
        selected = "JOINT"
    elif assignment["strength"] and strength is not None:
        selected = "STRENGTH"
    elif assignment["match_state"] and match_state_candidate is not None:
        selected = "MATCH_STATE"
    selected_key = selected.casefold()
    published = candidates[selected_key] or legacy
    used = selected != "CONTROL"
    applied = {
        "CONTROL": (),
        "STRENGTH": ("strength",),
        "MATCH_STATE": ("match_state",),
        "JOINT": ("strength", "match_state"),
    }[selected]
    if not used:
        reasons.append("DOMESTIC_CUP_POLICY_SHADOW_NO_PRODUCTION_EFFECT")

    return DomesticCupPolicyDecision(
        match_id=int(match_id),
        policy_version=DOMESTIC_CUP_POLICY_VERSION,
        policy_checksum=DOMESTIC_CUP_POLICY_CHECKSUM,
        status=(
            f"{str(_mapping(authority.get(selected_key)).get('state') or 'CANARY').upper()}_APPLIED"
            if used else
            "SHADOW_CAPTURED"
            if is_pre_kickoff and any((strength_runtime_eligible, state_runtime_eligible))
            else "SHADOW_BLOCKED"
        ),
        effective_arm=selected,
        configured_authority=authority,
        assignment=assignment,
        input_scope=scope,
        match_state=state,
        legacy_published_lambda=legacy,
        candidate_lambdas=candidates,
        candidate_probabilities=probabilities,
        published_lambda=published,
        published_probabilities=probabilities[selected_key] or {},
        profile_selection=profile_selection,
        applied_components=applied,
        artifact_versions=artifact_versions,
        reason_codes=tuple(dict.fromkeys(reasons)),
        production_effect="LAMBDA_AND_MARKETS" if used else "NONE",
        used_for_final_prediction=used,
        is_pre_kickoff=is_pre_kickoff,
        captured_at=captured_at,
    )


def build_domestic_cup_control_fallback(
    *,
    match_id: int,
    kickoff_at: datetime | None,
    captured_at: datetime,
    input_scope: Mapping[str, Any] | Any,
    match_state: Mapping[str, Any] | Any,
    legacy_published_lambda: Mapping[str, Any] | None,
    strength_artifact: Mapping[str, Any] | None,
    match_state_artifact: Mapping[str, Any] | None,
    rollout_authority: Mapping[str, Any] | None,
    market_model_context: Mapping[str, Any] | None = None,
    reason_code: str = "DOMESTIC_CUP_POLICY_EVALUATION_FAILED",
) -> DomesticCupPolicyDecision:
    """Return a schema-complete CONTROL record after evaluator failure.

    The fallback deliberately publishes the already-computed legacy lambda and
    disables every treatment assignment.  Keeping the canonical identity and
    CONTROL candidate intact prevents an operational evaluator error from
    looking like policy-version drift or a publication-boundary violation.
    """
    legacy = _lambda_pair(legacy_published_lambda) or {"home": 1.3, "away": 1.3}
    try:
        context = dict(market_model_context or {})
        context.setdefault("is_cup", True)
        context.setdefault("is_nt", False)
        context.setdefault("match_league", _mapping(input_scope).get("match_competition"))
        control_probabilities = _probabilities(legacy, context)
    except Exception:
        control_probabilities = None
    strength_config = dict(strength_artifact or {})
    state_config = dict(match_state_artifact or {})
    is_pre_kickoff = bool(
        isinstance(kickoff_at, datetime)
        and isinstance(captured_at, datetime)
        and captured_at < kickoff_at
    )
    return DomesticCupPolicyDecision(
        match_id=int(match_id),
        policy_version=DOMESTIC_CUP_POLICY_VERSION,
        policy_checksum=DOMESTIC_CUP_POLICY_CHECKSUM,
        status="CONTROL_FALLBACK",
        effective_arm="CONTROL",
        configured_authority=_mapping(rollout_authority),
        assignment={
            "strength": False,
            "match_state": False,
            "joint": False,
        },
        input_scope=_mapping(input_scope),
        match_state=_mapping(match_state),
        legacy_published_lambda=legacy,
        candidate_lambdas={
            "control": legacy,
            "strength": None,
            "match_state": None,
            "joint": None,
        },
        candidate_probabilities={
            "control": control_probabilities,
            "strength": None,
            "match_state": None,
            "joint": None,
        },
        published_lambda=legacy,
        published_probabilities=control_probabilities or {},
        profile_selection=_select_strength_profile(
            _mapping(input_scope), _mapping(match_state), strength_config,
        ),
        artifact_versions={
            "strength": strength_config.get("coefficient_version"),
            "match_state": state_config.get("coefficient_version"),
        },
        reason_codes=(reason_code,),
        production_effect="NONE",
        used_for_final_prediction=False,
        is_pre_kickoff=is_pre_kickoff,
        captured_at=captured_at,
    )


__all__ = (
    "DOMESTIC_CUP_POLICY_CHECKSUM",
    "DOMESTIC_CUP_POLICY_VERSION",
    "DomesticCupPolicyDecision",
    "build_domestic_cup_control_fallback",
    "evaluate_domestic_cup_policy",
)
