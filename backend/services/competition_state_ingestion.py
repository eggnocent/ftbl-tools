"""Fixture and scanner adapters for the competition-state module."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from sqlalchemy.orm import Session

from backend.core.competition_formats import resolve_competition_code
from backend.models.database import Match, MatchProviderId, WhoScoredMatch
from backend.services.competition_state import (
    CaptureResult,
    capture_competition_observation,
    whoscored_observation,
)
from backend.services.match_identity_service import MatchIdentityService
from backend.services.team_identity_service import VERIFIED_STATUSES


def persist_fixture_competition_evidence(
    db: Session,
    match: Match,
    fixture: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
) -> dict[str, Any]:
    """Append UEFA fixture evidence while leaving transaction ownership outside."""
    competition_code = resolve_competition_code(fixture.get("league"))
    if competition_code is None:
        return CaptureResult(applicable=False, captured=False).to_dict()
    raw = fixture.get("competition_context")
    observation = dict(raw) if isinstance(raw, Mapping) else {}
    provider = str(
        fixture.get("provider") or observation.get("provider")
        or observation.get("source") or "unknown"
    ).strip().casefold()
    provider_match_id = str(
        observation.get("provider_match_id")
        or fixture.get("provider_match_id")
        or fixture.get("espn_id")
        or fixture.get("sofascore_id")
        or ""
    ).strip()
    observation.update({
        "provider": provider,
        "provider_match_id": provider_match_id or None,
        "competition_code": competition_code,
        "competition": fixture.get("league"),
        "league_id": fixture.get("league_id"),
        "season": fixture.get("season") or match.season,
        "match_status": fixture.get("status"),
        "home_score": fixture.get("home_score"),
        "away_score": fixture.get("away_score"),
        "observed_at": observed_at or datetime.utcnow(),
        "evidence_mode": "FORWARD_PIT",
    })
    with db.begin_nested():
        if provider in {"espn", "sofascore"} and provider_match_id:
            MatchIdentityService(db).upsert_match_provider_id(
                match_id=match.id,
                provider=provider,
                provider_match_id=provider_match_id,
                provider_match_name=f"{match.home_team} - {match.away_team}",
                confidence=1.0,
                status="AUTO_VERIFIED",
                source=f"{provider}_fixture",
            )
        result = capture_competition_observation(db, match, observation)
    return result.to_dict()


def capture_mapped_whoscored_match(
    db: Session,
    row: WhoScoredMatch,
    *,
    observed_at: datetime | None = None,
) -> dict[str, Any]:
    """Capture a WhoScored row only through a verified local match identity."""
    if row.whoscored_match_id is None:
        return CaptureResult(applicable=False, captured=False).to_dict()
    mapping = db.query(MatchProviderId).filter(
        MatchProviderId.provider == "whoscored",
        MatchProviderId.provider_match_id == str(row.whoscored_match_id),
        MatchProviderId.status.in_(VERIFIED_STATUSES),
    ).one_or_none()
    if mapping is None:
        return {
            **CaptureResult(applicable=False, captured=False).to_dict(),
            "reason_codes": ["COMP_STATE_VERIFIED_MATCH_ID_REQUIRED"],
        }
    try:
        local_match_id = int(mapping.match_id)
    except (TypeError, ValueError):
        return {
            **CaptureResult(applicable=False, captured=False).to_dict(),
            "reason_codes": ["COMP_STATE_VERIFIED_MATCH_ID_INVALID"],
        }
    match = db.get(Match, local_match_id)
    if match is None or resolve_competition_code(match.league) is None:
        return CaptureResult(applicable=False, captured=False).to_dict()
    result = capture_competition_observation(
        db,
        match,
        whoscored_observation(
            match,
            row,
            observed_at=observed_at or datetime.utcnow(),
            evidence_mode="FORWARD_PIT",
        ),
    )
    return result.to_dict()


__all__ = (
    "capture_mapped_whoscored_match",
    "persist_fixture_competition_evidence",
)
