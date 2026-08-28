"""Canonical UEFA phase-aware prediction policy.

The module owns every stage/round/leg decision behind one pure interface.
Callers consume a frozen :class:`UefaPhasePolicy`; they never infer a phase
from a month, a nearby fixture, or a missing first-leg object.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any, Mapping


UEFA_PHASE_POLICY_VERSION = "uefa_phase_policy_v1"
DEFAULT_ARTIFACT_PATH = (
    Path(__file__).resolve().parents[3] / "config" / "uefa_phase_policy_v1.json"
)

# Holdout evidence an artifact must carry before it may claim production
# authority.  Defined here, not in the fitter, so the loader and the fitter
# cannot drift into disagreeing about what counts as evidence.
UEFA_PRIMARY_HOLDOUT_METRICS = ("poisson_nll", "brier_1x2")
UEFA_REQUIRED_EVIDENCE_GATES = (
    "no_holdout_metric_significantly_degrades",
    "primary_holdout_metrics_improve_significantly",
)

_GENERIC_SOURCE_FACTORS = {
    "UCL": {"home": 0.97, "away": 0.94},
    "UEL": {"home": 0.95, "away": 0.90},
    "UECL": {"home": 0.93, "away": 0.88},
}
_GENERIC_1X2_PRIORS = {
    "UCL": {"home": 51.0, "draw": 16.0, "away": 33.0},
    "UEL": {"home": 50.0, "draw": 21.0, "away": 29.0},
    "UECL": {"home": 47.0, "draw": 19.0, "away": 34.0},
}
_GENERIC_CONFIDENCE_CAPS = {
    "1x2": 0.55,
    "eu_handicap": 0.60,
    "over_under": 0.65,
    "btts": 0.65,
}


def _artifact_manifest(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: payload.get(key)
        for key in (
            "policy_version",
            "artifact_version",
            "status",
            "dataset_fingerprint",
            "training_method",
            "training_season",
            "holdout_season",
            "minimums",
            "dataset",
            "validation_gates",
            "holdout",
            "rejected_profile_counts",
            "generic_profiles",
            "profiles",
            "fallback_profiles",
            "production_allowed",
            "reason_codes",
        )
    }


def artifact_checksum(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(
            _artifact_manifest(payload),
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
    ).hexdigest()


def load_uefa_phase_artifact(path: str | Path | None = None) -> dict[str, Any]:
    selected = Path(
        path or os.getenv("UEFA_PHASE_POLICY_ARTIFACT", str(DEFAULT_ARTIFACT_PATH))
    ).expanduser()
    if not selected.exists():
        return {
            "status": "INSUFFICIENT_EVIDENCE",
            "production_allowed": False,
            "artifact_version": None,
            "reason_codes": ["UEFA_PHASE_ARTIFACT_MISSING"],
        }
    try:
        payload = json.loads(selected.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "status": "INSUFFICIENT_EVIDENCE",
            "production_allowed": False,
            "artifact_version": None,
            "reason_codes": [f"UEFA_PHASE_ARTIFACT_INVALID:{type(exc).__name__}"],
        }
    reasons = list(payload.get("reason_codes") or [])
    expected = str(payload.get("artifact_checksum") or "")
    actual = artifact_checksum(payload)
    if payload.get("policy_version") != UEFA_PHASE_POLICY_VERSION:
        reasons.append("UEFA_PHASE_POLICY_VERSION_MISMATCH")
    if not expected or expected != actual:
        reasons.append("UEFA_PHASE_ARTIFACT_CHECKSUM_MISMATCH")
    reasons.extend(_holdout_evidence_reasons(payload))
    if reasons:
        payload["status"] = "INSUFFICIENT_EVIDENCE"
        payload["production_allowed"] = False
    payload["reason_codes"] = list(dict.fromkeys(reasons))
    payload["artifact_path"] = str(selected.resolve())
    payload["computed_checksum"] = actual
    return payload


def _holdout_evidence_reasons(payload: Mapping[str, Any]) -> list[str]:
    """Reject production authority granted by a validation we no longer trust.

    An artifact fitted under the previous gate set could claim ``READY`` while
    four of six holdout metrics degraded: the gates named ``*_non_degrading``
    actually tested "degrades by less than a tolerance", and the "two metrics
    improve" gate was satisfied by a 2.2e-05 move that the sample cannot
    resolve.  Authority therefore requires interval evidence to be present and
    passing.  Missing evidence is not a pass; it is an unanswered question.
    """
    reasons: list[str] = []
    gates = payload.get("validation_gates")
    gates = dict(gates) if isinstance(gates, Mapping) else {}
    if not all(gates.get(key) is True for key in UEFA_REQUIRED_EVIDENCE_GATES):
        reasons.append("UEFA_PHASE_HOLDOUT_EVIDENCE_GATE_MISSING")
    holdout = payload.get("holdout")
    holdout = dict(holdout) if isinstance(holdout, Mapping) else {}
    intervals = holdout.get("ci95_candidate_minus_control")
    intervals = dict(intervals) if isinstance(intervals, Mapping) else {}
    if not all(
        isinstance(intervals.get(metric), (list, tuple))
        and len(intervals[metric]) == 2
        for metric in UEFA_PRIMARY_HOLDOUT_METRICS
    ):
        reasons.append("UEFA_PHASE_HOLDOUT_CI_MISSING")
    return reasons


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    to_dict = getattr(value, "to_dict", None)
    return dict(to_dict()) if callable(to_dict) else {}


def _finite(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _bounded(value: Any, low: float, high: float, default: float) -> float:
    return max(low, min(high, _finite(value, default)))


def _utc_naive(value: datetime | None) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _phase_identity(state: Mapping[str, Any]) -> tuple[str | None, str | None]:
    match_format = str(state.get("match_format") or "").upper()
    stage = str(state.get("stage_code") or "").upper()
    round_code = str(state.get("round_code") or "").upper()
    leg = state.get("leg_number")
    if match_format == "LEAGUE_SINGLE_MATCH":
        return "LEAGUE_PHASE", "LEAGUE_PHASE"
    if match_format == "SINGLE_LEG_FINAL":
        return "FINAL_NEUTRAL", "FINAL_NEUTRAL"
    if match_format == "SINGLE_LEG_EXCEPTION":
        family = f"{stage}_SINGLE_LEG_EXCEPTION" if stage else "SINGLE_LEG_EXCEPTION"
        return f"{stage}_{round_code}_SINGLE_LEG_EXCEPTION", family
    if match_format != "TWO_LEG" or stage not in {"QUALIFYING", "KNOCKOUT_PHASE"}:
        return None, None
    prefix = "QUALIFYING" if stage == "QUALIFYING" else "KNOCKOUT"
    if leg == 1:
        return f"{prefix}_{round_code}_LEG1", f"{prefix}_LEG1"
    if leg != 2:
        return None, None
    home = state.get("aggregate_home_before")
    away = state.get("aggregate_away_before")
    if home is None or away is None:
        return None, None
    aggregate = "HOME_LEADS" if home > away else ("HOME_TRAILS" if home < away else "LEVEL")
    return (
        f"{prefix}_{round_code}_LEG2_{aggregate}",
        f"{prefix}_LEG2_{aggregate}",
    )


def phase_identity(
    state: Mapping[str, Any] | Any,
) -> tuple[str | None, str | None]:
    """Public, side-effect-free phase key used by runtime and offline fitting."""
    return _phase_identity(_mapping(state))


@dataclass(frozen=True)
class UefaPhasePolicy:
    policy_version: str
    policy_checksum: str
    artifact_version: str | None
    artifact_checksum: str | None
    status: str
    competition_code: str
    season_key: str | None
    stage_code: str | None
    round_code: str | None
    phase_key: str
    profile_key: str
    evidence_mode: str
    venue_blend: float
    source_lambda_factors: Mapping[str, float]
    lambda_factors: Mapping[str, float]
    one_x_two_prior: Mapping[str, float]
    btts_logit_delta: float
    btts_threshold: float
    over_2_5_logit_delta: float
    confidence_caps: Mapping[str, float]
    prompt_facts: tuple[str, ...]
    reason_codes: tuple[str, ...]
    production_effect: str
    used_for_final_prediction: bool
    phase_adjustment_applied: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_version": self.policy_version,
            "policy_checksum": self.policy_checksum,
            "artifact_version": self.artifact_version,
            "artifact_checksum": self.artifact_checksum,
            "status": self.status,
            "competition_code": self.competition_code,
            "season_key": self.season_key,
            "stage_code": self.stage_code,
            "round_code": self.round_code,
            "phase_key": self.phase_key,
            "profile_key": self.profile_key,
            "evidence_mode": self.evidence_mode,
            "venue_blend": self.venue_blend,
            "source_lambda_factors": dict(self.source_lambda_factors),
            "lambda_factors": dict(self.lambda_factors),
            "one_x_two_prior": dict(self.one_x_two_prior),
            "btts_logit_delta": self.btts_logit_delta,
            "btts_threshold": self.btts_threshold,
            "over_2_5_logit_delta": self.over_2_5_logit_delta,
            "confidence_caps": dict(self.confidence_caps),
            "prompt_facts": list(self.prompt_facts),
            "reason_codes": list(self.reason_codes),
            "production_effect": self.production_effect,
            "used_for_final_prediction": self.used_for_final_prediction,
            "phase_adjustment_applied": self.phase_adjustment_applied,
        }


def _generic_policy(
    state: Mapping[str, Any],
    artifact: Mapping[str, Any],
    reasons: list[str],
) -> UefaPhasePolicy:
    competition = str(state.get("competition_code") or "").upper()
    configured = _mapping(_mapping(artifact.get("generic_profiles")).get(competition))
    source = _mapping(configured.get("source_lambda_factors")) or _GENERIC_SOURCE_FACTORS.get(
        competition, {"home": 1.0, "away": 1.0}
    )
    prior = _mapping(configured.get("one_x_two_prior")) or _GENERIC_1X2_PRIORS.get(
        competition, {"home": 46.0, "draw": 26.0, "away": 28.0}
    )
    caps = _mapping(configured.get("confidence_caps")) or _GENERIC_CONFIDENCE_CAPS
    checksum = str(artifact.get("computed_checksum") or artifact.get("artifact_checksum") or "")
    generic_checksum = hashlib.sha256(
        f"{UEFA_PHASE_POLICY_VERSION}:generic:{competition}:{checksum}".encode()
    ).hexdigest()
    return UefaPhasePolicy(
        policy_version=UEFA_PHASE_POLICY_VERSION,
        policy_checksum=generic_checksum,
        artifact_version=artifact.get("artifact_version"),
        artifact_checksum=checksum or None,
        status="GENERIC_FALLBACK",
        competition_code=competition,
        season_key=state.get("season_key"),
        stage_code=state.get("stage_code"),
        round_code=state.get("round_code"),
        phase_key="GENERIC_UEFA",
        profile_key=f"{competition}:GENERIC_UEFA",
        evidence_mode=str(state.get("evidence_mode") or "NONE"),
        venue_blend=0.0,
        source_lambda_factors={
            "home": _bounded(source.get("home"), 0.5, 1.5, 1.0),
            "away": _bounded(source.get("away"), 0.5, 1.5, 1.0),
        },
        lambda_factors={"home": 1.0, "away": 1.0},
        one_x_two_prior={key: _finite(prior.get(key), default) for key, default in (
            ("home", 46.0), ("draw", 26.0), ("away", 28.0),
        )},
        btts_logit_delta=0.0,
        btts_threshold=50.0,
        over_2_5_logit_delta=0.0,
        confidence_caps={key: _bounded(value, 0.50, 0.90, 0.65) for key, value in caps.items()},
        prompt_facts=("UEFA competition; phase-specific evidence is unavailable.",),
        reason_codes=tuple(dict.fromkeys(reasons)),
        production_effect="GENERIC_UEFA_ONLY",
        used_for_final_prediction=True,
        phase_adjustment_applied=False,
    )


def generic_uefa_phase_policy(
    match_state: Mapping[str, Any] | Any,
    artifact: Mapping[str, Any] | None = None,
    *,
    reason_codes: tuple[str, ...] | list[str] = (),
) -> UefaPhasePolicy:
    """Return the frozen generic UEFA control for a competition snapshot."""
    return _generic_policy(
        _mapping(match_state),
        dict(artifact or load_uefa_phase_artifact()),
        list(reason_codes),
    )


def resolve_uefa_phase_policy(
    match_state: Mapping[str, Any] | Any,
    artifact: Mapping[str, Any] | None = None,
    *,
    kickoff_at: datetime | None = None,
    captured_at: datetime | None = None,
) -> UefaPhasePolicy:
    """Return ACTIVE phase parameters or the deterministic generic fallback."""
    state = _mapping(match_state)
    config = dict(artifact or load_uefa_phase_artifact())
    reasons = list(config.get("reason_codes") or [])
    if os.getenv("UEFA_PHASE_POLICY_KILL_SWITCH", "0").strip().casefold() in {
        "1", "true", "yes", "on",
    }:
        reasons.append("UEFA_PHASE_POLICY_KILL_SWITCH_ACTIVE")
        return _generic_policy(state, config, reasons)
    if state.get("resolution_status") != "READY":
        reasons.append("UEFA_PHASE_STATE_READY_REQUIRED")
    if state.get("evidence_mode") != "FORWARD_PIT" or state.get("prediction_eligible") is not True:
        reasons.append("UEFA_PHASE_FORWARD_PIT_REQUIRED")
    if config.get("status") != "READY" or config.get("production_allowed") is not True:
        reasons.append("UEFA_PHASE_PRODUCTION_ARTIFACT_REQUIRED")
    kickoff_utc = _utc_naive(kickoff_at)
    captured_utc = _utc_naive(captured_at)
    if kickoff_utc is None or captured_utc is None:
        reasons.append("UEFA_PHASE_KICKOFF_REQUIRED")
    elif captured_utc >= kickoff_utc:
        reasons.append("UEFA_PHASE_PRE_KICKOFF_REQUIRED")
    exact_key, family_key = _phase_identity(state)
    if exact_key is None:
        reasons.append("UEFA_PHASE_IDENTITY_UNRESOLVED")
    if reasons:
        return _generic_policy(state, config, reasons)

    competition = str(state.get("competition_code") or "").upper()
    profiles = _mapping(config.get("profiles"))
    fallbacks = _mapping(config.get("fallback_profiles"))
    candidates = (
        (f"{competition}:{exact_key}", profiles.get(f"{competition}:{exact_key}")),
        (f"{competition}:{family_key}", fallbacks.get(f"{competition}:{family_key}")),
        (f"ALL:{family_key}", fallbacks.get(f"ALL:{family_key}")),
    )
    selected_key = ""
    profile: dict[str, Any] = {}
    for key, candidate in candidates:
        if isinstance(candidate, Mapping) and candidate.get("eligible", True):
            selected_key, profile = key, dict(candidate)
            break
    if not profile:
        reasons.append("UEFA_PHASE_PROFILE_UNAVAILABLE")
        return _generic_policy(state, config, reasons)

    generic = _generic_policy(state, config, [])
    lambdas = _mapping(profile.get("lambda_factors"))
    prior = _mapping(profile.get("one_x_two_prior")) or dict(generic.one_x_two_prior)
    facts = tuple(str(value) for value in profile.get("prompt_facts") or () if value)
    if not facts:
        facts = _default_prompt_facts(state, exact_key)
    checksum = str(config.get("computed_checksum") or config.get("artifact_checksum") or "")
    policy_checksum = hashlib.sha256(
        json.dumps(
            {"version": UEFA_PHASE_POLICY_VERSION, "artifact": checksum, "profile": selected_key},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return UefaPhasePolicy(
        policy_version=UEFA_PHASE_POLICY_VERSION,
        policy_checksum=policy_checksum,
        artifact_version=config.get("artifact_version"),
        artifact_checksum=checksum or None,
        status="ACTIVE",
        competition_code=competition,
        season_key=state.get("season_key"),
        stage_code=state.get("stage_code"),
        round_code=state.get("round_code"),
        phase_key=str(exact_key),
        profile_key=selected_key,
        evidence_mode="FORWARD_PIT",
        venue_blend=_structural_venue_blend(state, exact_key),
        source_lambda_factors=generic.source_lambda_factors,
        lambda_factors={
            "home": _bounded(lambdas.get("home"), 0.5, 1.5, 1.0),
            "away": _bounded(lambdas.get("away"), 0.5, 1.5, 1.0),
        },
        one_x_two_prior={key: _finite(prior.get(key), default) for key, default in (
            ("home", 46.0), ("draw", 26.0), ("away", 28.0),
        )},
        btts_logit_delta=_bounded(profile.get("btts_logit_delta"), -1.5, 1.5, 0.0),
        btts_threshold=_bounded(profile.get("btts_threshold"), 45.0, 70.0, 50.0),
        over_2_5_logit_delta=_bounded(profile.get("over_2_5_logit_delta"), -1.5, 1.5, 0.0),
        confidence_caps=dict(generic.confidence_caps),
        prompt_facts=facts,
        reason_codes=(),
        production_effect="PHASE_AND_MARKETS",
        used_for_final_prediction=True,
        phase_adjustment_applied=True,
    )


def _structural_venue_blend(
    state: Mapping[str, Any], phase_key: str | None,
) -> float:
    """Neutrality is a fact about the venue, never a fitted coefficient.

    ``paired_uefa_lambdas`` applies this blend *before* ``lambda_factors``, and
    the factors already carry the phase effect on the home-away gap in full.  A
    value taken from a fitted profile would therefore compress that gap twice,
    inside a transform the artifact's own holdout never evaluated.  Only
    structural evidence may open this channel: a registry-declared or
    provider-observed neutral site, or a single-match final.
    """
    if phase_key == "FINAL_NEUTRAL" or state.get("match_format") == "SINGLE_LEG_FINAL":
        return 1.0
    return 1.0 if state.get("neutral_site") is True else 0.0


def _default_prompt_facts(state: Mapping[str, Any], phase_key: str) -> tuple[str, ...]:
    if phase_key == "LEAGUE_PHASE":
        return ("League-phase fixture; this match is standalone and has no aggregate score.",)
    if phase_key == "FINAL_NEUTRAL":
        return ("Single-match final at a neutral venue; the home designation is nominal.",)
    if "SINGLE_LEG_EXCEPTION" in phase_key:
        return ("UEFA-designated single-leg tie; no return leg or aggregate assumption applies.",)
    leg = state.get("leg_number")
    round_code = str(state.get("round_code") or "").replace("_", " ").title()
    facts = [f"{round_code}; leg {leg} of a two-leg tie."]
    if leg == 2:
        facts.append(
            "Aggregate before kickoff: home "
            f"{state.get('aggregate_home_before')} - {state.get('aggregate_away_before')} away."
        )
    return tuple(facts)


def apply_logit_delta(probability_pct: float, delta: float) -> float:
    probability = _bounded(probability_pct, 0.01, 99.99, 50.0) / 100.0
    logit = math.log(probability / (1.0 - probability)) + _finite(delta, 0.0)
    return round(100.0 / (1.0 + math.exp(-logit)), 1)


def format_uefa_phase_prompt(
    policy: Mapping[str, Any] | UefaPhasePolicy | None,
    home_team: str,
    away_team: str,
) -> str:
    payload = _mapping(policy)
    if not payload:
        return ""
    facts = [str(value) for value in payload.get("prompt_facts") or () if value]
    if not facts:
        return ""
    lines = ["\n── UEFA COMPETITION STATE (FACTUAL) ──"]
    lines.extend(f"   • {fact}" for fact in facts)
    lines.append(f"   • Current fixture orientation: home={home_team}; away={away_team}.")
    lines.append("   • Treat these as structural facts only; do not add a second numeric phase adjustment.")
    lines.append("── END UEFA STATE ──\n")
    return "\n".join(lines)


__all__ = (
    "DEFAULT_ARTIFACT_PATH",
    "UEFA_PHASE_POLICY_VERSION",
    "UefaPhasePolicy",
    "apply_logit_delta",
    "artifact_checksum",
    "format_uefa_phase_prompt",
    "generic_uefa_phase_policy",
    "load_uefa_phase_artifact",
    "phase_identity",
    "resolve_uefa_phase_policy",
)
