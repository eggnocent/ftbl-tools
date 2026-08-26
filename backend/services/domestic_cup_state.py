"""Deep read-only interface for all canonical domestic-cup state.

Callers should enter through :func:`resolve_domestic_cup_state` instead of
coordinating parent-league, format, tie, and aggregate resolvers themselves.
The older resolvers remain compatibility adapters during migration.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Mapping

from sqlalchemy.orm import Session

from backend.models.database import Match
from backend.services.domestic_cup_match_state import (
    DomesticCupMatchState,
    resolve_domestic_cup_match_state,
)
from backend.services.match_competition_context import (
    MatchCompetitionContext,
    resolve_match_competition_context,
)


DOMESTIC_CUP_STATE_INTERFACE_VERSION = "domestic_cup_state_v1"


@dataclass(frozen=True)
class DomesticCupStateResolution:
    context: MatchCompetitionContext
    match_state: DomesticCupMatchState
    resolution_status: str
    reason_codes: tuple[str, ...]
    resolved_as_of: datetime
    interface_version: str = DOMESTIC_CUP_STATE_INTERFACE_VERSION

    @property
    def format_resolution_status(self) -> str:
        return self.context.format_resolution_status

    @property
    def parent_resolution_status(self) -> str:
        return self.context.parent_resolution_status

    @property
    def prediction_eligible(self) -> bool:
        return bool(
            self.context.format_resolution_status == "READY"
            and self.context.parent_resolution_status == "READY"
            and self.context.format_evidence_mode == "FORWARD_PIT"
            and self.match_state.resolution_status == "READY"
            and self.match_state.evidence_mode == "FORWARD_PIT"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "applicable": True,
            "interface_version": self.interface_version,
            "resolution_status": self.resolution_status,
            "format_resolution_status": self.format_resolution_status,
            "parent_resolution_status": self.parent_resolution_status,
            "prediction_eligible": self.prediction_eligible,
            "competition_key": self.context.competition_key,
            "country_code": self.context.country_code,
            "season_key": self.context.season_key,
            "stage_code": self.context.stage_code,
            "round_code": self.context.round_code,
            "tie_id": self.context.tie_id,
            "tie_format": self.context.tie_format,
            "leg_number": self.context.leg_number,
            "venue_mode": self.context.venue_mode,
            "format_family": self.context.format_family,
            "reason_codes": list(self.reason_codes),
            "competition_context": self.context.to_dict(),
            "match_state": self.match_state.to_dict(),
            "resolved_as_of": self.resolved_as_of.isoformat(),
        }


def resolve_domestic_cup_state(
    db: Session,
    match: Match,
    *,
    as_of: datetime | None = None,
    event_as_of: datetime | None = None,
    provider_observation: Mapping[str, Any] | None = None,
) -> DomesticCupStateResolution | None:
    """Resolve one coherent snapshot and never mutate the session."""
    decision_at = as_of or datetime.now(UTC).replace(tzinfo=None)
    context = resolve_match_competition_context(
        db,
        match,
        as_of=decision_at,
        provider_observation=provider_observation,
    )
    if context is None:
        return None
    state = resolve_domestic_cup_match_state(
        db,
        match,
        context,
        as_of=decision_at,
        event_as_of=event_as_of or decision_at,
    )
    if state is None:
        return None
    reasons = tuple(dict.fromkeys((*context.reason_codes, *state.reason_codes)))
    if (
        context.format_resolution_status == "CONFLICT"
        or context.parent_resolution_status == "CONFLICT"
    ):
        status = "CONFLICT"
    elif context.resolution_status == "READY" and state.resolution_status == "READY":
        status = "READY"
    elif context.resolution_status == "UNRESOLVED" and state.resolution_status == "UNKNOWN":
        status = "UNRESOLVED"
    else:
        status = "PARTIAL"
    return DomesticCupStateResolution(
        context=context,
        match_state=state,
        resolution_status=status,
        reason_codes=reasons,
        resolved_as_of=decision_at,
    )


__all__ = (
    "DOMESTIC_CUP_STATE_INTERFACE_VERSION",
    "DomesticCupStateResolution",
    "resolve_domestic_cup_state",
)
