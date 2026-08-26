"""Deep module for UEFA competition evidence and point-in-time match state.

The public interface is intentionally small:

* :func:`resolve_competition_rule` resolves immutable season rules.
* :func:`capture_competition_observation` appends normalized provider evidence.
* :func:`resolve_competition_match_state` derives read-only state at an as-of.

Provider quirks, conflict handling, tie membership, and aggregate orientation
stay behind that seam. Nothing in this module mutates prediction inputs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any, Mapping, Sequence

from sqlalchemy import inspect
from sqlalchemy.orm import Session

from backend.core.competition_formats import (
    CompetitionFormatRule,
    FORMAT_LEAGUE_SINGLE_MATCH,
    FORMAT_SINGLE_LEG_EXCEPTION,
    FORMAT_SINGLE_LEG_FINAL,
    FORMAT_TWO_LEG,
    FORMAT_UNKNOWN,
    PATH_CHAMPIONS,
    PATH_LEAGUE,
    PATH_MAIN,
    ROUND_FINAL,
    ROUND_FIRST_QUALIFYING,
    ROUND_KNOCKOUT_PLAY_OFFS,
    ROUND_LEAGUE_PHASE,
    ROUND_OF_16,
    ROUND_QUALIFYING_PLAY_OFFS,
    ROUND_QUARTER_FINALS,
    ROUND_SECOND_QUALIFYING,
    ROUND_SEMI_FINALS,
    ROUND_THIRD_QUALIFYING,
    STAGE_KNOCKOUT_PHASE,
    STAGE_LEAGUE_PHASE,
    STAGE_QUALIFYING,
    normalize_season_key,
    resolve_competition_code,
    resolve_competition_rule as _resolve_competition_rule,
    valid_qualifying_path,
)
from backend.models.database import Match, MatchCompetitionObservation, WhoScoredMatch
from backend.services.canonical_identity_resolver import (
    CanonicalRedirectError,
    resolve_canonical_id,
)


NORMALIZER_VERSION = "competition_state_normalizer_v1"
RESOLVER_VERSION = "competition_match_state_v1"

REASON_UNSUPPORTED_RULESET = "COMP_STATE_UNSUPPORTED_RULESET"
REASON_STAGE_UNRESOLVED = "COMP_STATE_STAGE_UNRESOLVED"
REASON_ROUND_UNRESOLVED = "COMP_STATE_ROUND_UNRESOLVED"
REASON_AMBIGUOUS_PLAY_OFF = "COMP_STATE_AMBIGUOUS_PLAY_OFF"
REASON_PROVIDER_CONFLICT = "COMP_STATE_PROVIDER_CONFLICT"
REASON_FORMAT_HINT_CONFLICT = "COMP_STATE_FORMAT_HINT_CONFLICT"
REASON_CANONICAL_ID_REQUIRED = "COMP_STATE_CANONICAL_TEAM_ID_REQUIRED"
REASON_TIE_MEMBERSHIP_CONFLICT = "COMP_STATE_TIE_MEMBERSHIP_CONFLICT"
REASON_LEG_UNRESOLVED = "COMP_STATE_LEG_UNRESOLVED"
REASON_FIRST_LEG_RESULT_UNAVAILABLE = "COMP_STATE_FIRST_LEG_RESULT_UNAVAILABLE"
REASON_RECONSTRUCTED_ONLY = "COMP_STATE_RECONSTRUCTED_EVIDENCE_ONLY"
REASON_CALENDAR_ONLY = "COMP_STATE_CALENDAR_INFERENCE_ONLY"
REASON_MATCHDAY_INVALID = "COMP_STATE_MATCHDAY_INVALID"
REASON_NEUTRAL_SITE_CONFLICT = "COMP_STATE_NEUTRAL_SITE_CONFLICT"

_ALL_ROUNDS = {
    ROUND_FIRST_QUALIFYING,
    ROUND_SECOND_QUALIFYING,
    ROUND_THIRD_QUALIFYING,
    ROUND_QUALIFYING_PLAY_OFFS,
    ROUND_LEAGUE_PHASE,
    ROUND_KNOCKOUT_PLAY_OFFS,
    ROUND_OF_16,
    ROUND_QUARTER_FINALS,
    ROUND_SEMI_FINALS,
    ROUND_FINAL,
}
_ALL_STAGES = {STAGE_QUALIFYING, STAGE_LEAGUE_PHASE, STAGE_KNOCKOUT_PHASE}
_ALL_PATHS = {PATH_CHAMPIONS, PATH_LEAGUE, PATH_MAIN}
_ALL_FORMATS = {
    FORMAT_LEAGUE_SINGLE_MATCH,
    FORMAT_TWO_LEG,
    FORMAT_SINGLE_LEG_EXCEPTION,
    FORMAT_SINGLE_LEG_FINAL,
    FORMAT_UNKNOWN,
}
_FIELD_SOURCE_RANK = {
    "STRUCTURED": 4,
    "TEXT": 3,
    "LOCAL_MATCH": 2,
    "CALENDAR": 1,
    "UNKNOWN": 0,
}
_EVIDENCE_PRIORITY = {"FORWARD_PIT": 2, "RECONSTRUCTED": 1}


@dataclass(frozen=True)
class CaptureResult:
    applicable: bool
    captured: bool
    observation_id: str | None = None
    provider: str | None = None
    provider_match_id: str | None = None
    evidence_mode: str | None = None
    normalization_status: str | None = None
    reason_codes: tuple[str, ...] = ()
    already_present: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "applicable": self.applicable,
            "captured": self.captured,
            "observation_id": self.observation_id,
            "provider": self.provider,
            "provider_match_id": self.provider_match_id,
            "evidence_mode": self.evidence_mode,
            "normalization_status": self.normalization_status,
            "reason_codes": list(self.reason_codes),
            "already_present": self.already_present,
        }


@dataclass(frozen=True)
class CompetitionMatchState:
    match_id: int
    competition_code: str
    season_key: str | None
    stage_code: str | None
    round_code: str | None
    qualifying_path: str | None
    matchday_number: int | None
    match_format: str
    neutral_site: bool | None
    nominal_home_only: bool
    tie_id: str | None
    leg_number: int | None
    first_leg_match_id: int | None
    first_leg_home_score: int | None
    first_leg_away_score: int | None
    aggregate_home_before: int | None
    aggregate_away_before: int | None
    away_goals_applies: bool
    extra_time_eligible: bool
    penalties_eligible: bool
    second_leg_host_policy: str | None
    resolution_status: str
    prediction_eligible: bool
    evidence_mode: str
    reason_codes: tuple[str, ...]
    provenance: Mapping[str, Any]
    resolver_version: str = RESOLVER_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_id": self.match_id,
            "competition_code": self.competition_code,
            "season_key": self.season_key,
            "stage_code": self.stage_code,
            "round_code": self.round_code,
            "qualifying_path": self.qualifying_path,
            "matchday_number": self.matchday_number,
            "match_format": self.match_format,
            "neutral_site": self.neutral_site,
            "nominal_home_only": self.nominal_home_only,
            "tie_id": self.tie_id,
            "leg_number": self.leg_number,
            "first_leg_match_id": self.first_leg_match_id,
            "first_leg_home_score": self.first_leg_home_score,
            "first_leg_away_score": self.first_leg_away_score,
            "aggregate_home_before": self.aggregate_home_before,
            "aggregate_away_before": self.aggregate_away_before,
            "aggregate_score_before": (
                f"{self.aggregate_home_before}-{self.aggregate_away_before}"
                if self.aggregate_home_before is not None
                and self.aggregate_away_before is not None
                else None
            ),
            "away_goals_applies": self.away_goals_applies,
            "extra_time_eligible": self.extra_time_eligible,
            "penalties_eligible": self.penalties_eligible,
            "second_leg_host_policy": self.second_leg_host_policy,
            "resolution_status": self.resolution_status,
            "prediction_eligible": self.prediction_eligible,
            "evidence_mode": self.evidence_mode,
            "reason_codes": list(self.reason_codes),
            "provenance": dict(self.provenance),
            "resolver_version": self.resolver_version,
            "production_effect": "NONE",
            "used_for_final_prediction": False,
        }


@dataclass(frozen=True)
class _NormalizedObservation:
    provider: str
    provider_match_id: str | None
    source: str
    evidence_mode: str
    competition_code: str
    season_key: str | None
    observed_at: datetime
    stage_code: str | None
    round_code: str | None
    qualifying_path: str | None
    matchday_number: int | None
    leg_number: int | None
    provider_tie_id: str | None
    match_format_hint: str
    neutral_site: bool | None
    match_status: str | None
    home_score: int | None
    away_score: int | None
    regulation_home_score: int | None
    regulation_away_score: int | None
    result_period_status: str
    normalization_status: str
    reason_codes: tuple[str, ...]
    provenance: Mapping[str, Any]
    raw_context: Mapping[str, Any]
    raw_payload_hash: str


@dataclass
class _EvidenceResolution:
    values: dict[str, Any] = field(default_factory=dict)
    field_provenance: dict[str, Any] = field(default_factory=dict)
    reason_codes: set[str] = field(default_factory=set)
    selected_modes: set[str] = field(default_factory=set)
    observation_ids: set[str] = field(default_factory=set)
    conflict_fields: set[str] = field(default_factory=set)


def resolve_competition_rule(
    competition: object,
    season: object,
    stage_code: object,
    round_code: object,
) -> CompetitionFormatRule | None:
    """Resolve one exact season rule; unknown/future rules fail closed."""
    return _resolve_competition_rule(competition, season, stage_code, round_code)


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _utc_naive(value: datetime | None) -> datetime:
    value = value or datetime.utcnow()
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value in (None, ""):
        return None
    text = str(value).strip().casefold()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no"}:
        return False
    return None


def _canonical_token(value: Any, allowed: set[str]) -> str | None:
    token = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
    return token if token in allowed else None


def _joined_text(raw: Mapping[str, Any]) -> str:
    values = (
        raw.get("round_name"), raw.get("round"), raw.get("match_round"),
        raw.get("roundName"), raw.get("stage_name"), raw.get("stage"),
        raw.get("match_phase"), raw.get("phase"), raw.get("note"),
        raw.get("group_name"),
    )
    return " | ".join(str(value) for value in values if value not in (None, "")).casefold()


def _stage_from_text(text: str) -> str | None:
    if re.search(r"\bqualif(?:ying|ication)\b", text):
        return STAGE_QUALIFYING
    if re.search(r"\bleague phase\b|\bleague-phase\b", text):
        return STAGE_LEAGUE_PHASE
    if re.search(
        r"\bknockout\b|\bround of 16\b|\blast 16\b|\bquarter[ -]?final|"
        r"\bsemi[ -]?final|\bfinal\b",
        text,
    ):
        return STAGE_KNOCKOUT_PHASE
    return None


def _round_from_text(text: str, stage_code: str | None) -> tuple[str | None, bool]:
    if re.search(
        r"\bfirst qualifying round\b|\b1st qualifying round\b|"
        r"\bqualification round[ -]?1\b|\bq1\b",
        text,
    ):
        return ROUND_FIRST_QUALIFYING, False
    if re.search(
        r"\bsecond qualifying round\b|\b2nd qualifying round\b|"
        r"\bqualification round[ -]?2\b|\bq2\b",
        text,
    ):
        return ROUND_SECOND_QUALIFYING, False
    if re.search(
        r"\bthird qualifying round\b|\b3rd qualifying round\b|"
        r"\bqualification round[ -]?3\b|\bq3\b",
        text,
    ):
        return ROUND_THIRD_QUALIFYING, False
    if re.search(r"\bqualif(?:ying|ication)[ -]play[ -]?offs?\b", text):
        return ROUND_QUALIFYING_PLAY_OFFS, False
    if re.search(
        r"\bknockout(?: phase)?(?:[ -]round)?[ -]play[ -]?offs?\b",
        text,
    ):
        return ROUND_KNOCKOUT_PLAY_OFFS, False
    if re.search(r"\bround of 16\b|\blast 16\b|\bround of sixteen\b", text):
        return ROUND_OF_16, False
    if re.search(r"\bquarter[ -]?finals?\b", text):
        return ROUND_QUARTER_FINALS, False
    if re.search(r"\bsemi[ -]?finals?\b", text):
        return ROUND_SEMI_FINALS, False
    if re.search(r"(?:^|\W)final(?:$|\W)", text) and "semi" not in text and "quarter" not in text:
        return ROUND_FINAL, False
    if re.search(r"\bleague phase\b|\bleague-phase\b", text):
        return ROUND_LEAGUE_PHASE, False
    if re.search(r"\bplay[ -]?offs?\b", text):
        if stage_code == STAGE_QUALIFYING:
            return ROUND_QUALIFYING_PLAY_OFFS, False
        if stage_code == STAGE_KNOCKOUT_PHASE:
            return ROUND_KNOCKOUT_PLAY_OFFS, False
        return None, True
    return None, False


def _path_from_text(text: str) -> str | None:
    if re.search(r"\bchampions path\b|\bchampions route\b", text):
        return PATH_CHAMPIONS
    if re.search(r"\bleague path\b|\bleague route\b", text):
        return PATH_LEAGUE
    if re.search(r"\bmain path\b|\bmain route\b", text):
        return PATH_MAIN
    return None


def _leg_from_text(text: str) -> int | None:
    if re.search(r"\b(?:first|1st) leg\b|\bleg\s*1\b", text):
        return 1
    if re.search(r"\b(?:second|2nd) leg\b|\bleg\s*2\b", text):
        return 2
    return None


def _normalize_format_hint(raw: Mapping[str, Any], rule: CompetitionFormatRule | None) -> str:
    explicit = _canonical_token(raw.get("match_format_hint"), _ALL_FORMATS)
    tie_format = str(raw.get("tie_format") or "").strip().upper().replace("-", "_")
    if explicit:
        return explicit
    if tie_format == "TWO_LEG" or raw.get("two_legged") is True or raw.get("twoLegged") is True:
        return FORMAT_TWO_LEG
    is_single = (
        tie_format in {"SINGLE_LEG", "SINGLE_MATCH"}
        or raw.get("single_leg") is True
        or raw.get("singleLeg") is True
    )
    if not is_single:
        return FORMAT_UNKNOWN
    if rule and rule.match_format == FORMAT_SINGLE_LEG_FINAL:
        return FORMAT_SINGLE_LEG_FINAL
    if rule and rule.match_format == FORMAT_LEAGUE_SINGLE_MATCH:
        return FORMAT_LEAGUE_SINGLE_MATCH
    return FORMAT_SINGLE_LEG_EXCEPTION


def _normalize_observation(match: Match, observation: Mapping[str, Any]) -> _NormalizedObservation | None:
    raw = _json_safe(dict(observation))
    provider = str(raw.get("provider") or raw.get("source") or "unknown").strip().casefold()
    provider_match_id = str(raw.get("provider_match_id") or "").strip() or None
    source = str(raw.get("source") or f"{provider}_competition_state").strip()
    evidence_mode = str(raw.get("evidence_mode") or "FORWARD_PIT").strip().upper()
    if evidence_mode not in {"FORWARD_PIT", "RECONSTRUCTED"}:
        raise ValueError(f"invalid competition evidence mode: {evidence_mode}")

    competition_candidates = (
        raw.get("competition_code"), raw.get("competition"), raw.get("league"),
        raw.get("league_id"), getattr(match, "league", None), getattr(match, "league_id", None),
    )
    competition_code = next((
        code for candidate in competition_candidates
        if (code := resolve_competition_code(candidate, provider=provider))
    ), None)
    if competition_code is None:
        return None

    season_key = normalize_season_key(raw.get("season_key") or raw.get("season") or match.season)
    observed_value = raw.get("observed_at")
    if isinstance(observed_value, str):
        try:
            observed_value = datetime.fromisoformat(observed_value.replace("Z", "+00:00"))
        except ValueError:
            observed_value = None
    observed_at = _utc_naive(observed_value if isinstance(observed_value, datetime) else None)

    field_sources = dict(raw.get("field_sources") or {})
    text = _joined_text(raw)
    stage_code = _canonical_token(raw.get("stage_code"), _ALL_STAGES)
    if stage_code:
        field_sources.setdefault("stage_code", "STRUCTURED")
    else:
        stage_code = _stage_from_text(text)
        if stage_code:
            field_sources.setdefault("stage_code", "TEXT")

    round_code = _canonical_token(raw.get("round_code"), _ALL_ROUNDS)
    ambiguous_play_off = False
    if round_code:
        field_sources.setdefault("round_code", "STRUCTURED")
    else:
        round_code, ambiguous_play_off = _round_from_text(text, stage_code)
        if round_code:
            field_sources.setdefault("round_code", "TEXT")

    if stage_code is None and round_code:
        if round_code in {
            ROUND_FIRST_QUALIFYING, ROUND_SECOND_QUALIFYING,
            ROUND_THIRD_QUALIFYING, ROUND_QUALIFYING_PLAY_OFFS,
        }:
            stage_code = STAGE_QUALIFYING
        elif round_code == ROUND_LEAGUE_PHASE:
            stage_code = STAGE_LEAGUE_PHASE
        else:
            stage_code = STAGE_KNOCKOUT_PHASE
        field_sources.setdefault("stage_code", field_sources.get("round_code", "TEXT"))
    if stage_code == STAGE_LEAGUE_PHASE and round_code is None:
        round_code = ROUND_LEAGUE_PHASE
        field_sources.setdefault("round_code", field_sources.get("stage_code", "TEXT"))

    qualifying_path = _canonical_token(raw.get("qualifying_path"), _ALL_PATHS)
    if qualifying_path:
        field_sources.setdefault("qualifying_path", "STRUCTURED")
    else:
        qualifying_path = _path_from_text(text)
        if qualifying_path:
            field_sources.setdefault("qualifying_path", "TEXT")

    matchday_number = None
    if stage_code == STAGE_LEAGUE_PHASE:
        matchday_number = _as_int(raw.get("matchday_number"))
        if matchday_number is None:
            matchday_number = _as_int(raw.get("round_number") or raw.get("matchday"))
    if matchday_number is not None:
        field_sources.setdefault("matchday_number", "STRUCTURED")

    leg_number = _as_int(raw.get("leg_number") or raw.get("leg"))
    if leg_number not in {1, 2}:
        leg_number = None
    if leg_number:
        field_sources.setdefault("leg_number", "STRUCTURED")
    else:
        leg_number = _leg_from_text(text)
        if leg_number:
            field_sources.setdefault("leg_number", "TEXT")

    rule = (
        _resolve_competition_rule(competition_code, season_key, stage_code, round_code)
        if season_key and stage_code and round_code else None
    )
    match_format_hint = _normalize_format_hint(raw, rule)
    if match_format_hint != FORMAT_UNKNOWN:
        field_sources.setdefault("match_format_hint", "STRUCTURED")

    neutral_site = _as_bool(raw.get("neutral_site"))
    if neutral_site is None:
        neutral_site = _as_bool(raw.get("neutral_venue"))
    if neutral_site is not None:
        field_sources.setdefault("neutral_site", "STRUCTURED")

    match_status = str(raw.get("match_status") or raw.get("status") or "").strip().casefold() or None
    home_score = _as_int(raw.get("home_score"))
    away_score = _as_int(raw.get("away_score"))
    regulation_home_score = _as_int(raw.get("regulation_home_score"))
    regulation_away_score = _as_int(raw.get("regulation_away_score"))
    result_period_status = str(raw.get("result_period_status") or "UNKNOWN").strip().upper()
    if result_period_status not in {"REGULATION_90", "EXTRA_TIME", "PENALTIES", "UNKNOWN"}:
        result_period_status = "UNKNOWN"
    for score_field, value in (
        ("home_score", home_score), ("away_score", away_score),
        ("regulation_home_score", regulation_home_score),
        ("regulation_away_score", regulation_away_score),
    ):
        if value is not None:
            field_sources.setdefault(score_field, "STRUCTURED")

    reasons = {str(reason) for reason in raw.get("reason_codes") or [] if reason}
    conflict = False
    if season_key is None or (stage_code and round_code and rule is None):
        reasons.add(REASON_UNSUPPORTED_RULESET)
    if stage_code is None:
        reasons.add(REASON_STAGE_UNRESOLVED)
    if round_code is None:
        reasons.add(REASON_ROUND_UNRESOLVED)
    if ambiguous_play_off:
        reasons.add(REASON_AMBIGUOUS_PLAY_OFF)
    if rule and qualifying_path and not valid_qualifying_path(rule, qualifying_path):
        reasons.add(REASON_PROVIDER_CONFLICT)
        conflict = True
    if (
        rule and rule.league_phase_matches_per_team is not None
        and matchday_number is not None
        and not 1 <= matchday_number <= rule.league_phase_matches_per_team
    ):
        reasons.add(REASON_MATCHDAY_INVALID)
        conflict = True
    if rule and rule.neutral_site and neutral_site is False:
        reasons.add(REASON_NEUTRAL_SITE_CONFLICT)
        conflict = True
    if rule and match_format_hint != FORMAT_UNKNOWN:
        allowed_hint = match_format_hint == rule.match_format or (
            rule.match_format == FORMAT_TWO_LEG
            and rule.single_leg_exception_allowed
            and match_format_hint == FORMAT_SINGLE_LEG_EXCEPTION
        )
        if not allowed_hint:
            reasons.add(REASON_FORMAT_HINT_CONFLICT)
            conflict = True
    if field_sources.get("stage_code") == "CALENDAR" or field_sources.get("round_code") == "CALENDAR":
        reasons.add(REASON_CALENDAR_ONLY)

    if conflict:
        normalization_status = "CONFLICT"
    elif rule and REASON_CALENDAR_ONLY not in reasons:
        normalization_status = "READY"
    elif stage_code or round_code:
        normalization_status = "PARTIAL"
    else:
        normalization_status = "UNRESOLVED"

    raw_hash = hashlib.sha256(
        json.dumps(raw, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    provenance = {
        "field_sources": field_sources,
        "provider_stage": raw.get("stage_name") or raw.get("stage") or raw.get("match_phase"),
        "provider_round": raw.get("round_name") or raw.get("round") or raw.get("match_round"),
        "provider_season": raw.get("season_key") or raw.get("season"),
    }
    return _NormalizedObservation(
        provider=provider,
        provider_match_id=provider_match_id,
        source=source,
        evidence_mode=evidence_mode,
        competition_code=competition_code,
        season_key=season_key,
        observed_at=observed_at,
        stage_code=stage_code,
        round_code=round_code,
        qualifying_path=qualifying_path,
        matchday_number=matchday_number,
        leg_number=leg_number,
        provider_tie_id=str(raw.get("provider_tie_id") or "").strip() or None,
        match_format_hint=match_format_hint,
        neutral_site=neutral_site,
        match_status=match_status,
        home_score=home_score,
        away_score=away_score,
        regulation_home_score=regulation_home_score,
        regulation_away_score=regulation_away_score,
        result_period_status=result_period_status,
        normalization_status=normalization_status,
        reason_codes=tuple(sorted(reasons)),
        provenance=provenance,
        raw_context=raw,
        raw_payload_hash=raw_hash,
    )


def _schema_available(db: Session) -> bool:
    try:
        # Inspect through the Session's current connection. Inspecting the
        # Engine opens/closes a sibling connection; with SQLite in-memory (and
        # SingletonThreadPool) that close can roll back this Session's pending
        # transaction because both handles share one DB-API connection.
        return inspect(db.connection()).has_table(
            MatchCompetitionObservation.__tablename__
        )
    except Exception:
        return False


def capture_competition_observation(
    db: Session,
    match: Match,
    observation: Mapping[str, Any],
) -> CaptureResult:
    """Normalize and append one provider observation without committing."""
    normalized = _normalize_observation(match, observation)
    if normalized is None:
        return CaptureResult(applicable=False, captured=False)
    if not _schema_available(db):
        return CaptureResult(
            applicable=True,
            captured=False,
            provider=normalized.provider,
            provider_match_id=normalized.provider_match_id,
            evidence_mode=normalized.evidence_mode,
            normalization_status=normalized.normalization_status,
            reason_codes=("COMP_STATE_SCHEMA_UNAVAILABLE",),
        )
    identity_material = "|".join((
        "competition_observation_v1",
        str(match.id),
        normalized.provider,
        normalized.provider_match_id or "",
        normalized.evidence_mode,
        normalized.observed_at.isoformat(timespec="microseconds"),
        normalized.raw_payload_hash,
        NORMALIZER_VERSION,
    ))
    observation_id = hashlib.sha256(identity_material.encode()).hexdigest()
    existing = db.query(MatchCompetitionObservation).filter(
        MatchCompetitionObservation.observation_id == observation_id,
    ).one_or_none()
    if existing is not None:
        return CaptureResult(
            applicable=True,
            captured=True,
            observation_id=observation_id,
            provider=normalized.provider,
            provider_match_id=normalized.provider_match_id,
            evidence_mode=normalized.evidence_mode,
            normalization_status=existing.normalization_status,
            reason_codes=tuple(existing.reason_codes_json or ()),
            already_present=True,
        )
    row = MatchCompetitionObservation(
        observation_id=observation_id,
        match_id=int(match.id),
        provider=normalized.provider,
        provider_match_id=normalized.provider_match_id,
        source=normalized.source,
        evidence_mode=normalized.evidence_mode,
        competition_code=normalized.competition_code,
        season_key=normalized.season_key,
        observed_at=normalized.observed_at,
        raw_context_json=dict(normalized.raw_context),
        raw_payload_hash=normalized.raw_payload_hash,
        stage_code=normalized.stage_code,
        round_code=normalized.round_code,
        qualifying_path=normalized.qualifying_path,
        matchday_number=normalized.matchday_number,
        leg_number=normalized.leg_number,
        provider_tie_id=normalized.provider_tie_id,
        match_format_hint=normalized.match_format_hint,
        neutral_site=normalized.neutral_site,
        match_status=normalized.match_status,
        home_score=normalized.home_score,
        away_score=normalized.away_score,
        regulation_home_score=normalized.regulation_home_score,
        regulation_away_score=normalized.regulation_away_score,
        result_period_status=normalized.result_period_status,
        normalization_status=normalized.normalization_status,
        normalizer_version=NORMALIZER_VERSION,
        reason_codes_json=list(normalized.reason_codes),
        provenance_json=dict(normalized.provenance),
    )
    db.add(row)
    db.flush()
    return CaptureResult(
        applicable=True,
        captured=True,
        observation_id=observation_id,
        provider=normalized.provider,
        provider_match_id=normalized.provider_match_id,
        evidence_mode=normalized.evidence_mode,
        normalization_status=normalized.normalization_status,
        reason_codes=normalized.reason_codes,
    )


_EVIDENCE_FIELDS = (
    "competition_code", "season_key", "stage_code", "round_code",
    "qualifying_path", "matchday_number", "leg_number", "provider_tie_id",
    "match_format_hint", "neutral_site", "match_status", "home_score",
    "away_score", "regulation_home_score", "regulation_away_score",
    "result_period_status",
)


def _resolve_rows(rows: Sequence[MatchCompetitionObservation]) -> _EvidenceResolution:
    result = _EvidenceResolution()
    for field_name in _EVIDENCE_FIELDS:
        candidates: list[tuple[MatchCompetitionObservation, Any, str, int]] = []
        per_provider: dict[tuple[str, str], tuple[MatchCompetitionObservation, Any, str, int]] = {}
        for row in sorted(rows, key=lambda item: (item.observed_at, item.id or 0)):
            value = getattr(row, field_name)
            if value is None or (field_name == "match_format_hint" and value == FORMAT_UNKNOWN):
                continue
            source = str((row.provenance_json or {}).get("field_sources", {}).get(field_name) or "UNKNOWN").upper()
            key = (row.provider, row.evidence_mode)
            candidate = (row, value, source, _FIELD_SOURCE_RANK.get(source, 0))
            existing = per_provider.get(key)
            if (
                existing is None
                or candidate[3] > existing[3]
                or (
                    candidate[3] == existing[3]
                    and (candidate[0].observed_at, candidate[0].id or 0)
                    >= (existing[0].observed_at, existing[0].id or 0)
                )
            ):
                per_provider[key] = candidate
        if not per_provider:
            continue
        highest_mode = max(_EVIDENCE_PRIORITY.get(key[1], 0) for key in per_provider)
        candidates = [
            candidate for key, candidate in per_provider.items()
            if _EVIDENCE_PRIORITY.get(key[1], 0) == highest_mode
        ]
        highest_source = max(candidate[3] for candidate in candidates)
        authoritative = [candidate for candidate in candidates if candidate[3] == highest_source]
        distinct = {json.dumps(candidate[1], sort_keys=True, default=str) for candidate in authoritative}
        if len(distinct) > 1:
            result.reason_codes.add(REASON_PROVIDER_CONFLICT)
            result.conflict_fields.add(field_name)
            result.field_provenance[field_name] = {
                "status": "CONFLICT",
                "candidates": [
                    {
                        "provider": row.provider,
                        "value": value,
                        "evidence_mode": row.evidence_mode,
                        "field_source": source,
                        "observation_id": row.observation_id,
                    }
                    for row, value, source, _ in authoritative
                ],
            }
            continue
        selected = max(authoritative, key=lambda candidate: (candidate[0].observed_at, candidate[0].id or 0))
        row, value, source, _ = selected
        result.values[field_name] = value
        result.selected_modes.add(row.evidence_mode)
        result.observation_ids.add(row.observation_id)
        result.field_provenance[field_name] = {
            "status": "RESOLVED",
            "provider": row.provider,
            "evidence_mode": row.evidence_mode,
            "field_source": source,
            "observed_at": row.observed_at.isoformat(),
            "observation_id": row.observation_id,
        }
    return result


def _rows_as_of(db: Session, match_id: int, as_of: datetime) -> list[MatchCompetitionObservation]:
    if not _schema_available(db):
        return []
    return db.query(MatchCompetitionObservation).filter(
        MatchCompetitionObservation.match_id == int(match_id),
        MatchCompetitionObservation.observed_at <= as_of,
    ).order_by(
        MatchCompetitionObservation.observed_at.asc(),
        MatchCompetitionObservation.id.asc(),
    ).all()


def _terminal_pair(db: Session, match: Match) -> tuple[int, int] | None:
    try:
        home = resolve_canonical_id(db, match.home_canonical_team_id)
        away = resolve_canonical_id(db, match.away_canonical_team_id)
    except CanonicalRedirectError:
        return None
    if home is None or away is None or home == away:
        return None
    return int(home), int(away)


def _canonical_tie_id(
    competition_code: str,
    season_key: str,
    stage_code: str,
    round_code: str,
    pair: tuple[int, int],
) -> str:
    lower, upper = sorted(pair)
    material = "|".join((
        "uefa_tie_v1", competition_code, season_key, stage_code,
        round_code, str(lower), str(upper),
    ))
    return hashlib.sha256(material.encode()).hexdigest()


def _candidate_tie_members(
    db: Session,
    *,
    current: Match,
    pair: tuple[int, int],
    competition_code: str,
    season_key: str,
    stage_code: str,
    round_code: str,
    as_of: datetime,
) -> list[tuple[Match, _EvidenceResolution]]:
    ids = {
        int(match_id) for (match_id,) in db.query(MatchCompetitionObservation.match_id).filter(
            MatchCompetitionObservation.competition_code == competition_code,
            MatchCompetitionObservation.season_key == season_key,
            MatchCompetitionObservation.stage_code == stage_code,
            MatchCompetitionObservation.round_code == round_code,
            MatchCompetitionObservation.observed_at <= as_of,
        ).distinct().all()
    } if _schema_available(db) else set()
    ids.add(int(current.id))
    members: list[tuple[Match, _EvidenceResolution]] = []
    for candidate in db.query(Match).filter(Match.id.in_(ids)).all() if ids else []:
        candidate_pair = _terminal_pair(db, candidate)
        if candidate_pair is None or set(candidate_pair) != set(pair):
            continue
        evidence = _resolve_rows(_rows_as_of(db, candidate.id, as_of))
        if (
            evidence.values.get("competition_code") == competition_code
            and evidence.values.get("season_key") == season_key
            and evidence.values.get("stage_code") == stage_code
            and evidence.values.get("round_code") == round_code
        ):
            members.append((candidate, evidence))
    return members


def _evidence_mode(selected_modes: set[str]) -> str:
    if selected_modes == {"FORWARD_PIT"}:
        return "FORWARD_PIT"
    if selected_modes == {"RECONSTRUCTED"}:
        return "RECONSTRUCTED"
    if selected_modes:
        return "MIXED"
    return "NONE"


def resolve_competition_match_state(
    db: Session,
    match: Match,
    *,
    as_of_utc: datetime,
) -> CompetitionMatchState | None:
    """Resolve UEFA match state using only evidence available by ``as_of_utc``."""
    competition_code = resolve_competition_code(match.league)
    if competition_code is None:
        return None
    as_of = _utc_naive(as_of_utc)
    rows = _rows_as_of(db, int(match.id), as_of)
    evidence = _resolve_rows(rows)
    values = evidence.values
    competition_code = values.get("competition_code") or competition_code
    season_key = values.get("season_key") or normalize_season_key(match.season)
    stage_code = values.get("stage_code")
    round_code = values.get("round_code")
    qualifying_path = values.get("qualifying_path")
    matchday_number = values.get("matchday_number")
    reasons = set(evidence.reason_codes)
    conflict = bool(evidence.conflict_fields)

    rule = (
        _resolve_competition_rule(competition_code, season_key, stage_code, round_code)
        if season_key and stage_code and round_code else None
    )
    if season_key is None or (stage_code and round_code and rule is None):
        reasons.add(REASON_UNSUPPORTED_RULESET)
    if stage_code is None:
        reasons.add(REASON_STAGE_UNRESOLVED)
    if round_code is None:
        reasons.add(REASON_ROUND_UNRESOLVED)
    if (stage_code is None or round_code is None) and any(
        REASON_AMBIGUOUS_PLAY_OFF in (row.reason_codes_json or ()) for row in rows
    ):
        reasons.add(REASON_AMBIGUOUS_PLAY_OFF)

    match_format = rule.match_format if rule else FORMAT_UNKNOWN
    hint = values.get("match_format_hint")
    if rule and hint:
        if (
            rule.match_format == FORMAT_TWO_LEG
            and hint == FORMAT_SINGLE_LEG_EXCEPTION
            and rule.single_leg_exception_allowed
        ):
            match_format = FORMAT_SINGLE_LEG_EXCEPTION
        elif hint != rule.match_format:
            reasons.add(REASON_FORMAT_HINT_CONFLICT)
            conflict = True

    if rule and qualifying_path and not valid_qualifying_path(rule, qualifying_path):
        reasons.add(REASON_PROVIDER_CONFLICT)
        conflict = True

    if (
        rule and rule.league_phase_matches_per_team is not None
        and matchday_number is not None
        and not 1 <= int(matchday_number) <= rule.league_phase_matches_per_team
    ):
        reasons.add(REASON_MATCHDAY_INVALID)
        conflict = True

    neutral_site = True if rule and rule.neutral_site else values.get("neutral_site")
    if rule and rule.neutral_site and values.get("neutral_site") is False:
        reasons.add(REASON_NEUTRAL_SITE_CONFLICT)
        conflict = True
    nominal_home_only = bool(rule and rule.nominal_home_only)
    tie_id = None
    leg_number = values.get("leg_number")
    first_leg_match_id = None
    first_leg_home_score = None
    first_leg_away_score = None
    aggregate_home_before = None
    aggregate_away_before = None
    pair = None
    members: list[tuple[Match, _EvidenceResolution]] = []
    tie_evidence_modes: set[str] = set()
    resolved_member_legs: dict[int, int] = {}

    if match_format == FORMAT_TWO_LEG and rule and season_key and stage_code and round_code:
        pair = _terminal_pair(db, match)
        if pair is None:
            reasons.add(REASON_CANONICAL_ID_REQUIRED)
        else:
            tie_id = _canonical_tie_id(
                competition_code, season_key, stage_code, round_code, pair,
            )
            members = _candidate_tie_members(
                db,
                current=match,
                pair=pair,
                competition_code=competition_code,
                season_key=season_key,
                stage_code=stage_code,
                round_code=round_code,
                as_of=as_of,
            )
            for _, member_evidence in members:
                tie_evidence_modes.update(member_evidence.selected_modes)
            if len(members) > 2:
                reasons.add(REASON_TIE_MEMBERSHIP_CONFLICT)
                conflict = True
            elif len(members) == 2:
                explicit = {
                    int(member.id): member_evidence.values.get("leg_number")
                    for member, member_evidence in members
                    if member_evidence.values.get("leg_number") in {1, 2}
                }
                if len(explicit) == 2 and set(explicit.values()) != {1, 2}:
                    reasons.add(REASON_TIE_MEMBERSHIP_CONFLICT)
                    conflict = True
                elif len(explicit) == 2:
                    # Structured/text leg evidence outranks calendar order.
                    resolved_member_legs.update({key: int(value) for key, value in explicit.items()})
                elif len(explicit) == 1:
                    known_match_id, known_leg = next(iter(explicit.items()))
                    resolved_member_legs[known_match_id] = int(known_leg)
                    other = next(
                        member for member, _ in members
                        if int(member.id) != known_match_id
                    )
                    resolved_member_legs[int(other.id)] = 3 - int(known_leg)
                else:
                    dated = sorted(
                        members,
                        key=lambda item: (item[0].match_date or datetime.max, item[0].id),
                    )
                    if (
                        dated[0][0].match_date is None
                        or dated[1][0].match_date is None
                        or dated[0][0].match_date == dated[1][0].match_date
                    ):
                        reasons.add(REASON_LEG_UNRESOLVED)
                    else:
                        resolved_member_legs.update({
                            int(dated[0][0].id): 1,
                            int(dated[1][0].id): 2,
                        })
                if leg_number is None:
                    leg_number = resolved_member_legs.get(int(match.id))
            elif len(members) == 1 and leg_number in {1, 2}:
                resolved_member_legs[int(match.id)] = int(leg_number)
            if leg_number is None:
                reasons.add(REASON_LEG_UNRESOLVED)

            if leg_number == 2 and not conflict:
                first_candidates = []
                for member, member_evidence in members:
                    member_leg = resolved_member_legs.get(int(member.id))
                    if member_leg == 1:
                        first_candidates.append((member, member_evidence))
                if len(first_candidates) != 1:
                    reasons.add(REASON_FIRST_LEG_RESULT_UNAVAILABLE)
                else:
                    first_match, first_evidence = first_candidates[0]
                    first_leg_match_id = int(first_match.id)
                    first_leg_home_score = first_evidence.values.get("regulation_home_score")
                    first_leg_away_score = first_evidence.values.get("regulation_away_score")
                    if first_leg_home_score is None or first_leg_away_score is None:
                        first_leg_home_score = first_evidence.values.get("home_score")
                        first_leg_away_score = first_evidence.values.get("away_score")
                    score_ready = (
                        first_leg_home_score is not None
                        and first_leg_away_score is not None
                        and str(first_evidence.values.get("match_status") or "").casefold()
                        in {"finished", "final", "post"}
                    )
                    if not score_ready:
                        first_leg_home_score = first_leg_away_score = None
                        reasons.add(REASON_FIRST_LEG_RESULT_UNAVAILABLE)
                    else:
                        first_pair = _terminal_pair(db, first_match)
                        current_pair = _terminal_pair(db, match)
                        if first_pair and current_pair:
                            score_by_team = {
                                first_pair[0]: int(first_leg_home_score),
                                first_pair[1]: int(first_leg_away_score),
                            }
                            aggregate_home_before = score_by_team.get(current_pair[0])
                            aggregate_away_before = score_by_team.get(current_pair[1])

    if match_format != FORMAT_TWO_LEG:
        leg_number = None
        tie_id = None

    critical_modes = set()
    for field_name in ("competition_code", "season_key", "stage_code", "round_code"):
        provenance = evidence.field_provenance.get(field_name) or {}
        if provenance.get("evidence_mode"):
            critical_modes.add(provenance["evidence_mode"])
    if match_format == FORMAT_TWO_LEG:
        provenance = evidence.field_provenance.get("leg_number") or {}
        if provenance.get("evidence_mode"):
            critical_modes.add(provenance["evidence_mode"])
        elif leg_number is not None:
            # Ordering uses observation membership, so inherit all selected
            # evidence modes rather than pretending the inference is forward.
            critical_modes.update(evidence.selected_modes)
        critical_modes.update(tie_evidence_modes)
    state_evidence_mode = _evidence_mode(critical_modes or evidence.selected_modes)
    if state_evidence_mode in {"RECONSTRUCTED", "MIXED"}:
        reasons.add(REASON_RECONSTRUCTED_ONLY)

    calendar_used = any(
        (evidence.field_provenance.get(field_name) or {}).get("field_source") == "CALENDAR"
        for field_name in ("stage_code", "round_code")
    )
    if calendar_used:
        reasons.add(REASON_CALENDAR_ONLY)

    blockers = {
        REASON_UNSUPPORTED_RULESET,
        REASON_STAGE_UNRESOLVED,
        REASON_ROUND_UNRESOLVED,
        REASON_PROVIDER_CONFLICT,
        REASON_FORMAT_HINT_CONFLICT,
        REASON_MATCHDAY_INVALID,
        REASON_NEUTRAL_SITE_CONFLICT,
        REASON_CANONICAL_ID_REQUIRED,
        REASON_TIE_MEMBERSHIP_CONFLICT,
        REASON_LEG_UNRESOLVED,
    }
    if match_format == FORMAT_TWO_LEG and leg_number == 2:
        blockers.add(REASON_FIRST_LEG_RESULT_UNAVAILABLE)
    if conflict:
        resolution_status = "CONFLICT"
    elif rule is None or REASON_STAGE_UNRESOLVED in reasons or REASON_ROUND_UNRESOLVED in reasons:
        resolution_status = "UNRESOLVED"
    elif reasons.intersection(blockers) or calendar_used:
        resolution_status = "PARTIAL"
    else:
        resolution_status = "READY"
    prediction_eligible = (
        resolution_status == "READY"
        and state_evidence_mode == "FORWARD_PIT"
        and not calendar_used
    )

    extra_time_eligible = bool(
        rule and rule.extra_time_eligible and (
            match_format in {FORMAT_SINGLE_LEG_EXCEPTION, FORMAT_SINGLE_LEG_FINAL}
            or (match_format == FORMAT_TWO_LEG and leg_number == 2)
        )
    )
    penalties_eligible = bool(extra_time_eligible and rule and rule.penalties_eligible)
    provenance = {
        "as_of_utc": as_of.isoformat(),
        "field_resolution": evidence.field_provenance,
        "conflict_fields": sorted(evidence.conflict_fields),
        "observation_ids": sorted(evidence.observation_ids),
        "tie_member_match_ids": sorted(int(member.id) for member, _ in members),
        "rule_key": (
            [competition_code, season_key, stage_code, round_code] if rule else None
        ),
    }
    return CompetitionMatchState(
        match_id=int(match.id),
        competition_code=competition_code,
        season_key=season_key,
        stage_code=stage_code,
        round_code=round_code,
        qualifying_path=qualifying_path,
        matchday_number=matchday_number,
        match_format=match_format,
        neutral_site=neutral_site,
        nominal_home_only=nominal_home_only,
        tie_id=tie_id,
        leg_number=leg_number,
        first_leg_match_id=first_leg_match_id,
        first_leg_home_score=first_leg_home_score,
        first_leg_away_score=first_leg_away_score,
        aggregate_home_before=aggregate_home_before,
        aggregate_away_before=aggregate_away_before,
        away_goals_applies=bool(rule and rule.away_goals_applies),
        extra_time_eligible=extra_time_eligible,
        penalties_eligible=penalties_eligible,
        second_leg_host_policy=rule.second_leg_host_policy if rule else None,
        resolution_status=resolution_status,
        prediction_eligible=prediction_eligible,
        evidence_mode=state_evidence_mode,
        reason_codes=tuple(sorted(reasons)),
        provenance=provenance,
    )


def whoscored_observation(
    match: Match,
    row: WhoScoredMatch,
    *,
    observed_at: datetime,
    evidence_mode: str = "FORWARD_PIT",
) -> dict[str, Any]:
    """Adapt a persisted WhoScored match row to the capture interface."""
    raw_payload: Mapping[str, Any] = {}
    if row.raw_payload:
        try:
            parsed = json.loads(row.raw_payload) if isinstance(row.raw_payload, str) else row.raw_payload
            raw_payload = parsed if isinstance(parsed, Mapping) else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            raw_payload = {}
    return {
        "provider": "whoscored",
        "source": row.discovery_source or "whoscored_match_scan",
        "provider_match_id": str(row.whoscored_match_id or ""),
        "competition": row.league_key_internal or match.league,
        "season": match.season,
        "stage_name": row.match_phase,
        "stage_id": row.stage_id,
        "round_name": row.match_round,
        "neutral_site": row.neutral_venue,
        "match_status": row.status,
        "home_score": row.home_score,
        "away_score": row.away_score,
        "provider_tie_id": raw_payload.get("tieId") or raw_payload.get("tie_id"),
        "leg_number": raw_payload.get("leg") or raw_payload.get("legNumber"),
        "twoLegged": raw_payload.get("twoLegged"),
        "observed_at": observed_at,
        "evidence_mode": evidence_mode,
    }


__all__ = (
    "CaptureResult",
    "CompetitionMatchState",
    "NORMALIZER_VERSION",
    "RESOLVER_VERSION",
    "capture_competition_observation",
    "resolve_competition_match_state",
    "resolve_competition_rule",
    "whoscored_observation",
)
