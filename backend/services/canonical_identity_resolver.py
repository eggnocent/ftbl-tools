"""Resolve auditable canonical-team merge redirects.

The redirect is deliberately separate from fresh name matching.  It only says
that a reviewed historical entity is equivalent to one current entity; it must
never create a fuzzy merge.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from backend.models.database import TeamCanonical, TeamProviderId
from backend.services.team_identity_service import VERIFIED_STATUSES


DEFAULT_MAX_REDIRECT_HOPS = 16


class CanonicalRedirectError(ValueError):
    """A persisted redirect graph is malformed or cannot be resolved safely."""


def resolve_canonical_id(
    db: Session,
    canonical_team_id: int | None,
    *,
    max_hops: int = DEFAULT_MAX_REDIRECT_HOPS,
) -> int | None:
    """Follow explicit redirects and return the current canonical ID.

    Unknown IDs are returned unchanged so callers can preserve a foreign audit
    value.  Malformed persisted graphs fail closed rather than guessing.
    """
    if canonical_team_id is None:
        return None
    current = int(canonical_team_id)
    seen: set[int] = set()
    hops = 0
    while True:
        if current in seen:
            raise CanonicalRedirectError(
                f"canonical redirect cycle detected at {current}"
            )
        seen.add(current)
        row = db.get(TeamCanonical, current)
        if row is None or row.merged_into_canonical_id is None:
            return current
        target = int(row.merged_into_canonical_id)
        if target == current:
            raise CanonicalRedirectError(
                f"canonical self redirect detected at {current}"
            )
        hops += 1
        if hops > max_hops:
            raise CanonicalRedirectError(
                f"canonical redirect hop limit exceeded from {canonical_team_id}"
            )
        current = target


def equivalent_canonical_ids(
    db: Session,
    canonical_team_id: int,
    *,
    max_hops: int = DEFAULT_MAX_REDIRECT_HOPS,
) -> set[int]:
    """Return every stored ID whose redirect chain ends at the same entity."""
    root = resolve_canonical_id(db, canonical_team_id, max_hops=max_hops)
    assert root is not None
    equivalent: set[int] = set()
    for (candidate_id,) in db.query(TeamCanonical.id).all():
        if resolve_canonical_id(db, candidate_id, max_hops=max_hops) == root:
            equivalent.add(int(candidate_id))
    if not equivalent:
        equivalent.add(int(root))
    return equivalent


def effective_snapshot_canonical_id(db: Session, snapshot) -> int | None:
    """Interpret an immutable snapshot using current verified identity first."""
    provider_team_id = str(snapshot.provider_team_id or "").strip()
    if provider_team_id:
        mapping = (
            db.query(TeamProviderId)
            .filter(
                TeamProviderId.provider == str(snapshot.provider).lower(),
                TeamProviderId.provider_team_id == provider_team_id,
                TeamProviderId.status.in_(VERIFIED_STATUSES),
            )
            .first()
        )
        if mapping is not None:
            return resolve_canonical_id(db, int(mapping.canonical_team_id))
    if snapshot.canonical_team_id is not None:
        return resolve_canonical_id(db, int(snapshot.canonical_team_id))
    return None
