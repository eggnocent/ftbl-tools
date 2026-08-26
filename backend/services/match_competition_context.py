"""Canonical domestic-cup context resolution and persistence.

The public resolver is read-only.  Scraper and backfill adapters explicitly
persist its returned value, so prediction calls never acquire hidden writes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import re
from typing import Any, Mapping

from sqlalchemy import inspect, or_
from sqlalchemy.orm import Session

from backend.core.domestic_competitions import (
    CompetitionSpec,
    canonical_round_name,
    competition_spec,
    domestic_leagues_for_competition,
    parse_round_number,
    resolve_cup_format_rule,
)
from backend.core.league_seasons import canonical_season_from_name
from backend.models.database import (
    DomesticCupMatchStateObservation,
    Match,
    MatchCompetitionContext as MatchCompetitionContextRow,
    MatchProviderId,
    MatchVenueContext,
    Standing,
    TeamProviderId,
    TeamStats,
    WhoScoredMatch,
)
from backend.services.team_identity_service import (
    VERIFIED_STATUSES,
    identity_team_names,
    normalize_team_name,
)


RESOLVER_VERSION = "domestic_cup_context_v2"


@dataclass(frozen=True)
class TeamCompetitionContext:
    canonical_team_id: int | None
    parent_competition_key: str | None
    pyramid_level: int | None
    evidence_source: str | None
    evidence_season: str | None
    team_stats_row_id: int | None = None
    stale: bool = False
    ambiguous_candidates: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_team_id": self.canonical_team_id,
            "parent_competition_key": self.parent_competition_key,
            "pyramid_level": self.pyramid_level,
            "evidence_source": self.evidence_source,
            "evidence_season": self.evidence_season,
            "team_stats_row_id": self.team_stats_row_id,
            "stale": self.stale,
            "ambiguous_candidates": list(self.ambiguous_candidates),
        }


@dataclass(frozen=True)
class MatchCompetitionContext:
    match_id: int
    competition_key: str
    season_key: str | None
    country_code: str | None
    home: TeamCompetitionContext
    away: TeamCompetitionContext
    division_gap: int | None
    higher_division_side: str
    round_name: str | None
    round_number: int | None
    tie_format: str
    leg_number: int | None
    venue_mode: str
    resolution_status: str
    reason_codes: tuple[str, ...] = ()
    provenance: Mapping[str, Any] = field(default_factory=dict)
    resolver_version: str = RESOLVER_VERSION
    observed_at: datetime = field(default_factory=datetime.utcnow)

    @property
    def is_ready(self) -> bool:
        return self.resolution_status == "READY"

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_id": self.match_id,
            "competition_key": self.competition_key,
            "season_key": self.season_key,
            "country_code": self.country_code,
            "home": self.home.to_dict(),
            "away": self.away.to_dict(),
            "home_parent_competition_key": self.home.parent_competition_key,
            "home_pyramid_level": self.home.pyramid_level,
            "away_parent_competition_key": self.away.parent_competition_key,
            "away_pyramid_level": self.away.pyramid_level,
            "division_gap": self.division_gap,
            "higher_division_side": self.higher_division_side,
            "round_name": self.round_name,
            "round_number": self.round_number,
            "tie_format": self.tie_format,
            "leg_number": self.leg_number,
            "venue_mode": self.venue_mode,
            "resolution_status": self.resolution_status,
            "reason_codes": list(self.reason_codes),
            "provenance": dict(self.provenance),
            "resolver_version": self.resolver_version,
            "observed_at": self.observed_at.isoformat(),
        }


@dataclass(frozen=True)
class _MembershipCandidate:
    competition: CompetitionSpec
    source: str
    season: str | None
    rank: int
    team_stats_row_id: int | None = None
    observed_at: datetime | None = None


def _prior_season(season: str | None) -> str | None:
    if not season:
        return None
    text = str(season)
    try:
        if "-" in text:
            start, end = text.split("-", 1)
            return f"{int(start) - 1}-{int(end) - 1}"
        return str(int(text) - 1)
    except ValueError:
        return None


def _at_or_before(value: datetime | None, as_of: datetime) -> bool:
    # Unknown availability cannot support a point-in-time assertion.
    return isinstance(value, datetime) and value <= as_of


def _team_names(db: Session, team_name: str, canonical_team_id: int | None) -> set[str]:
    names = {team_name, *identity_team_names(db, canonical_team_id)}
    return {normalize_team_name(name) for name in names if name}


def _membership_candidates(
    db: Session,
    *,
    cup_spec: CompetitionSpec,
    team_name: str,
    canonical_team_id: int | None,
    season: str | None,
    as_of: datetime,
) -> list[_MembershipCandidate]:
    allowed = {spec.name: spec for spec in domestic_leagues_for_competition(cup_spec.name)}
    names = _team_names(db, team_name, canonical_team_id)
    candidates: list[_MembershipCandidate] = []

    if season:
        standings = db.query(Standing).filter(
            Standing.league.in_(tuple(allowed)),
            Standing.season == season,
            Standing.updated_at <= as_of,
        ).all()
        for row in standings:
            if normalize_team_name(row.team_name) in names:
                candidates.append(_MembershipCandidate(
                    allowed[row.league], "standing_current_season", row.season, 0,
                    observed_at=row.updated_at,
                ))

    stats_query = db.query(TeamStats).filter(TeamStats.league.in_(tuple(allowed)))
    if canonical_team_id is not None:
        stats_query = stats_query.filter(
            or_(
                TeamStats.canonical_team_id == canonical_team_id,
                TeamStats.team_name.in_(tuple(name for name in identity_team_names(db, canonical_team_id) if name)),
            )
        )
    else:
        stats_query = stats_query.filter(TeamStats.team_name == team_name)
    stats_rows = [
        row for row in stats_query.all()
        if _at_or_before(getattr(row, "updated_at", None), as_of)
        and normalize_team_name(row.team_name) in names
    ]
    for row in stats_rows:
        if season and row.season == season:
            candidates.append(_MembershipCandidate(
                allowed[row.league], "team_stats_current_season", row.season, 1,
                team_stats_row_id=int(row.id), observed_at=getattr(row, "updated_at", None),
            ))

    if canonical_team_id is not None and season:
        provider_rows = db.query(TeamProviderId).filter(
            TeamProviderId.canonical_team_id == canonical_team_id,
            TeamProviderId.status.in_(VERIFIED_STATUSES),
            TeamProviderId.season_key == season,
            TeamProviderId.updated_at <= as_of,
        ).all()
        for row in provider_rows:
            spec = competition_spec(row.league_key)
            if spec and spec.name in allowed:
                candidates.append(_MembershipCandidate(
                    spec, f"{row.provider}_verified_membership", row.season_key, 2,
                    observed_at=row.updated_at,
                ))

    if not candidates:
        prior = _prior_season(season)
        for row in stats_rows:
            if prior and row.season == prior:
                candidates.append(_MembershipCandidate(
                    allowed[row.league], "team_stats_prior_season", row.season, 3,
                    team_stats_row_id=int(row.id), observed_at=getattr(row, "updated_at", None),
                ))
        if canonical_team_id is not None and prior:
            provider_rows = db.query(TeamProviderId).filter(
                TeamProviderId.canonical_team_id == canonical_team_id,
                TeamProviderId.status.in_(VERIFIED_STATUSES),
                TeamProviderId.season_key == prior,
                TeamProviderId.updated_at <= as_of,
            ).all()
            for row in provider_rows:
                spec = competition_spec(row.league_key)
                if spec and spec.name in allowed:
                    candidates.append(_MembershipCandidate(
                        spec, f"{row.provider}_prior_membership", row.season_key, 4,
                        observed_at=row.updated_at,
                    ))
    return candidates


def _resolve_side(
    db: Session,
    *,
    cup_spec: CompetitionSpec,
    team_name: str,
    canonical_team_id: int | None,
    season: str | None,
    as_of: datetime,
) -> TeamCompetitionContext:
    candidates = _membership_candidates(
        db, cup_spec=cup_spec, team_name=team_name,
        canonical_team_id=canonical_team_id, season=season, as_of=as_of,
    )
    if not candidates:
        return TeamCompetitionContext(canonical_team_id, None, None, None, None)
    best_rank = min(candidate.rank for candidate in candidates)
    best = [candidate for candidate in candidates if candidate.rank == best_rank]
    competitions = sorted({candidate.competition.name for candidate in best})
    if len(competitions) != 1:
        return TeamCompetitionContext(
            canonical_team_id, None, None, best[0].source, best[0].season,
            stale=best_rank >= 3, ambiguous_candidates=tuple(competitions),
        )
    selected = max(
        (candidate for candidate in best if candidate.competition.name == competitions[0]),
        key=lambda candidate: (candidate.team_stats_row_id is not None, candidate.observed_at or datetime.min),
    )
    return TeamCompetitionContext(
        canonical_team_id=canonical_team_id,
        parent_competition_key=selected.competition.name,
        pyramid_level=selected.competition.pyramid_level,
        evidence_source=selected.source,
        evidence_season=selected.season,
        team_stats_row_id=selected.team_stats_row_id,
        stale=best_rank >= 3,
    )


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _leg_number_from_round(round_name: str | None) -> int | None:
    text = str(round_name or "").casefold()
    if re.search(r"\b(?:1st|first)\s+leg\b", text):
        return 1
    if re.search(r"\b(?:2nd|second)\s+leg\b", text):
        return 2
    return None


def _tie_round_key(round_name: str | None) -> str:
    text = str(round_name or "").casefold()
    text = re.sub(r"\b(?:1st|2nd|first|second)\s+leg\b", " ", text)
    text = re.sub(r"\b(?:tied|level|leading|trailing)\s+on\s+aggregate\b", " ", text)
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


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


def _whoscored_observation(db: Session, match: Match, as_of: datetime) -> dict[str, Any]:
    mapping = db.query(MatchProviderId).filter(
        MatchProviderId.match_id == str(match.id),
        MatchProviderId.provider == "whoscored",
        MatchProviderId.status.in_(VERIFIED_STATUSES),
        MatchProviderId.updated_at <= as_of,
    ).first()
    provider_id = _int_or_none(mapping.provider_match_id) if mapping else None
    if provider_id is None:
        return {}
    row = db.query(WhoScoredMatch).filter(
        WhoScoredMatch.whoscored_match_id == provider_id,
        WhoScoredMatch.updated_at.isnot(None),
        WhoScoredMatch.updated_at <= as_of,
    ).first()
    if not row:
        return {}
    return {
        "round_name": row.match_round or row.match_phase,
        "neutral_site": row.neutral_venue,
        "source": "whoscored_match",
        "observed_at": row.updated_at,
        "evidence_mode": "FORWARD_PIT",
    }


def _whoscored_reconstructed_observation(
    db: Session,
    match: Match,
    as_of: datetime,
) -> dict[str, Any]:
    """Read current WhoScored metadata only as an explicit reconstruction."""
    mapping = db.query(MatchProviderId).filter(
        MatchProviderId.match_id == str(match.id),
        MatchProviderId.provider == "whoscored",
        MatchProviderId.status.in_(VERIFIED_STATUSES),
    ).order_by(MatchProviderId.updated_at.desc()).first()
    provider_id = _int_or_none(mapping.provider_match_id) if mapping else None
    if provider_id is None:
        return {}
    row = db.query(WhoScoredMatch).filter(
        WhoScoredMatch.whoscored_match_id == provider_id,
    ).first()
    if not row:
        return {}
    timestamps = [
        value for value in (
            getattr(mapping, "updated_at", None),
            getattr(row, "updated_at", None),
        )
        if isinstance(value, datetime)
    ]
    observed_at = max(timestamps) if timestamps else None
    if observed_at is None or observed_at <= as_of:
        return {}
    return {
        "round_name": row.match_round or row.match_phase,
        "neutral_site": row.neutral_venue,
        "source": "whoscored_match",
        "observed_at": observed_at,
        "evidence_mode": "RECONSTRUCTED",
    }


def _state_observation_table_available(db: Session) -> bool:
    """Keep the resolver compatible with databases awaiting additive migration."""
    return inspect(db.connection()).has_table(
        DomesticCupMatchStateObservation.__tablename__,
    )


def _state_observations(
    db: Session,
    match_id: int,
    as_of: datetime,
    *,
    after_cutoff: bool = False,
) -> list[dict[str, Any]]:
    if not _state_observation_table_available(db):
        return []
    query = db.query(DomesticCupMatchStateObservation).filter(
        DomesticCupMatchStateObservation.match_id == int(match_id),
    )
    if after_cutoff:
        query = query.filter(DomesticCupMatchStateObservation.observed_at > as_of)
    else:
        query = query.filter(DomesticCupMatchStateObservation.observed_at <= as_of)
    rows = query.order_by(
        DomesticCupMatchStateObservation.observed_at.desc(),
        DomesticCupMatchStateObservation.id.desc(),
    ).all()
    return [
        {
            "round_name": row.round_name,
            "round_number": row.round_number,
            "tie_format": row.tie_format if row.tie_format != "UNKNOWN" else None,
            "leg_number": row.leg_number,
            "venue_mode": row.venue_mode if row.venue_mode != "UNKNOWN" else None,
            "neutral_site": row.neutral_site,
            "source": row.source or f"{row.provider}_match_state_observation",
            "observed_at": row.observed_at,
            # Once a fact crosses the requested cutoff it is reconstruction,
            # even if the ingestion row was originally captured forward-PIT.
            "evidence_mode": (
                "RECONSTRUCTED" if after_cutoff else row.evidence_mode
            ),
            "observation_id": row.observation_id,
        }
        for row in rows
    ]


def _existing_observation(
    row: MatchCompetitionContextRow | None,
    as_of: datetime,
    *,
    after_cutoff: bool = False,
) -> dict[str, Any]:
    if not row or not isinstance(row.observed_at, datetime):
        return {}
    if after_cutoff and row.observed_at <= as_of:
        return {}
    if not after_cutoff and row.observed_at > as_of:
        return {}
    provenance = dict(row.provenance_json or {})
    return {
        "round_name": row.round_name,
        "round_number": row.round_number,
        "tie_format": row.tie_format if row.tie_format != "UNKNOWN" else None,
        "leg_number": row.leg_number,
        "venue_mode": row.venue_mode if row.venue_mode != "UNKNOWN" else None,
        "source": provenance.get("match_metadata_source") or "persisted_context",
        "observed_at": row.observed_at,
        "evidence_mode": (
            "RECONSTRUCTED" if after_cutoff
            else provenance.get("match_metadata_evidence_mode") or "FORWARD_PIT"
        ),
    }


_OBSERVATION_FIELDS = (
    "round_name", "round_number", "tie_format", "leg_number",
    "venue_mode", "neutral_site",
)


def _merge_observations(
    observations: list[Mapping[str, Any]],
) -> dict[str, Any]:
    """Merge provider metadata field-by-field in priority order.

    Fixture providers do not always return the same fields on every refresh.
    Treating one sparse payload as an atomic replacement would erase a round or
    tie format retained by an earlier, richer observation.
    """
    merged: dict[str, Any] = {}
    sources: list[str] = []
    evidence_modes: list[str] = []
    field_sources: dict[str, str] = {}
    field_evidence_modes: dict[str, str] = {}
    observed_at_values: list[datetime] = []
    for item in observations:
        if not item:
            continue
        contributed = False
        for key in _OBSERVATION_FIELDS:
            value = item.get(key)
            if key not in merged and value not in (None, ""):
                merged[key] = value
                contributed = True
                source = str(item.get("source") or "unknown").strip()
                mode = str(item.get("evidence_mode") or "FORWARD_PIT").upper()
                field_sources[key] = source
                field_evidence_modes[key] = mode
        if not contributed:
            continue
        source = str(item.get("source") or "").strip()
        if source and source not in sources:
            sources.append(source)
        observed_at = item.get("observed_at")
        if isinstance(observed_at, datetime):
            observed_at_values.append(observed_at)
        mode = str(item.get("evidence_mode") or "FORWARD_PIT").upper()
        if mode not in evidence_modes:
            evidence_modes.append(mode)
    if sources:
        merged["source"] = sources[0]
        merged["sources"] = sources
    if observed_at_values:
        merged["observed_at"] = max(observed_at_values)
    merged["evidence_mode"] = (
        "RECONSTRUCTED" if "RECONSTRUCTED" in evidence_modes else "FORWARD_PIT"
    )
    merged["field_sources"] = field_sources
    merged["field_evidence_modes"] = field_evidence_modes
    return merged


def resolve_match_competition_context(
    db: Session,
    match: Match,
    *,
    as_of: datetime | None = None,
    provider_observation: Mapping[str, Any] | None = None,
) -> MatchCompetitionContext | None:
    """Resolve one domestic-cup context without mutating the session."""
    cup_spec = competition_spec(getattr(match, "league", None))
    if not cup_spec or cup_spec.kind != "DOMESTIC_CUP":
        return None
    decision_at = as_of or datetime.utcnow()
    raw_season = str(match.season) if getattr(match, "season", None) else None
    season = (
        canonical_season_from_name(cup_spec.name, raw_season or "")
        or raw_season
    )
    home = _resolve_side(
        db, cup_spec=cup_spec, team_name=match.home_team,
        canonical_team_id=match.home_canonical_team_id, season=season, as_of=decision_at,
    )
    away = _resolve_side(
        db, cup_spec=cup_spec, team_name=match.away_team,
        canonical_team_id=match.away_canonical_team_id, season=season, as_of=decision_at,
    )

    persisted = db.query(MatchCompetitionContextRow).filter(
        MatchCompetitionContextRow.match_id == match.id,
    ).first()
    incoming_observation = dict(provider_observation or {})
    if incoming_observation and not isinstance(incoming_observation.get("observed_at"), datetime):
        incoming_observation["observed_at"] = decision_at
    if incoming_observation:
        incoming_observation.setdefault("evidence_mode", "FORWARD_PIT")
    strict_observations = [
        incoming_observation if (
            not isinstance(incoming_observation.get("observed_at"), datetime)
            or incoming_observation["observed_at"] <= decision_at
        ) else {},
        *_state_observations(db, int(match.id), decision_at),
        _existing_observation(persisted, decision_at),
        _whoscored_observation(db, match, decision_at),
    ]
    reconstructed_observations = [
        {
            **incoming_observation,
            "evidence_mode": "RECONSTRUCTED",
        } if (
            incoming_observation
            and isinstance(incoming_observation.get("observed_at"), datetime)
            and incoming_observation["observed_at"] > decision_at
        ) else {},
        *_state_observations(
            db, int(match.id), decision_at, after_cutoff=True,
        ),
        _existing_observation(persisted, decision_at, after_cutoff=True),
        _whoscored_reconstructed_observation(db, match, decision_at),
    ]
    # Reconstruction may only fill fields that strict PIT evidence did not
    # know. `_merge_observations` is first-wins, so it cannot overwrite PIT.
    observation = _merge_observations(
        [*strict_observations, *reconstructed_observations],
    )

    round_name = observation.get("round_name")
    round_number = _int_or_none(observation.get("round_number")) or parse_round_number(round_name)
    round_name = canonical_round_name(round_name, round_number)
    leg_number = _int_or_none(observation.get("leg_number")) or _leg_number_from_round(round_name)
    tie_format = str(observation.get("tie_format") or "UNKNOWN").upper()
    if tie_format not in {"SINGLE_LEG", "TWO_LEG"}:
        tie_format = "TWO_LEG" if leg_number in {1, 2} else "UNKNOWN"
    venue_mode = str(observation.get("venue_mode") or "UNKNOWN").upper()
    if venue_mode not in {"HOME", "NEUTRAL"}:
        neutral = _bool_or_none(observation.get("neutral_site"))
        venue_mode = "NEUTRAL" if neutral is True else "HOME" if neutral is False else "UNKNOWN"

    rule = resolve_cup_format_rule(cup_spec.name, season, round_name, round_number)
    match_metadata_source = observation.get("source")
    if rule:
        if tie_format == "UNKNOWN":
            tie_format = rule.tie_format
            match_metadata_source = match_metadata_source or rule.source
        if venue_mode == "UNKNOWN":
            venue_mode = rule.venue_mode
            match_metadata_source = match_metadata_source or rule.source

    if venue_mode == "UNKNOWN":
        venue = db.query(MatchVenueContext).filter(
            MatchVenueContext.match_id == str(match.id),
            MatchVenueContext.scraped_at <= decision_at,
        ).first()
        if venue and venue.is_neutral is not None:
            venue_mode = "NEUTRAL" if venue.is_neutral else "HOME"
            match_metadata_source = match_metadata_source or venue.source

    division_gap = None
    higher_side = "UNKNOWN"
    if home.pyramid_level is not None and away.pyramid_level is not None:
        division_gap = abs(home.pyramid_level - away.pyramid_level)
        if home.pyramid_level < away.pyramid_level:
            higher_side = "HOME"
        elif away.pyramid_level < home.pyramid_level:
            higher_side = "AWAY"
        else:
            higher_side = "SAME"

    reasons: list[str] = []
    for side_name, side in (("HOME", home), ("AWAY", away)):
        if side.ambiguous_candidates:
            reasons.append(f"CUP_{side_name}_PARENT_COMPETITION_AMBIGUOUS")
        elif side.parent_competition_key is None:
            reasons.append(f"CUP_{side_name}_PARENT_UNRESOLVED")
        if side.stale:
            reasons.append(f"CUP_{side_name}_PARENT_EVIDENCE_STALE")
    if not round_name and round_number is None:
        reasons.append("CUP_ROUND_UNKNOWN")
    if tie_format == "UNKNOWN":
        reasons.append("CUP_TIE_FORMAT_UNKNOWN")
    if venue_mode == "UNKNOWN":
        reasons.append("CUP_VENUE_UNKNOWN")
    metadata_evidence_mode = str(
        observation.get("evidence_mode") or "FORWARD_PIT"
    ).upper()
    if metadata_evidence_mode == "RECONSTRUCTED":
        reasons.append("CUP_MATCH_METADATA_RECONSTRUCTED")

    if home.parent_competition_key is None or away.parent_competition_key is None:
        status = "UNRESOLVED"
    elif reasons:
        status = "PARTIAL"
    else:
        status = "READY"
    observed_at = observation.get("observed_at")
    if not isinstance(observed_at, datetime):
        observed_at = decision_at
    provenance = {
        "home_parent_source": home.evidence_source,
        "away_parent_source": away.evidence_source,
        "match_metadata_source": match_metadata_source,
        "match_metadata_sources": observation.get("sources", []),
        "match_metadata_evidence_mode": metadata_evidence_mode,
        "match_metadata_field_sources": observation.get("field_sources", {}),
        "match_metadata_field_evidence_modes": observation.get(
            "field_evidence_modes", {},
        ),
        "format_rule_source": rule.source if rule else None,
        "resolution_as_of": decision_at.isoformat(),
    }
    return MatchCompetitionContext(
        match_id=int(match.id), competition_key=cup_spec.name,
        season_key=season, country_code=cup_spec.country_code,
        home=home, away=away, division_gap=division_gap,
        higher_division_side=higher_side, round_name=round_name,
        round_number=round_number, tie_format=tie_format, leg_number=leg_number,
        venue_mode=venue_mode, resolution_status=status,
        reason_codes=tuple(dict.fromkeys(reasons)), provenance=provenance,
        observed_at=observed_at,
    )


def persist_match_competition_context(
    db: Session,
    match: Match,
    *,
    context: MatchCompetitionContext | None = None,
    provider_observation: Mapping[str, Any] | None = None,
    as_of: datetime | None = None,
) -> MatchCompetitionContext | None:
    """Upsert a resolved result; transaction ownership remains with the caller."""
    resolved = context or resolve_match_competition_context(
        db, match, as_of=as_of, provider_observation=provider_observation,
    )
    if resolved is None:
        return None
    row = db.query(MatchCompetitionContextRow).filter(
        MatchCompetitionContextRow.match_id == match.id,
    ).first()
    if row is None:
        row = MatchCompetitionContextRow(match_id=match.id)
        db.add(row)
    payload = resolved.to_dict()
    for key in (
        "competition_key", "season_key", "country_code",
        "home_parent_competition_key", "home_pyramid_level",
        "away_parent_competition_key", "away_pyramid_level", "division_gap",
        "higher_division_side", "round_name", "round_number", "tie_format",
        "leg_number", "venue_mode", "resolution_status", "resolver_version",
    ):
        setattr(row, key, payload[key])
    row.reason_codes_json = payload["reason_codes"]
    row.provenance_json = payload["provenance"]
    row.observed_at = resolved.observed_at
    return resolved


def stored_match_competition_context(db: Session, match_id: int) -> dict[str, Any] | None:
    row = db.query(MatchCompetitionContextRow).filter(
        MatchCompetitionContextRow.match_id == match_id,
    ).first()
    if not row:
        return None
    return {
        "match_id": row.match_id,
        "competition_key": row.competition_key,
        "season_key": row.season_key,
        "country_code": row.country_code,
        "home_parent_competition_key": row.home_parent_competition_key,
        "home_pyramid_level": row.home_pyramid_level,
        "away_parent_competition_key": row.away_parent_competition_key,
        "away_pyramid_level": row.away_pyramid_level,
        "division_gap": row.division_gap,
        "higher_division_side": row.higher_division_side,
        "round_name": row.round_name,
        "round_number": row.round_number,
        "tie_format": row.tie_format,
        "leg_number": row.leg_number,
        "venue_mode": row.venue_mode,
        "resolution_status": row.resolution_status,
        "reason_codes": list(row.reason_codes_json or []),
        "provenance": dict(row.provenance_json or {}),
        "resolver_version": row.resolver_version,
        "observed_at": row.observed_at.isoformat() if row.observed_at else None,
    }


def build_prediction_cup_context(
    db: Session,
    match: Match,
    context: MatchCompetitionContext | None,
) -> dict[str, Any] | None:
    """Translate canonical context to the legacy prediction consumer shape."""
    if context is None:
        return None
    single_match = context.tie_format == "SINGLE_LEG"
    first_leg = None
    aggregate = None
    if context.tie_format == "TWO_LEG" and context.leg_number == 2 and match.match_date:
        pair_by_id = None
        if match.home_canonical_team_id and match.away_canonical_team_id:
            pair_by_id = or_(
                (Match.home_canonical_team_id == match.away_canonical_team_id)
                & (Match.away_canonical_team_id == match.home_canonical_team_id),
                (Match.home_canonical_team_id == match.home_canonical_team_id)
                & (Match.away_canonical_team_id == match.away_canonical_team_id),
            )
        pair_by_name = or_(
            (Match.home_team == match.away_team) & (Match.away_team == match.home_team),
            (Match.home_team == match.home_team) & (Match.away_team == match.away_team),
        )
        query = db.query(Match, MatchCompetitionContextRow).join(
            MatchCompetitionContextRow,
            MatchCompetitionContextRow.match_id == Match.id,
        ).filter(
            Match.league == match.league,
            Match.season == match.season,
            Match.status == "finished",
            Match.match_date >= match.match_date - timedelta(days=35),
            Match.match_date < match.match_date,
            Match.id != match.id,
            MatchCompetitionContextRow.tie_format == "TWO_LEG",
            pair_by_id if pair_by_id is not None else pair_by_name,
        )
        rows = query.order_by(Match.match_date.desc()).all()
        current_round_key = _tie_round_key(context.round_name)
        row = next((candidate for candidate, candidate_context in rows if (
            _tie_round_key(candidate_context.round_name) == current_round_key
        )), None)
        if row and row.home_score is not None and row.away_score is not None:
            first_leg = {
                "home_team": row.home_team,
                "away_team": row.away_team,
                "home_score": row.home_score,
                "away_score": row.away_score,
                "date": row.match_date.strftime("%d %b %Y") if row.match_date else "",
            }
            if row.home_canonical_team_id == match.home_canonical_team_id or (
                not row.home_canonical_team_id and row.home_team == match.home_team
            ):
                home_first, away_first = row.home_score, row.away_score
            else:
                home_first, away_first = row.away_score, row.home_score
            aggregate = {
                "home_agg_leg1": home_first,
                "away_agg_leg1": away_first,
                "leader": "home" if home_first > away_first else "away" if away_first > home_first else "level",
            }
    return {
        "competition_type": "domestic",
        "single_match": single_match,
        "tie_format": context.tie_format,
        "leg_number": context.leg_number,
        "round_name": context.round_name,
        "first_leg": first_leg,
        "aggregate": aggregate,
        "canonical_context": context.to_dict(),
    }


__all__ = (
    "MatchCompetitionContext", "RESOLVER_VERSION", "TeamCompetitionContext",
    "build_prediction_cup_context",
    "persist_match_competition_context", "resolve_match_competition_context",
    "stored_match_competition_context",
)
