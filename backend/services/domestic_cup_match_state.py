"""Canonical domestic-cup match-state evidence and resolution.

This module owns the difficult part of cup semantics: provider evidence,
neutral venues, leg identity, and the regulation-time aggregate entering leg
two.  Callers receive one fail-closed value object; they do not reproduce tie
pairing rules themselves.

The resolver is read-only.  Observation persistence is an explicit ingestion
operation and leaves transaction ownership with its caller.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
import re
from typing import Any, Mapping

from sqlalchemy import inspect
from sqlalchemy.orm import Session

from backend.core.domestic_competitions import (
    canonical_round_name,
    competition_spec,
    parse_round_number,
)
from backend.core.domestic_cup_formats import (
    DOMESTIC_CUP_FORMAT_CHECKSUM,
    DOMESTIC_CUP_FORMAT_VERSION,
    canonical_round_code,
    canonical_stage_code,
    resolve_domestic_cup_format,
)
from backend.core.league_seasons import canonical_season_from_name
from backend.models.database import (
    DomesticCupMatchStateObservation,
    Match,
    MatchCompetitionContext as MatchCompetitionContextRow,
)
from backend.services.match_competition_context import (
    MatchCompetitionContext,
    canonical_domestic_tie_id,
    resolve_match_competition_context,
)


MATCH_STATE_RESOLVER_VERSION = "domestic_cup_match_state_v3"
OBSERVATION_POLICY_VERSION = "domestic_cup_match_state_observation_v3"
CAPTURE_MODE_ENV = "DOMESTIC_CUP_MATCH_STATE_SHADOW_MODE"

_TIE_FORMATS = {"SINGLE_LEG", "TWO_LEG", "UNKNOWN"}
_VENUE_MODES = {"HOME", "NEUTRAL", "UNKNOWN"}
_RESULT_PERIOD_STATUSES = {
    "REGULATION_90", "EXTRA_TIME", "PENALTIES", "UNKNOWN",
}
_EVIDENCE_MODES = {"FORWARD_PIT", "RECONSTRUCTED"}


@dataclass(frozen=True)
class DomesticCupMatchState:
    match_id: int
    competition_key: str
    season_key: str | None
    tie_state: str
    tie_format: str
    leg_number: int | None
    venue_mode: str
    round_name: str | None
    round_number: int | None
    stage_code: str | None = None
    round_code: str | None = None
    tie_id: str | None = None
    format_family: str | None = None
    format_resolution_status: str = "UNRESOLVED"
    parent_resolution_status: str = "UNRESOLVED"
    format_evidence_mode: str = "FORWARD_PIT"
    first_leg_match_id: int | None = None
    aggregate_home: int | None = None
    aggregate_away: int | None = None
    aggregate_leader: str = "UNKNOWN"
    resolution_status: str = "UNKNOWN"
    evidence_mode: str = "FORWARD_PIT"
    reason_codes: tuple[str, ...] = ()
    provenance: Mapping[str, Any] = field(default_factory=dict)
    resolver_version: str = MATCH_STATE_RESOLVER_VERSION
    resolved_as_of: datetime = field(default_factory=datetime.utcnow)

    @property
    def is_known(self) -> bool:
        return self.tie_state not in {
            "UNKNOWN", "TWO_LEG_SECOND_AGGREGATE_UNAVAILABLE",
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_id": self.match_id,
            "competition_key": self.competition_key,
            "season_key": self.season_key,
            "tie_state": self.tie_state,
            "tie_format": self.tie_format,
            "leg_number": self.leg_number,
            "venue_mode": self.venue_mode,
            "stage_code": self.stage_code,
            "round_name": self.round_name,
            "round_code": self.round_code,
            "round_number": self.round_number,
            "tie_id": self.tie_id,
            "format_family": self.format_family,
            "format_resolution_status": self.format_resolution_status,
            "parent_resolution_status": self.parent_resolution_status,
            "format_evidence_mode": self.format_evidence_mode,
            "first_leg_match_id": self.first_leg_match_id,
            "aggregate": (
                {
                    "home": self.aggregate_home,
                    "away": self.aggregate_away,
                    "leader": self.aggregate_leader,
                }
                if self.aggregate_home is not None and self.aggregate_away is not None
                else None
            ),
            "resolution_status": self.resolution_status,
            "evidence_mode": self.evidence_mode,
            "reason_codes": list(self.reason_codes),
            "provenance": dict(self.provenance),
            "resolver_version": self.resolver_version,
            "resolved_as_of": self.resolved_as_of.isoformat(),
        }


def capture_mode() -> str:
    value = os.getenv(CAPTURE_MODE_ENV, "capture").strip().casefold()
    return value if value in {"capture", "off"} else "off"


def _value(source: MatchCompetitionContext | Mapping[str, Any] | None, key: str) -> Any:
    if source is None:
        return None
    if isinstance(source, Mapping):
        return source.get(key)
    return getattr(source, key, None)


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _bool_or_none(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().casefold()
        if lowered in {"true", "yes", "1", "neutral"}:
            return True
        if lowered in {"false", "no", "0", "home"}:
            return False
    return None


def _enum(value: Any, allowed: set[str], default: str = "UNKNOWN") -> str:
    normalized = str(value or default).strip().upper().replace("-", "_")
    return normalized if normalized in allowed else default


def _leg_from_round(round_name: str | None) -> int | None:
    text = str(round_name or "").casefold()
    if re.search(r"\b(?:1st|first)\s+leg\b", text):
        return 1
    if re.search(r"\b(?:2nd|second)\s+leg\b", text):
        return 2
    return None


def _canonical_round_number(value: Any, round_name: str | None) -> int | None:
    explicit = _int_or_none(value)
    parsed = parse_round_number(round_name)
    leg = _leg_from_round(round_name)
    if explicit is not None and parsed is None and leg == explicit:
        return None
    return explicit if explicit is not None else parsed


def _round_key(round_name: str | None, round_number: int | None) -> str:
    text = str(round_name or "").casefold()
    text = re.sub(r"\b(?:1st|2nd|first|second)\s+leg\b", " ", text)
    text = re.sub(
        r"\b(?:tied|level|leading|trailing)\s+on\s+aggregate\b", " ", text,
    )
    normalized = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return normalized or (f"round:{round_number}" if round_number is not None else "")


def _provider_name(provider: str | None, source: str | None) -> str:
    candidate = str(provider or "").strip().casefold()
    if candidate:
        return candidate
    prefix = str(source or "unknown").strip().casefold().split("_", 1)[0]
    return prefix or "unknown"


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _score_or_none(value: Any) -> int | None:
    parsed = _int_or_none(value)
    return parsed if parsed is not None and parsed >= 0 else None


def persist_match_state_observation(
    db: Session,
    match: Match,
    observation: Mapping[str, Any],
    *,
    provider: str | None = None,
    evidence_mode: str = "FORWARD_PIT",
    observed_at: datetime | None = None,
) -> DomesticCupMatchStateObservation | None:
    """Normalize and append one provider observation, idempotently.

    The caller owns commit/rollback.  In capture ``off`` mode this is a no-op.
    """
    if capture_mode() != "capture":
        return None
    spec = competition_spec(getattr(match, "league", None))
    if not spec or spec.kind != "DOMESTIC_CUP":
        return None
    if not _observation_table_available(db):
        return None

    mode = _enum(evidence_mode, _EVIDENCE_MODES, "RECONSTRUCTED")
    source = str(observation.get("source") or provider or "unknown")
    provider_name = _provider_name(provider, source)
    decision_at = observed_at or observation.get("observed_at") or datetime.utcnow()
    if not isinstance(decision_at, datetime):
        try:
            decision_at = datetime.fromisoformat(str(decision_at).replace("Z", "+00:00")).replace(tzinfo=None)
        except (TypeError, ValueError):
            decision_at = datetime.utcnow()
    raw_season = str(getattr(match, "season", "") or "")
    season_key = canonical_season_from_name(spec.name, raw_season) or raw_season or None

    round_name = str(observation.get("round_name") or "").strip() or None
    round_number = _canonical_round_number(
        observation.get("round_number"), round_name,
    )
    round_name = canonical_round_name(round_name, round_number)
    round_code = str(observation.get("round_code") or "").strip().upper() or canonical_round_code(
        round_name, round_number,
    )
    stage_code = str(observation.get("stage_code") or "").strip().upper() or canonical_stage_code(
        round_code,
    )
    leg_number = _int_or_none(observation.get("leg_number")) or _leg_from_round(round_name)
    tie_format = _enum(observation.get("tie_format"), _TIE_FORMATS)
    if tie_format == "UNKNOWN" and leg_number in {1, 2}:
        tie_format = "TWO_LEG"
    neutral_site = _bool_or_none(observation.get("neutral_site"))
    venue_mode = _enum(observation.get("venue_mode"), _VENUE_MODES)
    if venue_mode == "UNKNOWN" and neutral_site is not None:
        venue_mode = "NEUTRAL" if neutral_site else "HOME"
    format_lookup = resolve_domestic_cup_format(
        spec.name,
        season_key,
        round_name,
        round_number,
        observed_at=decision_at,
    )
    format_rule = format_lookup.rule
    format_conflicts: list[str] = []
    if format_rule is not None:
        if tie_format != "UNKNOWN" and tie_format != format_rule.tie_format:
            format_conflicts.append("CUP_MATCH_STATE_TIE_FORMAT_RULE_CONFLICT")
        if venue_mode != "UNKNOWN" and venue_mode != format_rule.venue_mode:
            format_conflicts.append("CUP_MATCH_STATE_VENUE_RULE_CONFLICT")
        if stage_code and stage_code != format_rule.stage_code:
            format_conflicts.append("CUP_MATCH_STATE_STAGE_RULE_CONFLICT")
        if tie_format == "UNKNOWN":
            tie_format = format_rule.tie_format
        if venue_mode == "UNKNOWN":
            venue_mode = format_rule.venue_mode
        if not stage_code:
            stage_code = format_rule.stage_code
        if not round_code:
            round_code = format_rule.round_code
    provider_tie_id = str(observation.get("tie_id") or "").strip() or None
    tie_id = provider_tie_id or canonical_domestic_tie_id(
        competition_key=spec.name,
        season_key=season_key,
        round_code=round_code,
        home_canonical_team_id=match.home_canonical_team_id,
        away_canonical_team_id=match.away_canonical_team_id,
    )
    if format_conflicts:
        format_status = "CONFLICT"
    elif tie_format in {"SINGLE_LEG", "TWO_LEG"} and venue_mode in {"HOME", "NEUTRAL"} and round_code:
        format_status = "READY" if format_lookup.resolution_status == "READY" else "PARTIAL"
    else:
        format_status = format_lookup.resolution_status
    result_period_status = _enum(
        observation.get("result_period_status"), _RESULT_PERIOD_STATUSES,
    )
    normalized = {
        "match_id": int(match.id),
        "provider": provider_name,
        "source": source,
        "evidence_mode": mode,
        "competition_key": spec.name,
        "season_key": season_key,
        "observed_at": decision_at.isoformat(),
        "stage_code": stage_code,
        "round_name": round_name,
        "round_code": round_code,
        "round_number": round_number,
        "tie_id": tie_id,
        "tie_format": tie_format,
        "leg_number": leg_number,
        "venue_mode": venue_mode,
        "format_family": format_rule.format_family if format_rule else format_lookup.format_family,
        "format_resolution_status": format_status,
        "format_rule_version": DOMESTIC_CUP_FORMAT_VERSION,
        "format_rule_checksum": DOMESTIC_CUP_FORMAT_CHECKSUM,
        "neutral_site": neutral_site,
        "regulation_home_score": _score_or_none(observation.get("regulation_home_score")),
        "regulation_away_score": _score_or_none(observation.get("regulation_away_score")),
        "result_period_status": result_period_status,
    }
    raw_payload_hash = hashlib.sha256(
        _canonical_json(dict(observation)).encode()
    ).hexdigest()
    payload_hash = hashlib.sha256(_canonical_json({
        **normalized,
        "raw_payload_hash": raw_payload_hash,
    }).encode()).hexdigest()
    observation_id = hashlib.sha256(
        f"{OBSERVATION_POLICY_VERSION}:{payload_hash}".encode()
    ).hexdigest()
    existing = db.query(DomesticCupMatchStateObservation).filter_by(
        observation_id=observation_id,
    ).one_or_none()
    if existing is not None:
        return existing
    reasons: list[str] = []
    if tie_format == "UNKNOWN":
        reasons.append("CUP_MATCH_STATE_TIE_FORMAT_UNOBSERVED")
    if venue_mode == "UNKNOWN":
        reasons.append("CUP_MATCH_STATE_VENUE_UNOBSERVED")
    reasons.extend(format_lookup.reason_codes)
    reasons.extend(format_conflicts)
    if tie_format == "TWO_LEG" and tie_id is None:
        reasons.append("CUP_MATCH_STATE_TIE_ID_UNRESOLVED")
    row = DomesticCupMatchStateObservation(
        observation_id=observation_id,
        match_id=int(match.id),
        provider=provider_name,
        source=source,
        evidence_mode=mode,
        competition_key=spec.name,
        season_key=season_key,
        observed_at=decision_at,
        stage_code=stage_code,
        round_name=round_name,
        round_code=round_code,
        round_number=round_number,
        tie_id=tie_id,
        tie_format=tie_format,
        leg_number=leg_number,
        venue_mode=venue_mode,
        format_family=normalized["format_family"],
        format_resolution_status=format_status,
        format_rule_version=DOMESTIC_CUP_FORMAT_VERSION,
        format_rule_checksum=DOMESTIC_CUP_FORMAT_CHECKSUM,
        neutral_site=neutral_site,
        regulation_home_score=normalized["regulation_home_score"],
        regulation_away_score=normalized["regulation_away_score"],
        result_period_status=result_period_status,
        raw_payload_hash=raw_payload_hash,
        reason_codes_json=reasons,
        provenance_json={
            "observation_policy_version": OBSERVATION_POLICY_VERSION,
            "provider_match_id": observation.get("provider_match_id"),
            "format_rule_source": format_rule.source if format_rule else None,
            "format_rule_sources": list(format_rule.source_urls) if format_rule else [],
            "format_rule_version": DOMESTIC_CUP_FORMAT_VERSION,
            "format_rule_checksum": DOMESTIC_CUP_FORMAT_CHECKSUM,
            "format_lookup_status": format_lookup.resolution_status,
            "tie_id_source": "provider" if provider_tie_id else "deterministic_v1" if tie_id else None,
            "tie_format_source": (
                "provider" if observation.get("tie_format") else
                format_rule.source if format_rule else None
            ),
            "venue_mode_source": (
                "provider" if observation.get("venue_mode") is not None
                or neutral_site is not None else
                format_rule.source if format_rule else None
            ),
        },
    )
    db.add(row)
    db.flush()
    return row


def _observation_table_available(db: Session) -> bool:
    # Inspect through the session connection.  Inspecting the Engine may check
    # out and roll back the same SQLite in-memory connection, discarding an
    # observation that the caller deliberately has not committed yet.
    connection = db.connection()
    return inspect(connection).has_table(
        DomesticCupMatchStateObservation.__tablename__,
    )


def _latest_provider_observations(
    db: Session,
    match_id: int,
    as_of: datetime,
) -> list[DomesticCupMatchStateObservation]:
    if not _observation_table_available(db):
        return []
    rows = db.query(DomesticCupMatchStateObservation).filter(
        DomesticCupMatchStateObservation.match_id == match_id,
        DomesticCupMatchStateObservation.observed_at <= as_of,
    ).order_by(
        DomesticCupMatchStateObservation.observed_at.desc(),
        DomesticCupMatchStateObservation.id.desc(),
    ).all()
    return rows


def _latest_rows_by_provider(
    rows: list[DomesticCupMatchStateObservation],
) -> list[DomesticCupMatchStateObservation]:
    selected: dict[str, DomesticCupMatchStateObservation] = {}
    for row in rows:
        selected.setdefault(row.provider, row)
    return list(selected.values())


def _consensus(
    rows: list[DomesticCupMatchStateObservation],
    field_name: str,
    unknown: Any,
) -> tuple[Any, bool, list[str], list[str]]:
    selected: dict[str, DomesticCupMatchStateObservation] = {}
    for row in rows:
        value = getattr(row, field_name)
        if value in (None, "", "UNKNOWN"):
            continue
        # A sparse refresh must not erase richer evidence previously seen from
        # the same provider.  Rows arrive newest-first, so retain the latest
        # known value per provider and ignore that provider's older revisions.
        selected.setdefault(row.provider, row)
    values: dict[str, list[DomesticCupMatchStateObservation]] = {}
    for row in selected.values():
        values.setdefault(str(getattr(row, field_name)), []).append(row)
    evidence_modes = sorted({row.evidence_mode for row in selected.values()})
    if len(values) > 1:
        return unknown, True, sorted({
            row.provider for candidates in values.values() for row in candidates
        }), evidence_modes
    if not values:
        return unknown, False, [], []
    selected_value = next(iter(values))
    providers = [row.provider for row in next(iter(values.values()))]
    if field_name in {"round_number", "leg_number"}:
        return int(selected_value), False, providers, evidence_modes
    return selected_value, False, providers, evidence_modes


def _round_consensus(
    rows: list[DomesticCupMatchStateObservation],
) -> tuple[str | None, bool, list[str], list[str]]:
    selected: dict[str, DomesticCupMatchStateObservation] = {}
    for row in rows:
        if not row.round_name:
            continue
        key = _round_key(row.round_name, row.round_number)
        if key and row.provider not in selected:
            selected[row.provider] = row
    values: dict[str, list[DomesticCupMatchStateObservation]] = {}
    for row in selected.values():
        values.setdefault(
            _round_key(row.round_name, row.round_number), [],
        ).append(row)
    evidence_modes = sorted({row.evidence_mode for row in selected.values()})
    if len(values) > 1:
        return None, True, sorted({
            row.provider for candidates in values.values() for row in candidates
        }), evidence_modes
    if not values:
        return None, False, [], []
    candidates = next(iter(values.values()))
    selected = max(
        candidates,
        key=lambda row: (len(str(row.round_name or "")), row.observed_at, row.id),
    )
    return (
        selected.round_name,
        False,
        [row.provider for row in candidates],
        evidence_modes,
    )


def _first_leg_result(
    db: Session,
    match: Match,
    *,
    competition_key: str,
    season_key: str | None,
    tie_id: str,
    event_as_of: datetime,
    available_as_of: datetime,
    allow_reconstructed_context: bool = False,
) -> tuple[Match | None, list[str]]:
    if not match.match_date:
        return None, ["CUP_MATCH_STATE_KICKOFF_MISSING"]
    if match.home_canonical_team_id is None or match.away_canonical_team_id is None:
        return None, ["CUP_MATCH_STATE_CANONICAL_PAIR_REQUIRED"]
    query = (
        db.query(Match, MatchCompetitionContextRow)
        .join(MatchCompetitionContextRow, MatchCompetitionContextRow.match_id == Match.id)
        .filter(
            Match.id != match.id,
            Match.status == "finished",
            Match.match_date.isnot(None),
            Match.match_date < match.match_date,
            Match.match_date <= event_as_of,
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            MatchCompetitionContextRow.competition_key == competition_key,
            MatchCompetitionContextRow.season_key == season_key,
            MatchCompetitionContextRow.tie_format == "TWO_LEG",
            MatchCompetitionContextRow.leg_number == 1,
            MatchCompetitionContextRow.tie_id == tie_id,
            Match.home_canonical_team_id.in_((
                match.home_canonical_team_id, match.away_canonical_team_id,
            )),
            Match.away_canonical_team_id.in_((
                match.home_canonical_team_id, match.away_canonical_team_id,
            )),
        )
    )
    if not allow_reconstructed_context:
        query = query.filter(
            MatchCompetitionContextRow.observed_at <= available_as_of,
        )
    rows = query.order_by(Match.match_date.desc(), Match.id.desc()).all()
    exact = [
        candidate
        for candidate, context in rows
        if candidate.home_canonical_team_id != candidate.away_canonical_team_id
        and {candidate.home_canonical_team_id, candidate.away_canonical_team_id}
        == {match.home_canonical_team_id, match.away_canonical_team_id}
        and getattr(context, "tie_id", None) == tie_id
    ]
    if not exact:
        return None, ["CUP_MATCH_STATE_FIRST_LEG_NOT_FOUND"]
    if len(exact) > 1:
        return None, ["CUP_MATCH_STATE_FIRST_LEG_AMBIGUOUS"]
    return exact[0], []


def resolve_domestic_cup_match_state(
    db: Session,
    match: Match,
    competition_context: MatchCompetitionContext | Mapping[str, Any] | None = None,
    *,
    as_of: datetime | None = None,
    event_as_of: datetime | None = None,
) -> DomesticCupMatchState | None:
    """Resolve one PIT-safe canonical cup state; never mutate the database."""
    spec = competition_spec(getattr(match, "league", None))
    if not spec or spec.kind != "DOMESTIC_CUP":
        return None
    decision_at = as_of or datetime.utcnow()
    event_cutoff = event_as_of or decision_at
    context = competition_context or resolve_match_competition_context(
        db, match, as_of=decision_at,
    )
    raw_season = str(getattr(match, "season", "") or "")
    season_key = (
        _value(context, "season_key")
        or canonical_season_from_name(spec.name, raw_season)
        or raw_season
        or None
    )
    observations = _latest_provider_observations(db, int(match.id), decision_at)
    latest_provider_rows = _latest_rows_by_provider(observations)
    has_reconstructed_evidence = any(
        row.evidence_mode == "RECONSTRUCTED" for row in latest_provider_rows
    )
    context_provenance = _value(context, "provenance") or {}
    context_reconstructed = bool(
        isinstance(context_provenance, Mapping)
        and context_provenance.get("match_metadata_evidence_mode") == "RECONSTRUCTED"
    )
    reasons: list[str] = []
    provenance: dict[str, Any] = {
        "observation_ids": [row.observation_id for row in observations],
        "observation_count": len(observations),
        "providers": sorted(row.provider for row in latest_provider_rows),
        "context_resolver_version": _value(context, "resolver_version"),
    }

    tie_format, tie_conflict, tie_providers, tie_modes = _consensus(
        observations, "tie_format", "UNKNOWN",
    )
    leg_number, leg_conflict, leg_providers, leg_modes = _consensus(
        observations, "leg_number", None,
    )
    venue_mode, venue_conflict, venue_providers, venue_modes = _consensus(
        observations, "venue_mode", "UNKNOWN",
    )
    round_name, round_conflict, round_providers, round_modes = _round_consensus(
        observations,
    )
    round_number, round_number_conflict, _, round_number_modes = _consensus(
        observations, "round_number", None,
    )
    tie_id, tie_id_conflict, tie_id_providers, tie_id_modes = _consensus(
        observations, "tie_id", None,
    )
    selected_field_modes = {
        *tie_modes,
        *leg_modes,
        *venue_modes,
        *round_modes,
        *round_number_modes,
        *tie_id_modes,
    }
    conflicts = {
        "TIE_FORMAT": (tie_conflict, tie_providers),
        "LEG": (leg_conflict, leg_providers),
        "VENUE": (venue_conflict, venue_providers),
        "ROUND": (round_conflict or round_number_conflict, round_providers),
        "TIE_ID": (tie_id_conflict, tie_id_providers),
    }
    for field_name, (conflict, providers) in conflicts.items():
        if conflict:
            reasons.append(f"CUP_MATCH_STATE_PROVIDER_{field_name}_CONFLICT")
            provenance.setdefault("conflicts", {})[field_name.casefold()] = providers

    if not tie_conflict and tie_format == "UNKNOWN":
        tie_format = _enum(_value(context, "tie_format"), _TIE_FORMATS)
    if not leg_conflict and leg_number is None:
        leg_number = _int_or_none(_value(context, "leg_number"))
    if not venue_conflict and venue_mode == "UNKNOWN":
        venue_mode = _enum(_value(context, "venue_mode"), _VENUE_MODES)
    if not round_conflict and round_name is None:
        round_name = _value(context, "round_name")
    if not round_number_conflict and round_number is None:
        round_number = _int_or_none(_value(context, "round_number"))
    if not tie_id_conflict and tie_id is None:
        tie_id = _value(context, "tie_id")
    round_number = _canonical_round_number(round_number, round_name)
    if leg_number is None:
        leg_number = _leg_from_round(round_name)
    if tie_format == "UNKNOWN" and leg_number in {1, 2} and not tie_conflict:
        tie_format = "TWO_LEG"
    round_code = _value(context, "round_code") or canonical_round_code(
        round_name, round_number,
    )
    stage_code = _value(context, "stage_code") or canonical_stage_code(round_code)
    if tie_id is None and not tie_id_conflict:
        tie_id = canonical_domestic_tie_id(
            competition_key=spec.name,
            season_key=season_key,
            round_code=round_code,
            home_canonical_team_id=match.home_canonical_team_id,
            away_canonical_team_id=match.away_canonical_team_id,
        )

    tie_state = "UNKNOWN"
    first_leg = None
    aggregate_home = aggregate_away = None
    aggregate_leader = "UNKNOWN"
    if tie_conflict or leg_conflict or tie_id_conflict:
        pass
    elif tie_format == "SINGLE_LEG":
        tie_state = "SINGLE_LEG"
    elif tie_format == "TWO_LEG" and leg_number == 1:
        tie_state = "TWO_LEG_FIRST"
    elif tie_format == "TWO_LEG" and leg_number == 2:
        if not tie_id:
            reasons.append("CUP_MATCH_STATE_TIE_ID_REQUIRED_FOR_PAIRING")
        else:
            first_leg, pair_reasons = _first_leg_result(
                db,
                match,
                competition_key=spec.name,
                season_key=season_key,
                tie_id=str(tie_id),
                event_as_of=event_cutoff,
                available_as_of=decision_at,
                allow_reconstructed_context=(
                    has_reconstructed_evidence or context_reconstructed
                ),
            )
            reasons.extend(pair_reasons)
        if first_leg is None:
            tie_state = "TWO_LEG_SECOND_AGGREGATE_UNAVAILABLE"
        else:
            if first_leg.home_canonical_team_id == match.home_canonical_team_id:
                aggregate_home = int(first_leg.home_score)
                aggregate_away = int(first_leg.away_score)
            else:
                aggregate_home = int(first_leg.away_score)
                aggregate_away = int(first_leg.home_score)
            if aggregate_home > aggregate_away:
                tie_state = "TWO_LEG_SECOND_HOME_LEADS"
                aggregate_leader = "HOME"
            elif aggregate_away > aggregate_home:
                tie_state = "TWO_LEG_SECOND_AWAY_LEADS"
                aggregate_leader = "AWAY"
            else:
                tie_state = "TWO_LEG_SECOND_LEVEL"
                aggregate_leader = "LEVEL"
    else:
        reasons.append("CUP_MATCH_STATE_TIE_FORMAT_UNKNOWN")

    if venue_mode == "UNKNOWN":
        reasons.append("CUP_MATCH_STATE_VENUE_UNKNOWN")
    if tie_state == "UNKNOWN":
        reasons.append("CUP_MATCH_STATE_UNKNOWN")
    format_status = str(_value(context, "format_resolution_status") or "UNRESOLVED")
    parent_status = str(_value(context, "parent_resolution_status") or "UNRESOLVED")
    format_evidence_mode = str(
        _value(context, "format_evidence_mode") or "RECONSTRUCTED"
    )
    if format_status == "CONFLICT":
        reasons.append("CUP_MATCH_STATE_FORMAT_CONFLICT")
    state_known = tie_state not in {
        "UNKNOWN", "TWO_LEG_SECOND_AGGREGATE_UNAVAILABLE",
    }
    resolution_status = (
        "READY" if (
            state_known
            and venue_mode != "UNKNOWN"
            and format_status == "READY"
            and not conflicts.get("ROUND", (False, []))[0]
            and not tie_id_conflict
        )
        else "PARTIAL" if state_known or venue_mode != "UNKNOWN"
        else "UNKNOWN"
    )
    context_observed_at = _value(context, "observed_at")
    evidence_mode = (
        "RECONSTRUCTED"
        if "RECONSTRUCTED" in selected_field_modes
        or has_reconstructed_evidence
        or context_reconstructed
        or (
            isinstance(context_observed_at, datetime)
            and context_observed_at > decision_at
        )
        else "FORWARD_PIT"
    )
    provenance["first_leg_match_id"] = int(first_leg.id) if first_leg else None
    provenance["production_effect"] = "NONE"
    return DomesticCupMatchState(
        match_id=int(match.id),
        competition_key=spec.name,
        season_key=season_key,
        tie_state=tie_state,
        tie_format=tie_format,
        leg_number=leg_number,
        venue_mode=venue_mode,
        stage_code=stage_code,
        round_name=round_name,
        round_code=round_code,
        round_number=round_number,
        tie_id=str(tie_id) if tie_id else None,
        format_family=_value(context, "format_family"),
        format_resolution_status=format_status,
        parent_resolution_status=parent_status,
        format_evidence_mode=format_evidence_mode,
        first_leg_match_id=int(first_leg.id) if first_leg else None,
        aggregate_home=aggregate_home,
        aggregate_away=aggregate_away,
        aggregate_leader=aggregate_leader,
        resolution_status=resolution_status,
        evidence_mode=evidence_mode,
        reason_codes=tuple(dict.fromkeys(reasons)),
        provenance=provenance,
        resolved_as_of=decision_at,
    )


__all__ = (
    "CAPTURE_MODE_ENV",
    "DomesticCupMatchState",
    "MATCH_STATE_RESOLVER_VERSION",
    "OBSERVATION_POLICY_VERSION",
    "capture_mode",
    "persist_match_state_observation",
    "resolve_domestic_cup_match_state",
)
