"""Provider-native match identity resolver."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from backend.models.database import Match, MatchProviderId, TeamProviderId
from backend.services.team_identity_service import VERIFIED_STATUSES

VALID_MATCH_MAPPING_STATUSES = VERIFIED_STATUSES | {"CANDIDATE", "REJECTED"}


class MatchIdentityService:
    def __init__(self, db: Session) -> None:
        self.db = db

    def resolve_match_provider_id(
        self,
        match_id: str | int,
        provider: str,
        *,
        production_only: bool = True,
    ) -> str | None:
        q = self.db.query(MatchProviderId).filter(
            MatchProviderId.match_id == str(match_id),
            MatchProviderId.provider == provider,
        )
        if production_only:
            q = q.filter(MatchProviderId.status.in_(VERIFIED_STATUSES))
        row = q.first()
        return row.provider_match_id if row else None

    def get_match_provider_mapping(
        self,
        match_id: str | int,
        provider: str,
        *,
        production_only: bool = True,
    ) -> MatchProviderId | None:
        q = self.db.query(MatchProviderId).filter(
            MatchProviderId.match_id == str(match_id),
            MatchProviderId.provider == provider,
        )
        if production_only:
            q = q.filter(MatchProviderId.status.in_(VERIFIED_STATUSES))
        return q.first()

    def upsert_match_provider_id(
        self,
        *,
        match_id: str | int,
        provider: str,
        provider_match_id: str | int,
        provider_match_name: str | None = None,
        confidence: float = 1.0,
        status: str = "CANDIDATE",
        source: str = "system",
    ) -> MatchProviderId:
        if status not in VALID_MATCH_MAPPING_STATUSES:
            raise ValueError(f"invalid match provider mapping status: {status}")
        match_key = str(match_id)
        provider_id = str(provider_match_id)
        row = self.db.query(MatchProviderId).filter(
            MatchProviderId.provider == provider,
            MatchProviderId.provider_match_id == provider_id,
        ).first()
        if row and row.match_id != match_key:
            raise ValueError(
                f"provider match already mapped: {provider}:{provider_id} -> match {row.match_id}"
            )
        by_match = self.db.query(MatchProviderId).filter(
            MatchProviderId.match_id == match_key,
            MatchProviderId.provider == provider,
        ).first()
        if by_match and by_match.provider_match_id != provider_id:
            raise ValueError(
                f"match already mapped for provider: {match_key}:{provider} -> {by_match.provider_match_id}"
            )
        if row is None:
            row = by_match or MatchProviderId(
                match_id=match_key,
                provider=provider,
                provider_match_id=provider_id,
            )
            self.db.add(row)
        row.provider_match_name = provider_match_name
        row.confidence = confidence
        row.status = status
        row.source = source
        row.updated_at = datetime.utcnow()
        self.db.flush()
        return row

    def find_fotmob_match_candidates(self, match_id: str | int) -> list[dict[str, Any]]:
        match = self.db.query(Match).filter(Match.id == int(match_id)).first()
        if not match:
            return []
        home_fotmob = self._team_provider_id(match.home_canonical_team_id, "fotmob")
        away_fotmob = self._team_provider_id(match.away_canonical_team_id, "fotmob")
        existing = self.db.query(MatchProviderId).filter(
            MatchProviderId.match_id == str(match_id),
            MatchProviderId.provider == "fotmob",
        ).all()
        candidates = [
            {
                "provider_match_id": row.provider_match_id,
                "provider_match_name": row.provider_match_name,
                "confidence": float(row.confidence or 0),
                "status": row.status,
                "reason": "existing_match_provider_mapping",
            }
            for row in existing
        ]
        if home_fotmob and away_fotmob:
            candidates.append({
                "home_fotmob_team_id": home_fotmob,
                "away_fotmob_team_id": away_fotmob,
                "match_date": match.match_date.isoformat() if match.match_date else None,
                "league": match.league,
                "reason": "fotmob_search_required",
            })
        return candidates

    def _team_provider_id(self, canonical_team_id: int | None, provider: str) -> str | None:
        if not canonical_team_id:
            return None
        row = self.db.query(TeamProviderId).filter(
            TeamProviderId.canonical_team_id == int(canonical_team_id),
            TeamProviderId.provider == provider,
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        ).first()
        return row.provider_team_id if row else None
