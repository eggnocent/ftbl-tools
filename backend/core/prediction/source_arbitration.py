"""Point-in-time team-stat source arbitration.

This module is deliberately independent from SQLAlchemy and the prediction
service.  Integration code supplies canonical, granular ``MetricCandidate``
objects and receives one pair-coherent source per metric family.

The resolver never averages providers.  A second eligible provider is retained
as disagreement evidence and may reduce confidence by at most five points.
"""
from __future__ import annotations

import hashlib
import math
import os
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Sequence

from backend.core.prediction.source_metric_registry import (
    ATTACK_DETAIL,
    DEFENSE_DETAIL,
    GOALS,
    KNOWN_FAMILIES,
    LEGACY_TEAM_STAT_EVIDENCE_KEYS,
    METRIC_ALIASES,
    METRIC_SPECS,
    OVERALL_XG,
    RECENT_XG,
    VENUE_XG,
    canonical_metric_key,
    inferred_scope,
    legacy_key_for,
    metric_family,
    validate_metric_value,
)


POLICY_VERSION = "team_stats_source_policy_v2"
VALID_ARBITRATION_MODES = frozenset({"legacy", "shadow", "canary", "full"})
DEFAULT_CANARY_PERCENT = 0.0
MAX_LIVE_SNAPSHOT_AGE_DAYS = 14
SHADOW_ONLY_MODEL_SCOPES = frozenset(
    {
        "national_team",
        "national_team_v1",
        "domestic_cup",
        "continental_club",
        "continental_club_legacy",
    }
)

WHOSCORED = "whoscored"
SOFASCORE = "sofascore"
SOFASCORE_PIT = "sofascore_pit"
TSDL = "tsdl"
PIT_GOALS = "pit_goals"
GOALS_PROXY = "goals_proxy"
VENUE_GENERIC = "venue_generic"

_FAMILY_ORDER = (
    OVERALL_XG,
    VENUE_XG,
    RECENT_XG,
    ATTACK_DETAIL,
    DEFENSE_DETAIL,
    GOALS,
)

_GOVERNED_LEGACY_KEYS = (
    frozenset(METRIC_ALIASES)
    | LEGACY_TEAM_STAT_EVIDENCE_KEYS
    | frozenset(
    spec.legacy_key
    for spec in METRIC_SPECS.values()
    if spec.legacy_key is not None
    )
)


class ArbitrationMode(str, Enum):
    LEGACY = "legacy"
    SHADOW = "shadow"
    CANARY = "canary"
    FULL = "full"


@dataclass(frozen=True)
class FamilyPolicy:
    """Ordered source keys for one family in each league tier."""

    family: str
    tier_priorities: Mapping[str, tuple[str, ...]]

    def priorities_for(self, tier: str) -> tuple[str, ...]:
        try:
            return tuple(self.tier_priorities[tier])
        except KeyError as exc:
            raise ValueError(f"UNKNOWN_TEAM_STATS_TIER: {tier!r}") from exc


@dataclass(frozen=True)
class SourceArbitrationPolicy:
    version: str
    families: Mapping[str, FamilyPolicy]
    aggregate_min_matches: int = 5
    rolling_xg_min_matches: int = 3
    venue_min_matches: int = 3
    short_tournament_min_matches: int = 2
    max_live_snapshot_age_days: int = MAX_LIVE_SNAPSHOT_AGE_DAYS
    disagreement_grace: float = 0.10
    disagreement_penalty_rate: float = 0.10
    disagreement_penalty_cap: float = 0.05

    def priorities_for(self, tier: str, family: str) -> tuple[str, ...]:
        normalized_tier = normalize_tier(tier)
        try:
            family_policy = self.families[family]
        except KeyError as exc:
            raise ValueError(f"UNKNOWN_METRIC_FAMILY: {family!r}") from exc
        return family_policy.priorities_for(normalized_tier)

    def min_sample_for(self, family: str, short_tournament: bool) -> int:
        if short_tournament:
            return self.short_tournament_min_matches
        if family == VENUE_XG:
            return self.venue_min_matches
        if family == RECENT_XG:
            return self.rolling_xg_min_matches
        return self.aggregate_min_matches


def _family_policy(
    family: str,
    tier_a: tuple[str, ...],
    tier_b: tuple[str, ...],
    tier_c: tuple[str, ...],
) -> FamilyPolicy:
    return FamilyPolicy(
        family=family,
        tier_priorities={"A": tier_a, "B": tier_b, "C": tier_c},
    )


TEAM_STATS_SOURCE_POLICY_V2 = SourceArbitrationPolicy(
    version=POLICY_VERSION,
    families={
        OVERALL_XG: _family_policy(
            OVERALL_XG,
            (WHOSCORED, SOFASCORE_PIT, TSDL, PIT_GOALS, GOALS_PROXY),
            (SOFASCORE, SOFASCORE_PIT, TSDL, PIT_GOALS, GOALS_PROXY),
            (TSDL, PIT_GOALS, GOALS_PROXY),
        ),
        VENUE_XG: _family_policy(
            VENUE_XG,
            # Tier A: WHOSCORED di depan agar arbitrase SEPAKAT dengan jalur legacy,
            # yang sudah memakai venue split WhoScored (`resolve_whoscored_lambda_pair`).
            # Venue WhoScored berasal dari snapshot ber-scope home/away dengan metrik
            # `xg_for_pm` → terpetakan ke family VENUE_XG (`metric_family`), dan tetap
            # tersaring gerbang sampel `venue_min_matches`. Tanpa ini, menyalakan
            # arbitrase akan diam-diam memindahkan venue Tier A ke `sofascore_pit`.
            (WHOSCORED, SOFASCORE_PIT, VENUE_GENERIC, PIT_GOALS, GOALS_PROXY),
            (SOFASCORE, SOFASCORE_PIT, VENUE_GENERIC, PIT_GOALS, GOALS_PROXY),
            (TSDL, PIT_GOALS, GOALS_PROXY),
        ),
        RECENT_XG: _family_policy(
            RECENT_XG,
            (SOFASCORE_PIT, VENUE_GENERIC, PIT_GOALS, GOALS_PROXY),
            (SOFASCORE, SOFASCORE_PIT, PIT_GOALS, GOALS_PROXY),
            (TSDL, PIT_GOALS, GOALS_PROXY),
        ),
        ATTACK_DETAIL: _family_policy(
            ATTACK_DETAIL,
            (WHOSCORED, SOFASCORE),
            (SOFASCORE, TSDL, PIT_GOALS, GOALS_PROXY),
            (TSDL, PIT_GOALS, GOALS_PROXY),
        ),
        DEFENSE_DETAIL: _family_policy(
            DEFENSE_DETAIL,
            (WHOSCORED, SOFASCORE),
            (SOFASCORE, TSDL, PIT_GOALS, GOALS_PROXY),
            (TSDL, PIT_GOALS, GOALS_PROXY),
        ),
        GOALS: _family_policy(
            GOALS,
            (PIT_GOALS, GOALS_PROXY),
            (SOFASCORE, TSDL, PIT_GOALS, GOALS_PROXY),
            (TSDL, PIT_GOALS, GOALS_PROXY),
        ),
    },
)

# Convenient aliases for callers that prefer a generic name.
DEFAULT_SOURCE_POLICY = TEAM_STATS_SOURCE_POLICY_V2
V2_SOURCE_POLICY = TEAM_STATS_SOURCE_POLICY_V2


def _normalize_token(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def normalize_provider(provider: str) -> str:
    token = _normalize_token(provider)
    aliases = {
        "who_scored": WHOSCORED,
        "ws": WHOSCORED,
        "sofa": SOFASCORE,
        "sofascore_season": SOFASCORE,
        "sofascore_season_aggregate": SOFASCORE,
        "the_stats_dont_lie": TSDL,
        "thestatsdontlie": TSDL,
        "match_results_before_cutoff": PIT_GOALS,
        "match_log": PIT_GOALS,
        "goal_proxy": GOALS_PROXY,
    }
    return aliases.get(token, token)


def normalize_source_key(source_key: str) -> str:
    token = _normalize_token(source_key)
    aliases = {
        "who_scored": WHOSCORED,
        "ws": WHOSCORED,
        "sofa": SOFASCORE,
        "sofascore_season": SOFASCORE,
        "sofascore_season_aggregate": SOFASCORE,
        "sofascore_match_level_xg": SOFASCORE_PIT,
        "sofascore_pit_match_xg": SOFASCORE_PIT,
        "sofascore_match_statistics": SOFASCORE_PIT,
        "sofascore_match_stats": SOFASCORE_PIT,
        "sofa_pit": SOFASCORE_PIT,
        "pit_match_xg": SOFASCORE_PIT,
        "the_stats_dont_lie": TSDL,
        "thestatsdontlie": TSDL,
        "tsdl_xg": TSDL,
        "understat": TSDL,
        "understat_or_tsdl": TSDL,
        "existing_pit_team_stats": PIT_GOALS,
        "match_results_before_cutoff": PIT_GOALS,
        "pit_match_log": PIT_GOALS,
        "match_log": PIT_GOALS,
        "safe_unavailable_goals_proxy": GOALS_PROXY,
        "goal_proxy": GOALS_PROXY,
        "goals": GOALS_PROXY,
        "generic_venue": VENUE_GENERIC,
    }
    return aliases.get(token, token)


def _derive_source_key(provider: str, source: str | None) -> str:
    provider_key = normalize_provider(provider)
    source_token = _normalize_token(source)
    if source_token:
        normalized_source = normalize_source_key(source_token)
        if normalized_source in {
            WHOSCORED,
            SOFASCORE,
            SOFASCORE_PIT,
            TSDL,
            PIT_GOALS,
            GOALS_PROXY,
            VENUE_GENERIC,
        }:
            return normalized_source
        if provider_key == SOFASCORE and (
            "match" in source_token and ("xg" in source_token or "pit" in source_token)
        ):
            return SOFASCORE_PIT
        if "venue_generic" in source_token or "generic_venue" in source_token:
            return VENUE_GENERIC
        if "goal" in source_token and "proxy" in source_token:
            return GOALS_PROXY
        if "match" in source_token and (
            "result" in source_token or "log" in source_token
        ):
            return PIT_GOALS
    return normalize_source_key(provider_key)


def _iso(value: datetime | str | None) -> str | None:
    parsed = _as_datetime(value)
    if parsed is not None:
        return parsed.isoformat()
    return None if value is None else str(value)


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, datetime):
        return _iso(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _as_datetime(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    parsed: datetime
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _identifier(value: str | int | None) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


@dataclass(frozen=True)
class MetricCandidate:
    """One provider observation for one canonical team metric."""

    metric_key: str
    value: float | int | None
    provider: str
    canonical_team_id: str | int | None = None
    team_id: str | int | None = None
    team_name: str | None = None
    competition: str | None = None
    season: str | None = None
    stage: str | None = None
    scope: str = "overall"
    available_at: datetime | str | None = None
    coverage_end_at: datetime | str | None = None
    scraped_at: datetime | str | None = None
    sample_size: float | int | None = None
    source: str | None = None
    source_key: str | None = None
    family: str | None = None
    unit: str | None = None
    provider_field: str | None = None
    snapshot_id: str | int | None = None
    identity_status: str = "EXACT"
    validation_status: str = "VALID"
    quality_status: str = "ELIGIBLE"
    completeness: float | None = None
    quality_score: float | None = None
    confidence: float = 1.0
    snapshot_kind: str = "LIVE"
    is_current_season: bool = False
    context_label: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        original_key = str(self.metric_key or "")
        normalized_scope = inferred_scope(original_key, self.scope)
        canonical_key = canonical_metric_key(original_key)
        normalized_family = _normalize_token(self.family) if self.family else None
        resolved_family = normalized_family or metric_family(canonical_key, normalized_scope)
        normalized_provider = normalize_provider(self.provider)
        resolved_source_key = (
            normalize_source_key(self.source_key)
            if self.source_key
            else _derive_source_key(normalized_provider, self.source)
        )
        spec = METRIC_SPECS.get(canonical_key)

        object.__setattr__(self, "metric_key", canonical_key)
        object.__setattr__(self, "scope", normalized_scope)
        object.__setattr__(self, "family", resolved_family)
        object.__setattr__(self, "provider", normalized_provider)
        object.__setattr__(self, "source_key", resolved_source_key)
        object.__setattr__(self, "provider_field", self.provider_field or original_key)
        if self.unit is None and spec is not None:
            object.__setattr__(self, "unit", spec.unit)

    @property
    def effective_team_id(self) -> str | None:
        return _identifier(
            self.canonical_team_id
            if self.canonical_team_id is not None
            else self.team_id
        )

    @property
    def candidate_id(self) -> str:
        if self.snapshot_id is not None:
            return f"{self.snapshot_id}:{self.metric_key}:{self.scope}"
        return ":".join(
            (
                self.provider,
                self.source_key or "",
                self.effective_team_id or "",
                self.metric_key,
                self.scope,
                str(self.competition or ""),
                str(self.season or ""),
                str(self.stage or ""),
                _iso(self.available_at) or "",
                _iso(self.scraped_at) or "",
                repr(self.value),
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "snapshot_id": self.snapshot_id,
            "metric_key": self.metric_key,
            "provider_field": self.provider_field,
            "family": self.family,
            "value": self.value,
            "unit": self.unit,
            "provider": self.provider,
            "source": self.source,
            "source_key": self.source_key,
            "canonical_team_id": self.effective_team_id,
            "team_name": self.team_name,
            "competition": self.competition,
            "season": self.season,
            "stage": self.stage,
            "scope": self.scope,
            "available_at": _iso(self.available_at),
            "coverage_end_at": _iso(self.coverage_end_at),
            "scraped_at": _iso(self.scraped_at),
            "sample_size": self.sample_size,
            "identity_status": self.identity_status,
            "validation_status": self.validation_status,
            "completeness": self.completeness,
            "quality_score": self.quality_score,
            "confidence": self.confidence,
            "snapshot_kind": self.snapshot_kind,
            "is_current_season": self.is_current_season,
            "context_label": self.context_label,
            "quality_status": self.quality_status,
            "metadata": _json_safe(self.metadata),
        }

    @classmethod
    def from_snapshot(
        cls,
        snapshot: Mapping[str, Any] | Any,
        *,
        source_key: str | None = None,
        confidence: float | None = None,
        is_current_season: bool = False,
    ) -> list["MetricCandidate"]:
        """Expand a ``TeamStatSnapshot`` ORM row or serialized dict.

        This is a convenience at the integration boundary; resolution remains
        database-independent.
        """

        def read(obj: Mapping[str, Any] | Any, *names: str, default: Any = None) -> Any:
            for name in names:
                if isinstance(obj, Mapping):
                    if name in obj:
                        return obj[name]
                elif hasattr(obj, name):
                    return getattr(obj, name)
            return default

        canonical_team_id = read(snapshot, "canonical_team_id")
        snapshot_sample = read(snapshot, "sample_size")
        quality_score = read(snapshot, "quality_score")
        field_completeness = read(
            snapshot, "field_completeness", "completeness"
        )
        raw_values = read(snapshot, "metrics", "values", default={}) or {}
        if isinstance(raw_values, Mapping):
            value_items = list(raw_values.items())
        else:
            value_items = [
                (read(item, "metric_key", "key"), item) for item in raw_values
            ]

        candidates: list[MetricCandidate] = []
        for raw_metric_key, envelope in value_items:
            if not raw_metric_key:
                continue
            if isinstance(envelope, (int, float)) and not isinstance(envelope, bool):
                metric_value = envelope
                metric_unit = None
                provider_field = None
                metric_sample = None
                validation_status = "VALID"
            else:
                metric_value = read(envelope, "value")
                metric_unit = read(envelope, "unit")
                provider_field = read(envelope, "provider_field")
                metric_sample = read(
                    envelope, "metric_sample_size", "sample_size"
                )
                validation_status = read(
                    envelope, "validation_status", default="VALID"
                )
            candidates.append(
                cls(
                    metric_key=str(raw_metric_key),
                    value=metric_value,
                    provider=str(read(snapshot, "provider", default="")),
                    canonical_team_id=canonical_team_id,
                    team_name=read(
                        snapshot,
                        "provider_team_name",
                        "team_name",
                        "canonical_team_name",
                    ),
                    competition=read(
                        snapshot,
                        "competition_key",
                        "competition",
                        "competition_name",
                    ),
                    season=read(snapshot, "season_key", "season"),
                    stage=read(snapshot, "stage_key", "stage"),
                    scope=str(read(snapshot, "scope", default="overall")),
                    available_at=read(snapshot, "available_at"),
                    coverage_end_at=read(snapshot, "coverage_end_at"),
                    scraped_at=read(snapshot, "scraped_at"),
                    sample_size=(
                        metric_sample
                        if metric_sample is not None
                        else snapshot_sample
                    ),
                    source=read(snapshot, "source"),
                    source_key=source_key,
                    unit=metric_unit,
                    provider_field=provider_field,
                    snapshot_id=read(snapshot, "id", "snapshot_id"),
                    identity_status=(
                        "EXACT" if canonical_team_id is not None else "UNVERIFIED"
                    ),
                    validation_status=str(validation_status or "VALID"),
                    quality_status=str(
                        read(snapshot, "quality_status", default="ELIGIBLE")
                    ),
                    completeness=field_completeness,
                    quality_score=quality_score,
                    confidence=(
                        float(confidence)
                        if confidence is not None
                        else float(quality_score)
                        if quality_score is not None
                        else 1.0
                    ),
                    snapshot_kind=str(
                        read(snapshot, "backfill_status", default=None) or "LIVE"
                    ),
                    is_current_season=is_current_season,
                    metadata={
                        "snapshot_key": read(snapshot, "snapshot_key"),
                        "adapter_version": read(snapshot, "adapter_version"),
                        "schema_version": read(snapshot, "schema_version"),
                        "transform_version": read(
                            envelope, "transform_version"
                        )
                        or read(snapshot, "transform_version"),
                    },
                )
            )
        return candidates


@dataclass(frozen=True)
class ResolvedMetric:
    metric_key: str
    family: str
    value: float
    unit: str
    provider: str
    source_key: str
    source: str | None
    scope: str
    sample_size: float
    confidence: float
    base_confidence: float
    disagreement: float | None
    disagreement_penalty: float
    selection_reason: str
    provenance: Mapping[str, Any]
    rejected_alternatives: tuple[Mapping[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_key": self.metric_key,
            "family": self.family,
            "value": self.value,
            "unit": self.unit,
            "provider": self.provider,
            "source_key": self.source_key,
            "source": self.source,
            "scope": self.scope,
            "sample_size": self.sample_size,
            "confidence": self.confidence,
            "base_confidence": self.base_confidence,
            "disagreement": self.disagreement,
            "disagreement_penalty": self.disagreement_penalty,
            "selection_reason": self.selection_reason,
            "provenance": dict(self.provenance),
            "rejected_alternatives": [
                dict(alternative) for alternative in self.rejected_alternatives
            ],
        }


@dataclass(frozen=True)
class TeamStatsResolution:
    canonical_team_id: str | None
    team_name: str | None
    side: str
    metrics: Mapping[str, ResolvedMetric]
    selected_sources: Mapping[str, str]
    unresolved_families: tuple[str, ...]
    rejected_candidates: tuple[Mapping[str, Any], ...]
    policy_version: str = POLICY_VERSION
    violations: tuple[str, ...] = ()

    def get_metric(
        self, metric_key: str, scope: str | None = None
    ) -> ResolvedMetric | None:
        canonical_key = canonical_metric_key(metric_key)
        inferred = (
            inferred_scope(metric_key, scope)
            if scope is not None
            else inferred_scope(metric_key, "__unspecified__")
        )
        for resolved in self.metrics.values():
            if resolved.metric_key != canonical_key:
                continue
            if inferred == "__unspecified__" or resolved.scope == inferred:
                return resolved
        return None

    def to_legacy_stats(
        self, legacy: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        result = {
            key: value
            for key, value in dict(legacy or {}).items()
            if not str(key).startswith(("sc_", "ws_"))
            and key not in {"sc_features", "ws_features"}
            and key not in _GOVERNED_LEGACY_KEYS
        }
        for metric in self.metrics.values():
            legacy_key, scale = legacy_key_for(metric.metric_key, metric.scope)
            if legacy_key is not None:
                result[legacy_key] = metric.value * scale
        result["_source_arbitration"] = {
            "policy_version": self.policy_version,
            "side": self.side,
            "selected_sources": dict(self.selected_sources),
            "unresolved_families": list(self.unresolved_families),
            "violations": list(self.violations),
            "metrics": {
                key: value.to_dict() for key, value in self.metrics.items()
            },
        }
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_team_id": self.canonical_team_id,
            "team_name": self.team_name,
            "side": self.side,
            "metrics": {
                key: value.to_dict() for key, value in self.metrics.items()
            },
            "selected_sources": dict(self.selected_sources),
            "unresolved_families": list(self.unresolved_families),
            "rejected_candidates": [
                dict(candidate) for candidate in self.rejected_candidates
            ],
            "policy_version": self.policy_version,
            "violations": list(self.violations),
        }


@dataclass(frozen=True)
class MatchStatsResolution:
    home: TeamStatsResolution
    away: TeamStatsResolution
    tier: str
    decision_at: datetime
    kickoff_at: datetime
    family_sources: Mapping[str, str]
    selection_reasons: Mapping[str, str]
    policy_version: str = POLICY_VERSION
    cross_competition_context: bool = False
    violations: tuple[str, ...] = ()

    @property
    def pair_coherent(self) -> bool:
        if any(v.startswith("PAIR_COHERENCE") for v in self.violations):
            return False
        for family, source_key in self.family_sources.items():
            if self.home.selected_sources.get(family) != source_key:
                return False
            if self.away.selected_sources.get(family) != source_key:
                return False
        return True

    def to_legacy_stats(
        self,
        home_legacy: Mapping[str, Any] | None = None,
        away_legacy: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        return (
            self.home.to_legacy_stats(home_legacy),
            self.away.to_legacy_stats(away_legacy),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_version": self.policy_version,
            "tier": self.tier,
            "decision_at": self.decision_at.isoformat(),
            "kickoff_at": self.kickoff_at.isoformat(),
            "family_sources": dict(self.family_sources),
            "selection_reasons": dict(self.selection_reasons),
            "pair_coherent": self.pair_coherent,
            "cross_competition_context": self.cross_competition_context,
            "violations": list(self.violations),
            "home": self.home.to_dict(),
            "away": self.away.to_dict(),
        }


@dataclass(frozen=True)
class ArbitrationSettings:
    mode: str
    canary_percent: float

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "canary_percent": self.canary_percent}


@dataclass(frozen=True)
class _CandidateAudit:
    candidate: MetricCandidate
    side: str
    eligible: bool
    reasons: tuple[str, ...]
    cross_competition_context: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "side": self.side,
            "eligible": self.eligible,
            "reasons": list(self.reasons),
            "cross_competition_context": self.cross_competition_context,
            "candidate": self.candidate.to_dict(),
        }


@dataclass(frozen=True)
class _PairOption:
    priority_index: int
    source_key: str
    provider: str
    context: tuple[str | None, str | None, str | None]
    home: tuple[_CandidateAudit, ...]
    away: tuple[_CandidateAudit, ...]


def normalize_tier(tier: str) -> str:
    normalized = (
        str(tier or "")
        .strip()
        .upper()
        .replace("-", "_")
        .replace(" ", "_")
    )
    normalized = {"TIER_A": "A", "TIER_B": "B", "TIER_C": "C"}.get(
        normalized, normalized
    )
    if normalized not in {"A", "B", "C"}:
        raise ValueError(f"UNKNOWN_TEAM_STATS_TIER: {tier!r}")
    return normalized


def validate_arbitration_mode(mode: str | ArbitrationMode | None = None) -> str:
    if isinstance(mode, ArbitrationMode):
        return mode.value
    value = (
        str(mode).strip().lower()
        if mode is not None
        else os.getenv("TEAM_STATS_ARBITRATION_MODE", "legacy").strip().lower()
    )
    if value not in VALID_ARBITRATION_MODES:
        allowed = ", ".join(sorted(VALID_ARBITRATION_MODES))
        raise ValueError(
            f"INVALID_TEAM_STATS_ARBITRATION_MODE: {value!r}; expected one of {allowed}"
        )
    return value


def validate_canary_percent(percent: float | int | str | None = None) -> float:
    raw: float | int | str = (
        percent
        if percent is not None
        else os.getenv(
            "TEAM_STATS_ARBITRATION_CANARY_PERCENT", str(DEFAULT_CANARY_PERCENT)
        )
    )
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"INVALID_TEAM_STATS_ARBITRATION_CANARY_PERCENT: {raw!r}"
        ) from exc
    if not math.isfinite(value) or not 0.0 <= value <= 100.0:
        raise ValueError(
            "INVALID_TEAM_STATS_ARBITRATION_CANARY_PERCENT: "
            f"{raw!r}; expected 0..100"
        )
    return value


def load_arbitration_settings(
    *,
    mode: str | ArbitrationMode | None = None,
    canary_percent: float | int | str | None = None,
) -> ArbitrationSettings:
    """Validate runtime flags eagerly; callers can invoke this during startup."""
    return ArbitrationSettings(
        mode=validate_arbitration_mode(mode),
        canary_percent=validate_canary_percent(canary_percent),
    )


def deterministic_canary_assignment(
    match_id: str | int,
    percentage: float | int | str | None = None,
    *,
    salt: str = POLICY_VERSION,
) -> bool:
    percent = validate_canary_percent(percentage)
    if percent <= 0.0:
        return False
    if percent >= 100.0:
        return True
    if match_id is None or not str(match_id).strip():
        raise ValueError("CANARY_MATCH_ID_REQUIRED")
    digest = hashlib.sha256(f"{salt}:{match_id}".encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:8], byteorder="big") % 1_000_000
    return bucket < round(percent * 10_000)


is_canary_match = deterministic_canary_assignment


def should_use_arbitrated_stats(
    *,
    mode: str | ArbitrationMode | None = None,
    match_id: str | int | None = None,
    canary_percent: float | int | str | None = None,
    model_scope: str | None = None,
) -> bool:
    normalized_mode = validate_arbitration_mode(mode)
    if (
        model_scope is not None
        and _normalize_token(model_scope) in SHADOW_ONLY_MODEL_SCOPES
    ):
        return False
    if normalized_mode == ArbitrationMode.FULL.value:
        return True
    if normalized_mode in {
        ArbitrationMode.LEGACY.value,
        ArbitrationMode.SHADOW.value,
    }:
        return False
    if match_id is None:
        raise ValueError("CANARY_MATCH_ID_REQUIRED")
    return deterministic_canary_assignment(match_id, canary_percent)


def _same(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is right
    return str(left).strip().casefold() == str(right).strip().casefold()


def _candidate_score(candidate: MetricCandidate) -> tuple[Any, ...]:
    def quality(value: float | None, default: float = 0.0) -> float:
        if value is None:
            return default
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return default
        return numeric if math.isfinite(numeric) else default

    available = _as_datetime(candidate.available_at)
    timestamp = available.timestamp() if available is not None else float("-inf")
    return (
        quality(candidate.confidence),
        quality(candidate.quality_score),
        quality(candidate.completeness),
        candidate.sample_size if candidate.sample_size is not None else -1,
        timestamp,
        candidate.candidate_id,
    )


def _base_confidence(candidate: MetricCandidate) -> float:
    try:
        confidence = float(candidate.confidence)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(confidence):
        return 0.0
    return max(0.0, min(1.0, confidence))


def _relative_disagreement(selected: float, alternative: float) -> float:
    denominator = max(abs(selected), abs(alternative), 1e-12)
    return abs(selected - alternative) / denominator


def _disagreement_penalty(
    disagreement: float | None, policy: SourceArbitrationPolicy
) -> float:
    if disagreement is None:
        return 0.0
    return min(
        policy.disagreement_penalty_cap,
        max(0.0, disagreement - policy.disagreement_grace)
        * policy.disagreement_penalty_rate,
    )


def _expected_team_id(
    candidates: Sequence[MetricCandidate],
    explicit_team_id: str | int | None,
) -> tuple[str | None, str | None]:
    if explicit_team_id is not None:
        return _identifier(explicit_team_id), None
    ids = {
        candidate.effective_team_id
        for candidate in candidates
        if candidate.effective_team_id is not None
    }
    if len(ids) == 1:
        return next(iter(ids)), None
    if not ids:
        return None, "CANONICAL_TEAM_ID_MISSING"
    return None, "CANONICAL_TEAM_ID_AMBIGUOUS"


def _team_name(candidates: Sequence[MetricCandidate]) -> str | None:
    counts = Counter(
        str(candidate.team_name).strip()
        for candidate in candidates
        if candidate.team_name and str(candidate.team_name).strip()
    )
    if not counts:
        return None
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]


def _parent_competition_for_side(
    parent_competition: str | Mapping[str, str] | Sequence[str] | None,
    *,
    side: str,
    explicit: str | None,
) -> str | None:
    if explicit is not None:
        return explicit
    if parent_competition is None or isinstance(parent_competition, str):
        return parent_competition
    if isinstance(parent_competition, Mapping):
        value = parent_competition.get(side)
        return str(value) if value is not None else None
    if isinstance(parent_competition, Sequence) and len(parent_competition) == 2:
        value = parent_competition[0 if side == "home" else 1]
        return str(value) if value is not None else None
    raise ValueError(
        "PARENT_COMPETITION_INVALID: expected string, {'home','away'} mapping, "
        "or two-item sequence"
    )


def _candidate_scope_reason(
    candidate: MetricCandidate, side: str, family: str
) -> str | None:
    spec = METRIC_SPECS.get(candidate.metric_key)
    if spec is None:
        return "UNKNOWN_CANONICAL_METRIC"
    if candidate.scope not in spec.allowed_scopes:
        return "METRIC_SCOPE_NOT_ALLOWED"
    if family == VENUE_XG:
        expected = "home" if side == "home" else "away"
        if candidate.scope != expected:
            return "VENUE_SCOPE_SIDE_MISMATCH"
    if family == RECENT_XG:
        if side == "home" and candidate.scope == "away_recent":
            return "RECENT_SCOPE_SIDE_MISMATCH"
        if side == "away" and candidate.scope == "home_recent":
            return "RECENT_SCOPE_SIDE_MISMATCH"
    return None


def _audit_candidate(
    candidate: MetricCandidate,
    *,
    side: str,
    expected_team_id: str | None,
    team_identity_error: str | None,
    decision_at: datetime,
    kickoff_at: datetime,
    competition: str | None,
    season: str | None,
    stage: str | None,
    current_season: str | None,
    short_tournament: bool,
    model_scope: str,
    parent_competition: str | None,
    policy: SourceArbitrationPolicy,
) -> _CandidateAudit:
    reasons: list[str] = []
    cross_competition = False

    derived_family = metric_family(candidate.metric_key, candidate.scope)
    if candidate.family not in KNOWN_FAMILIES:
        reasons.append("UNKNOWN_METRIC_FAMILY")
    elif derived_family != candidate.family:
        reasons.append("METRIC_FAMILY_SCOPE_MISMATCH")

    try:
        numeric_value = float(candidate.value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        numeric_value = float("nan")
    if not math.isfinite(numeric_value):
        reasons.append("METRIC_VALUE_NOT_FINITE")
    else:
        value_error = validate_metric_value(candidate.metric_key, numeric_value)
        if value_error:
            reasons.append(value_error)

    spec = METRIC_SPECS.get(candidate.metric_key)
    if spec is not None and candidate.unit != spec.unit:
        reasons.append("CANONICAL_UNIT_MISMATCH")

    if _normalize_token(candidate.validation_status) not in {
        "valid",
        "ok",
        "verified",
    }:
        reasons.append("CANDIDATE_VALIDATION_FAILED")
    if _normalize_token(candidate.quality_status) not in {
        "eligible",
        "valid",
        "ok",
        "verified",
    }:
        reasons.append("CANDIDATE_QUALITY_NOT_ELIGIBLE")
    if _normalize_token(candidate.identity_status) != "exact":
        reasons.append("CANONICAL_TEAM_IDENTITY_NOT_EXACT")
    if team_identity_error:
        reasons.append(team_identity_error)
    elif candidate.effective_team_id is None:
        reasons.append("CANONICAL_TEAM_ID_MISSING")
    elif expected_team_id is not None and candidate.effective_team_id != expected_team_id:
        reasons.append("CANONICAL_TEAM_ID_MISMATCH")

    if not candidate.competition:
        reasons.append("COMPETITION_MISSING")
    elif competition is not None and not _same(candidate.competition, competition):
        is_nt = _normalize_token(model_scope) in {
            "national_team",
            "national_team_v1",
            "nt",
        }
        if (
            not is_nt
            and parent_competition is not None
            and _same(candidate.competition, parent_competition)
        ):
            cross_competition = True
        else:
            reasons.append(
                "NATIONAL_TEAM_CROSS_COMPETITION_NOT_ALLOWED"
                if is_nt
                else "COMPETITION_MISMATCH"
            )

    if not candidate.season:
        reasons.append("SEASON_MISSING")
    elif season is not None and not _same(candidate.season, season):
        reasons.append("SEASON_MISMATCH")
    if stage is not None and not _same(candidate.stage, stage):
        reasons.append("STAGE_MISMATCH")

    if candidate.family in KNOWN_FAMILIES:
        scope_error = _candidate_scope_reason(candidate, side, candidate.family)
        if scope_error:
            reasons.append(scope_error)
        minimum = policy.min_sample_for(candidate.family, short_tournament)
        if candidate.sample_size is None:
            reasons.append("SAMPLE_SIZE_MISSING")
        elif isinstance(candidate.sample_size, bool):
            reasons.append("SAMPLE_SIZE_NOT_NUMERIC")
        else:
            try:
                numeric_sample = float(candidate.sample_size)
            except (TypeError, ValueError):
                reasons.append("SAMPLE_SIZE_NOT_NUMERIC")
            else:
                if not math.isfinite(numeric_sample):
                    reasons.append("SAMPLE_SIZE_NOT_FINITE")
                elif numeric_sample < minimum:
                    reasons.append(f"INSUFFICIENT_SAMPLE_MIN_{minimum}")

    for field_name, raw_quality in (
        ("CONFIDENCE", candidate.confidence),
        ("COMPLETENESS", candidate.completeness),
        ("QUALITY_SCORE", candidate.quality_score),
    ):
        if raw_quality is None and field_name != "CONFIDENCE":
            continue
        if isinstance(raw_quality, bool):
            reasons.append(f"{field_name}_NOT_NUMERIC")
            continue
        try:
            numeric_quality = float(raw_quality)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            reasons.append(f"{field_name}_NOT_NUMERIC")
            continue
        if not math.isfinite(numeric_quality):
            reasons.append(f"{field_name}_NOT_FINITE")
        elif not 0.0 <= numeric_quality <= 1.0:
            reasons.append(f"{field_name}_OUT_OF_RANGE")

    available_at = _as_datetime(candidate.available_at)
    coverage_end_at = _as_datetime(candidate.coverage_end_at)
    scraped_at = _as_datetime(candidate.scraped_at)
    if available_at is None:
        reasons.append("AVAILABLE_AT_MISSING_OR_INVALID")
    elif available_at > decision_at:
        reasons.append("AVAILABLE_AFTER_DECISION")
    if available_at is not None and available_at >= kickoff_at:
        reasons.append("AVAILABLE_AT_OR_AFTER_KICKOFF")
    if coverage_end_at is None:
        reasons.append("COVERAGE_END_AT_MISSING_OR_INVALID")
    elif coverage_end_at >= kickoff_at:
        reasons.append("COVERAGE_REACHES_OR_PASSES_KICKOFF")
    if (
        available_at is not None
        and coverage_end_at is not None
        and coverage_end_at > available_at
    ):
        reasons.append("COVERAGE_AFTER_AVAILABILITY")
    if scraped_at is None:
        reasons.append("SCRAPED_AT_MISSING_OR_INVALID")
    else:
        if scraped_at > decision_at:
            reasons.append("SCRAPED_AFTER_DECISION")
        if scraped_at >= kickoff_at:
            reasons.append("SCRAPED_AT_OR_AFTER_KICKOFF")

    live_current = candidate.is_current_season or (
        current_season is not None
        and candidate.season is not None
        and _same(candidate.season, current_season)
        and _normalize_token(candidate.snapshot_kind)
        not in {"final", "frozen", "completed", "historical"}
    )
    if live_current:
        freshness_at = scraped_at or available_at
        if freshness_at is None:
            reasons.append("LIVE_SNAPSHOT_FRESHNESS_UNKNOWN")
        elif (decision_at - freshness_at).total_seconds() > (
            policy.max_live_snapshot_age_days * 86_400
        ):
            reasons.append("LIVE_CURRENT_SEASON_SNAPSHOT_STALE")

    # Stable ordering and no repeated errors make traces easier to diff.
    unique_reasons = tuple(dict.fromkeys(reasons))
    return _CandidateAudit(
        candidate=candidate,
        side=side,
        eligible=not unique_reasons,
        reasons=unique_reasons,
        cross_competition_context=cross_competition,
    )


def _context_key(
    candidate: MetricCandidate,
    *,
    competition_bound: bool,
    season_bound: bool,
    stage_bound: bool,
) -> tuple[str | None, str | None, str | None]:
    return (
        str(candidate.competition).strip().casefold()
        if not competition_bound and candidate.competition is not None
        else None,
        str(candidate.season).strip().casefold()
        if not season_bound and candidate.season is not None
        else None,
        str(candidate.stage).strip().casefold()
        if not stage_bound and candidate.stage is not None
        else None,
    )


def _pair_options(
    *,
    family: str,
    priorities: tuple[str, ...],
    home_audits: Sequence[_CandidateAudit],
    away_audits: Sequence[_CandidateAudit],
    competition_bound: bool,
    season_bound: bool,
    stage_bound: bool,
) -> list[_PairOption]:
    options: list[_PairOption] = []
    for priority_index, source_key in enumerate(priorities):
        home_groups: dict[
            tuple[str, tuple[str | None, str | None, str | None]],
            list[_CandidateAudit],
        ] = defaultdict(list)
        away_groups: dict[
            tuple[str, tuple[str | None, str | None, str | None]],
            list[_CandidateAudit],
        ] = defaultdict(list)
        for audit in home_audits:
            candidate = audit.candidate
            if (
                audit.eligible
                and candidate.family == family
                and candidate.source_key == source_key
            ):
                home_groups[
                    (
                        candidate.provider,
                        _context_key(
                            candidate,
                            competition_bound=competition_bound,
                            season_bound=season_bound,
                            stage_bound=stage_bound,
                        ),
                    )
                ].append(audit)
        for audit in away_audits:
            candidate = audit.candidate
            if (
                audit.eligible
                and candidate.family == family
                and candidate.source_key == source_key
            ):
                away_groups[
                    (
                        candidate.provider,
                        _context_key(
                            candidate,
                            competition_bound=competition_bound,
                            season_bound=season_bound,
                            stage_bound=stage_bound,
                        ),
                    )
                ].append(audit)

        for group_key in sorted(
            set(home_groups).intersection(away_groups),
            key=lambda key: repr(key),
        ):
            home_group = home_groups[group_key]
            away_group = away_groups[group_key]
            home_metrics = {
                candidate.candidate.metric_key for candidate in home_group
            }
            away_metrics = {
                candidate.candidate.metric_key for candidate in away_group
            }
            if not home_metrics.intersection(away_metrics):
                continue
            provider, context = group_key
            options.append(
                _PairOption(
                    priority_index=priority_index,
                    source_key=source_key,
                    provider=provider,
                    context=context,
                    home=tuple(home_group),
                    away=tuple(away_group),
                )
            )
    return options


def _option_score(option: _PairOption) -> tuple[Any, ...]:
    home_best = max(
        (_candidate_score(audit.candidate) for audit in option.home),
        default=(),
    )
    away_best = max(
        (_candidate_score(audit.candidate) for audit in option.away),
        default=(),
    )
    return (-option.priority_index, home_best, away_best, option.provider, repr(option.context))


def _best_candidates(
    audits: Sequence[_CandidateAudit],
) -> tuple[dict[tuple[str, str], MetricCandidate], set[str]]:
    grouped: dict[tuple[str, str], list[MetricCandidate]] = defaultdict(list)
    for audit in audits:
        candidate = audit.candidate
        grouped[(candidate.metric_key, candidate.scope)].append(candidate)

    selected: dict[tuple[str, str], MetricCandidate] = {}
    duplicates: set[str] = set()
    for key, candidates in grouped.items():
        ordered = sorted(candidates, key=_candidate_score, reverse=True)
        selected[key] = ordered[0]
        duplicates.update(candidate.candidate_id for candidate in ordered[1:])
    return selected, duplicates


def _matching_alternative(
    option: _PairOption | None,
    *,
    side: str,
    metric_key: str,
    scope: str,
) -> MetricCandidate | None:
    if option is None:
        return None
    audits = option.home if side == "home" else option.away
    candidates = [
        audit.candidate
        for audit in audits
        if audit.candidate.metric_key == metric_key
        and audit.candidate.scope == scope
    ]
    return max(candidates, key=_candidate_score) if candidates else None


def _metric_rejections(
    candidate: MetricCandidate,
    *,
    all_audits: Sequence[_CandidateAudit],
    duplicate_ids: set[str],
) -> tuple[Mapping[str, Any], ...]:
    rejected: list[Mapping[str, Any]] = []
    for audit in all_audits:
        alternative = audit.candidate
        if (
            alternative.metric_key != candidate.metric_key
            or alternative.scope != candidate.scope
            or alternative.candidate_id == candidate.candidate_id
        ):
            continue
        if not audit.eligible:
            reasons = audit.reasons
        elif alternative.candidate_id in duplicate_ids:
            reasons = ("DUPLICATE_SNAPSHOT_LOWER_QUALITY",)
        elif alternative.source_key != candidate.source_key:
            reasons = ("LOWER_SOURCE_PRIORITY_OR_DISAGREEMENT_ONLY",)
        elif alternative.provider != candidate.provider:
            reasons = ("PAIR_PROVIDER_NOT_SELECTED",)
        else:
            reasons = ("DUPLICATE_METRIC_NOT_SELECTED",)
        rejected.append(
            {
                "candidate_id": alternative.candidate_id,
                "provider": alternative.provider,
                "source_key": alternative.source_key,
                "value": alternative.value,
                "reasons": list(reasons),
            }
        )
    return tuple(
        sorted(
            rejected,
            key=lambda row: (
                str(row["provider"]),
                str(row["source_key"]),
                str(row["candidate_id"]),
            ),
        )
    )


def _team_rejection_trace(
    audits: Sequence[_CandidateAudit], selected_ids: set[str]
) -> tuple[Mapping[str, Any], ...]:
    trace: list[Mapping[str, Any]] = []
    for audit in audits:
        candidate = audit.candidate
        if candidate.candidate_id in selected_ids:
            continue
        row = audit.to_dict()
        if audit.eligible:
            row["eligible"] = False
            row["reasons"] = ["NOT_SELECTED_BY_PAIR_SOURCE_POLICY"]
        trace.append(row)
    return tuple(trace)


def _resolved_metric(
    candidate: MetricCandidate,
    *,
    side: str,
    family: str,
    selection_reason: str,
    alternative: MetricCandidate | None,
    policy: SourceArbitrationPolicy,
    all_audits: Sequence[_CandidateAudit],
    duplicate_ids: set[str],
    cross_competition_context: bool,
) -> ResolvedMetric:
    value = float(candidate.value)  # eligibility already proved finite
    disagreement = (
        _relative_disagreement(value, float(alternative.value))
        if alternative is not None
        else None
    )
    penalty = _disagreement_penalty(disagreement, policy)
    base_confidence = _base_confidence(candidate)
    confidence = max(0.0, base_confidence - penalty)
    provenance = {
        "candidate_id": candidate.candidate_id,
        "snapshot_id": candidate.snapshot_id,
        "provider": candidate.provider,
        "source": candidate.source,
        "source_key": candidate.source_key,
        "provider_field": candidate.provider_field,
        "canonical_team_id": candidate.effective_team_id,
        "team_name": candidate.team_name,
        "competition": candidate.competition,
        "season": candidate.season,
        "stage": candidate.stage,
        "scope": candidate.scope,
        "available_at": _iso(candidate.available_at),
        "coverage_end_at": _iso(candidate.coverage_end_at),
        "scraped_at": _iso(candidate.scraped_at),
        "sample_size": candidate.sample_size,
        "policy_version": policy.version,
        "selection_reason": selection_reason,
        "context_label": (
            "CROSS_COMPETITION_CONTEXT"
            if cross_competition_context
            else candidate.context_label
        ),
        "disagreement_provider": alternative.provider if alternative else None,
        "disagreement_source_key": alternative.source_key if alternative else None,
        "disagreement_value": (
            float(alternative.value) if alternative is not None else None
        ),
    }
    return ResolvedMetric(
        metric_key=candidate.metric_key,
        family=family,
        value=value,
        unit=candidate.unit or METRIC_SPECS[candidate.metric_key].unit,
        provider=candidate.provider,
        source_key=candidate.source_key or candidate.provider,
        source=candidate.source,
        scope=candidate.scope,
        sample_size=float(candidate.sample_size or 0),
        confidence=round(confidence, 6),
        base_confidence=round(base_confidence, 6),
        disagreement=round(disagreement, 6) if disagreement is not None else None,
        disagreement_penalty=round(penalty, 6),
        selection_reason=selection_reason,
        provenance=provenance,
        rejected_alternatives=_metric_rejections(
            candidate,
            all_audits=all_audits,
            duplicate_ids=duplicate_ids,
        ),
    )


def _storage_key(
    metrics: Mapping[str, ResolvedMetric], resolved: ResolvedMetric
) -> str:
    if resolved.metric_key not in metrics:
        return resolved.metric_key
    scoped = f"{resolved.metric_key}@{resolved.scope}"
    if scoped not in metrics:
        return scoped
    index = 2
    while f"{scoped}#{index}" in metrics:
        index += 1
    return f"{scoped}#{index}"


def resolve_match_stats(
    home_candidates: list[MetricCandidate],
    away_candidates: list[MetricCandidate],
    *,
    tier: str,
    decision_at: datetime | str,
    kickoff_at: datetime | str,
    policy: SourceArbitrationPolicy = TEAM_STATS_SOURCE_POLICY_V2,
    competition: str | None = None,
    season: str | None = None,
    stage: str | None = None,
    home_team_id: str | int | None = None,
    away_team_id: str | int | None = None,
    current_season: str | None = None,
    short_tournament: bool = False,
    model_scope: str = "club",
    parent_competition: str | Mapping[str, str] | Sequence[str] | None = None,
    home_parent_competition: str | None = None,
    away_parent_competition: str | None = None,
) -> MatchStatsResolution:
    """Resolve a match using one provider/source per family for both teams.

    ``competition``, ``season``, ``stage`` and explicit team IDs make the
    target context fully closed.  When IDs are omitted, each side must contain
    exactly one canonical ID.  A cup may use an explicitly supplied
    ``parent_competition``; such selections are labelled
    ``CROSS_COMPETITION_CONTEXT``.  National-team contexts never permit that
    exception.
    """
    normalized_tier = normalize_tier(tier)
    decision = _as_datetime(decision_at)
    kickoff = _as_datetime(kickoff_at)
    if decision is None:
        raise ValueError("DECISION_AT_MISSING_OR_INVALID")
    if kickoff is None:
        raise ValueError("KICKOFF_AT_MISSING_OR_INVALID")
    if decision > kickoff:
        raise ValueError("DECISION_AFTER_KICKOFF")
    if not isinstance(policy, SourceArbitrationPolicy):
        raise TypeError("policy must be SourceArbitrationPolicy")
    for side, candidates in (
        ("home", home_candidates),
        ("away", away_candidates),
    ):
        if not isinstance(candidates, list):
            raise TypeError(f"{side}_candidates must be list[MetricCandidate]")
        if any(not isinstance(candidate, MetricCandidate) for candidate in candidates):
            raise TypeError(f"{side}_candidates must contain MetricCandidate only")

    expected_home_id, home_identity_error = _expected_team_id(
        home_candidates, home_team_id
    )
    expected_away_id, away_identity_error = _expected_team_id(
        away_candidates, away_team_id
    )
    resolved_home_parent = _parent_competition_for_side(
        parent_competition,
        side="home",
        explicit=home_parent_competition,
    )
    resolved_away_parent = _parent_competition_for_side(
        parent_competition,
        side="away",
        explicit=away_parent_competition,
    )

    home_audits = [
        _audit_candidate(
            candidate,
            side="home",
            expected_team_id=expected_home_id,
            team_identity_error=home_identity_error,
            decision_at=decision,
            kickoff_at=kickoff,
            competition=competition,
            season=season,
            stage=stage,
            current_season=current_season,
            short_tournament=short_tournament,
            model_scope=model_scope,
            parent_competition=resolved_home_parent,
            policy=policy,
        )
        for candidate in home_candidates
    ]
    away_audits = [
        _audit_candidate(
            candidate,
            side="away",
            expected_team_id=expected_away_id,
            team_identity_error=away_identity_error,
            decision_at=decision,
            kickoff_at=kickoff,
            competition=competition,
            season=season,
            stage=stage,
            current_season=current_season,
            short_tournament=short_tournament,
            model_scope=model_scope,
            parent_competition=resolved_away_parent,
            policy=policy,
        )
        for candidate in away_candidates
    ]

    candidate_families = {
        candidate.family
        for candidate in home_candidates + away_candidates
        if candidate.family in KNOWN_FAMILIES
    }
    ordered_families = [
        family for family in _FAMILY_ORDER if family in candidate_families
    ]

    home_metrics: dict[str, ResolvedMetric] = {}
    away_metrics: dict[str, ResolvedMetric] = {}
    family_sources: dict[str, str] = {}
    selection_reasons: dict[str, str] = {}
    unresolved: list[str] = []
    violations: list[str] = []
    cross_competition = False
    selected_home_ids: set[str] = set()
    selected_away_ids: set[str] = set()
    if not ordered_families:
        violations.append("PAIR_COHERENCE_NO_CANDIDATE_FAMILIES")

    for family in ordered_families:
        priorities = policy.priorities_for(normalized_tier, family)
        options = _pair_options(
            family=family,
            priorities=priorities,
            home_audits=home_audits,
            away_audits=away_audits,
            competition_bound=competition is not None,
            season_bound=season is not None,
            stage_bound=stage is not None,
        )
        if not options:
            unresolved.append(family)
            violations.append(f"PAIR_COHERENCE_SOURCE_UNAVAILABLE:{family}")
            continue

        selected_option = max(options, key=_option_score)
        later_options = [
            option
            for option in options
            if option.priority_index > selected_option.priority_index
        ]
        second_option = (
            max(later_options, key=_option_score) if later_options else None
        )
        primary_or_fallback = (
            "PRIMARY" if selected_option.priority_index == 0 else "FALLBACK"
        )
        reason = (
            f"PAIR_COHERENT_{primary_or_fallback}:TIER_{normalized_tier}:"
            f"{family}:{selected_option.source_key}"
        )
        family_sources[family] = selected_option.source_key
        selection_reasons[family] = reason

        selected_home, home_duplicates = _best_candidates(selected_option.home)
        selected_away, away_duplicates = _best_candidates(selected_option.away)
        for side, selected, duplicate_ids, all_audits, target in (
            (
                "home",
                selected_home,
                home_duplicates,
                home_audits,
                home_metrics,
            ),
            (
                "away",
                selected_away,
                away_duplicates,
                away_audits,
                away_metrics,
            ),
        ):
            for (metric_key, metric_scope), candidate in sorted(selected.items()):
                alternative = _matching_alternative(
                    second_option,
                    side=side,
                    metric_key=metric_key,
                    scope=metric_scope,
                )
                candidate_audit = next(
                    audit
                    for audit in (
                        selected_option.home
                        if side == "home"
                        else selected_option.away
                    )
                    if audit.candidate.candidate_id == candidate.candidate_id
                )
                resolved = _resolved_metric(
                    candidate,
                    side=side,
                    family=family,
                    selection_reason=reason,
                    alternative=alternative,
                    policy=policy,
                    all_audits=all_audits,
                    duplicate_ids=duplicate_ids,
                    cross_competition_context=candidate_audit.cross_competition_context,
                )
                target[_storage_key(target, resolved)] = resolved
                (
                    selected_home_ids if side == "home" else selected_away_ids
                ).add(candidate.candidate_id)
                cross_competition = (
                    cross_competition
                    or candidate_audit.cross_competition_context
                )

    home_selected_sources = dict(family_sources)
    away_selected_sources = dict(family_sources)
    home_resolution = TeamStatsResolution(
        canonical_team_id=expected_home_id,
        team_name=_team_name(home_candidates),
        side="home",
        metrics=home_metrics,
        selected_sources=home_selected_sources,
        unresolved_families=tuple(unresolved),
        rejected_candidates=_team_rejection_trace(
            home_audits, selected_home_ids
        ),
        policy_version=policy.version,
        violations=tuple(violations),
    )
    away_resolution = TeamStatsResolution(
        canonical_team_id=expected_away_id,
        team_name=_team_name(away_candidates),
        side="away",
        metrics=away_metrics,
        selected_sources=away_selected_sources,
        unresolved_families=tuple(unresolved),
        rejected_candidates=_team_rejection_trace(
            away_audits, selected_away_ids
        ),
        policy_version=policy.version,
        violations=tuple(violations),
    )
    return MatchStatsResolution(
        home=home_resolution,
        away=away_resolution,
        tier=normalized_tier,
        decision_at=decision,
        kickoff_at=kickoff,
        family_sources=family_sources,
        selection_reasons=selection_reasons,
        policy_version=policy.version,
        cross_competition_context=cross_competition,
        violations=tuple(violations),
    )


def project_resolved_stats(
    resolution: MatchStatsResolution,
    home_legacy: Mapping[str, Any] | None = None,
    away_legacy: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(resolution, MatchStatsResolution):
        raise TypeError("resolution must be MatchStatsResolution")
    return resolution.to_legacy_stats(home_legacy, away_legacy)


__all__ = [
    "ArbitrationMode",
    "ArbitrationSettings",
    "DEFAULT_SOURCE_POLICY",
    "FamilyPolicy",
    "GOALS_PROXY",
    "MAX_LIVE_SNAPSHOT_AGE_DAYS",
    "MatchStatsResolution",
    "MetricCandidate",
    "PIT_GOALS",
    "POLICY_VERSION",
    "ResolvedMetric",
    "SOFASCORE",
    "SOFASCORE_PIT",
    "SHADOW_ONLY_MODEL_SCOPES",
    "SourceArbitrationPolicy",
    "TEAM_STATS_SOURCE_POLICY_V2",
    "TSDL",
    "TeamStatsResolution",
    "V2_SOURCE_POLICY",
    "VALID_ARBITRATION_MODES",
    "VENUE_GENERIC",
    "WHOSCORED",
    "deterministic_canary_assignment",
    "is_canary_match",
    "load_arbitration_settings",
    "normalize_provider",
    "normalize_source_key",
    "normalize_tier",
    "project_resolved_stats",
    "resolve_match_stats",
    "should_use_arbitrated_stats",
    "validate_arbitration_mode",
    "validate_canary_percent",
]
