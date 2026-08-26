"""Single ingestion seam for provider-native domestic-cup fixture evidence."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from sqlalchemy.orm import Session

from backend.core.domestic_competitions import competition_spec
from backend.models.database import Match


def persist_fixture_domestic_cup_evidence(
    db: Session,
    match: Match,
    fixture: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
) -> dict[str, Any]:
    """Persist identity, state observation, and resolved context atomically.

    Transaction ownership remains with the fixture adapter.  The nested
    transaction makes all three additive records succeed or fail together,
    so a partially deployed schema cannot poison the outer fixture upsert.
    """
    spec = competition_spec(getattr(match, "league", None))
    if not spec or spec.kind != "DOMESTIC_CUP":
        return {"captured": False, "reason_codes": ["NOT_DOMESTIC_CUP"]}
    observation = fixture.get("competition_context")
    if not isinstance(observation, Mapping):
        return {"captured": False, "reason_codes": ["CONTEXT_OBSERVATION_MISSING"]}

    provider = str(
        fixture.get("provider") or observation.get("source") or ""
    ).strip().casefold()
    provider_match_id = str(
        observation.get("provider_match_id")
        or fixture.get("espn_id")
        or fixture.get("sofascore_id")
        or ""
    ).strip()
    captured_at = observed_at or datetime.utcnow()
    state_row = None
    context = None
    with db.begin_nested():
        if provider_match_id and provider in {"espn", "sofascore"}:
            from backend.services.match_identity_service import MatchIdentityService

            MatchIdentityService(db).upsert_match_provider_id(
                match_id=str(match.id),
                provider=provider,
                provider_match_id=provider_match_id,
                provider_match_name=f"{match.home_team} - {match.away_team}",
                confidence=1.0,
                status="AUTO_VERIFIED",
                source=f"{provider}_fixture",
            )

        from backend.services.domestic_cup_match_state import (
            persist_match_state_observation,
        )
        from backend.services.match_competition_context import (
            persist_match_competition_context,
        )

        state_row = persist_match_state_observation(
            db,
            match,
            observation,
            provider=provider,
            evidence_mode="FORWARD_PIT",
            observed_at=captured_at,
        )
        context = persist_match_competition_context(
            db,
            match,
            provider_observation=observation,
            as_of=captured_at,
        )
    return {
        "captured": context is not None or state_row is not None,
        "provider": provider or None,
        "provider_match_id": provider_match_id or None,
        "match_state_observation_id": (
            state_row.observation_id if state_row is not None else None
        ),
        "context_resolution_status": (
            context.resolution_status if context is not None else None
        ),
        "reason_codes": [],
    }


__all__ = ("persist_fixture_domestic_cup_evidence",)
