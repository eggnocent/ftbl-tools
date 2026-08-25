"""Read model for Tier A WhoScored ingestion and legacy-stat coverage."""

from __future__ import annotations

from collections import Counter
from collections.abc import Hashable

from sqlalchemy import or_
from sqlalchemy.orm import Session

from backend.core.tier_a_catalog import TIER_A_LEAGUES, TierALeague
from backend.models.database import (
    TeamCanonical,
    TeamProviderId,
    TeamStatSnapshot,
    TeamStats,
)
from backend.scraper.espn import canonical_season
from backend.services.canonical_identity_resolver import (
    CanonicalRedirectError,
    effective_snapshot_canonical_id,
    resolve_canonical_id,
)
from backend.services.team_identity_service import (
    VERIFIED_STATUSES,
    identity_team_names,
    normalize_team_name,
)


def _logical_team_key(db: Session, row: TeamStats) -> Hashable:
    if row.canonical_team_id is not None:
        return ("canonical", int(resolve_canonical_id(db, row.canonical_team_id)))
    return ("name", normalize_team_name(row.team_name))


def _provider_team_key(db: Session, row: TeamStatSnapshot) -> Hashable:
    canonical_id = effective_snapshot_canonical_id(db, row)
    if canonical_id is not None:
        return ("canonical", int(canonical_id))
    return ("name", normalize_team_name(row.provider_team_name))


def _verified_provider_mapping(
    db: Session,
    provider: str,
    provider_team_id: str | int | None,
) -> TeamProviderId | None:
    value = str(provider_team_id or "").strip()
    if not value:
        return None
    return (
        db.query(TeamProviderId)
        .filter(
            TeamProviderId.provider == provider,
            TeamProviderId.provider_team_id == value,
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        )
        .first()
    )


def _name_matches_identity(db: Session, canonical_id: int, name: str) -> bool:
    incoming = normalize_team_name(name)
    accepted = {
        normalize_team_name(item)
        for item in identity_team_names(db, canonical_id)
        if item
    }
    return bool(incoming and incoming in accepted)


def _snapshot_query(db: Session, league: TierALeague):
    # New writes use the display name as competition_key; the registry key is
    # also accepted so the read model survives the planned writer cleanup.
    return db.query(TeamStatSnapshot).filter(
        TeamStatSnapshot.provider == "whoscored",
        TeamStatSnapshot.scope == "overall",
        or_(
            TeamStatSnapshot.competition_key == league.league_key,
            TeamStatSnapshot.competition_key == league.name,
            TeamStatSnapshot.competition_name == league.name,
        ),
    )


def _league_coverage(db: Session, league: TierALeague) -> dict:
    target_season = canonical_season(league.name)
    team_rows = (
        db.query(TeamStats)
        .filter(
            TeamStats.league == league.name,
            TeamStats.season == target_season,
        )
        .all()
    )

    identity_conflict_keys: set[Hashable] = set()
    unmapped_keys: set[Hashable] = set()
    referenced_canonical_ids: set[int] = set()

    logical_key_rows: list[tuple[Hashable, TeamStats]] = []
    for row in team_rows:
        try:
            key = _logical_team_key(db, row)
        except CanonicalRedirectError:
            key = ("redirect-error", int(row.canonical_team_id))
            identity_conflict_keys.add(("team_stats_redirect", int(row.id)))
        logical_key_rows.append((key, row))
        if row.canonical_team_id is None:
            unmapped_keys.add(("name", normalize_team_name(row.team_name)))
        else:
            referenced_canonical_ids.add(int(row.canonical_team_id))

        sofascore_mapping = _verified_provider_mapping(
            db,
            "sofascore",
            row.sofascore_team_id,
        )
        if sofascore_mapping is not None:
            try:
                mapped_id = int(resolve_canonical_id(
                    db,
                    sofascore_mapping.canonical_team_id,
                ))
                stored_id = (
                    int(resolve_canonical_id(db, row.canonical_team_id))
                    if row.canonical_team_id is not None
                    else None
                )
                if (
                    stored_id != mapped_id
                    or not _name_matches_identity(db, mapped_id, row.team_name)
                ):
                    identity_conflict_keys.add(("team_stats", int(row.id)))
            except CanonicalRedirectError:
                identity_conflict_keys.add(("team_stats", int(row.id)))

    logical_counter = Counter(key for key, _row in logical_key_rows)
    logical_keys = set(logical_counter)
    complete_keys = {
        key
        for key, row in logical_key_rows
        if row.ws_xg_per_match is not None and row.ws_xga_per_match is not None
    }
    duplicate_logical_rows = sum(
        max(0, count - 1) for count in logical_counter.values()
    )

    latest_provider_snapshot = (
        _snapshot_query(db, league)
        .order_by(TeamStatSnapshot.scraped_at.desc(), TeamStatSnapshot.id.desc())
        .first()
    )
    latest_target_snapshot = (
        _snapshot_query(db, league)
        .filter(TeamStatSnapshot.season_key == target_season)
        .order_by(TeamStatSnapshot.scraped_at.desc(), TeamStatSnapshot.id.desc())
        .first()
    )

    provider_rows: list[TeamStatSnapshot] = []
    if latest_target_snapshot is not None:
        provider_rows = (
            _snapshot_query(db, league)
            .filter(
                TeamStatSnapshot.season_key == target_season,
                TeamStatSnapshot.ingestion_run_id
                == latest_target_snapshot.ingestion_run_id,
            )
            .all()
        )

    provider_keys: set[Hashable] = set()
    for row in provider_rows:
        try:
            effective_id = effective_snapshot_canonical_id(db, row)
            key = _provider_team_key(db, row)
        except CanonicalRedirectError:
            effective_id = None
            key = ("redirect-error", "snapshot", int(row.id))
            identity_conflict_keys.add(("snapshot_redirect", int(row.id)))
        provider_keys.add(key)
        if row.canonical_team_id is not None:
            referenced_canonical_ids.add(int(row.canonical_team_id))
        if effective_id is None:
            unmapped_keys.add(("name", normalize_team_name(row.provider_team_name)))

        mapping = _verified_provider_mapping(
            db,
            str(row.provider).lower(),
            row.provider_team_id,
        )
        if mapping is not None:
            try:
                mapped_id = int(resolve_canonical_id(db, mapping.canonical_team_id))
                if not _name_matches_identity(
                    db,
                    mapped_id,
                    row.provider_team_name,
                ):
                    identity_conflict_keys.add(("snapshot", int(row.id)))
            except CanonicalRedirectError:
                identity_conflict_keys.add(("snapshot", int(row.id)))

    merged_redirect_missing = 0
    if referenced_canonical_ids:
        merged_redirect_missing = (
            db.query(TeamCanonical)
            .filter(
                TeamCanonical.id.in_(referenced_canonical_ids),
                TeamCanonical.status == "MERGED",
                TeamCanonical.merged_into_canonical_id.is_(None),
            )
            .count()
        )
    logical_count = len(logical_keys)
    complete_count = len(complete_keys)
    provider_count = len(provider_keys)
    denominator = max(provider_count, logical_count)
    coverage_pct = round(complete_count / denominator * 100, 1) if denominator else 0.0

    if latest_target_snapshot is not None:
        is_ready = (
            provider_count > 0
            and not unmapped_keys
            and not identity_conflict_keys
            and duplicate_logical_rows == 0
            and merged_redirect_missing == 0
            and provider_keys == logical_keys == complete_keys
        )
        status = "ready" if is_ready else "partial"
    elif latest_provider_snapshot is not None:
        status = "stale"
    else:
        status = "missing"

    last_scraped = (
        max((row.scraped_at for row in provider_rows), default=None)
        if provider_rows
        else (
            latest_provider_snapshot.scraped_at
            if latest_provider_snapshot is not None
            else None
        )
    )
    return {
        "league_key": league.league_key,
        "name": league.name,
        "country": league.country,
        "continent": league.continent,
        "season_mode": league.season_mode,
        "target_season": target_season,
        "latest_provider_season": (
            latest_provider_snapshot.season_key
            if latest_provider_snapshot is not None
            else None
        ),
        "raw_team_rows": len(team_rows),
        "logical_team_count": logical_count,
        "provider_team_count": provider_count,
        "ws_complete_count": complete_count,
        "identity_unmapped": len(unmapped_keys),
        "identity_conflicts": len(identity_conflict_keys),
        "duplicate_logical_rows": duplicate_logical_rows,
        "merged_redirect_missing": merged_redirect_missing,
        "coverage_pct": coverage_pct,
        "last_scraped": last_scraped.isoformat() if last_scraped else None,
        "status": status,
    }


def build_tier_a_coverage(db: Session) -> dict:
    leagues = [_league_coverage(db, league) for league in TIER_A_LEAGUES]
    return {
        "tier": "A",
        "provider": "whoscored",
        "total": len(leagues),
        "leagues": leagues,
    }
