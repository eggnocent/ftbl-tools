"""Backfill canonical team identity tables from local FotMob team IDs."""

from __future__ import annotations

import argparse
import json

from backend.models.database import SessionLocal, TeamAliasCanonical, TeamCanonical, TeamProviderId, init_db
from backend.scraper.fotmob import TEAMS
from backend.services.team_identity_service import TeamIdentityService, normalize_team_name


def _build_exact_maps(db) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    alias_map: dict[str, set[int]] = {}
    for alias in db.query(TeamAliasCanonical).all():
        alias_map.setdefault(normalize_team_name(alias.alias), set()).add(alias.canonical_team_id)
    name_map: dict[str, set[int]] = {}
    for team in db.query(TeamCanonical).all():
        name_map.setdefault(normalize_team_name(team.canonical_name), set()).add(team.id)
    return alias_map, name_map


def _resolve_or_create(svc: TeamIdentityService, name: str, alias_map: dict[str, set[int]], name_map: dict[str, set[int]]):
    norm = normalize_team_name(name)
    ids = alias_map.get(norm) or name_map.get(norm) or set()
    if len(ids) == 1:
        return next(iter(ids)), "AUTO_VERIFIED", 1.0, "exact"
    if len(ids) > 1:
        return sorted(ids)[0], "CANDIDATE", 0.5, "ambiguous_exact"
    team = svc.upsert_canonical_team(name)
    svc.upsert_alias(team.id, name, provider="fotmob", source="fotmob_backfill")
    svc.upsert_alias(team.id, name, provider=None, source="fotmob_backfill")
    alias_map.setdefault(norm, set()).add(team.id)
    name_map.setdefault(norm, set()).add(team.id)
    return team.id, "AUTO_VERIFIED", 1.0, "single_source_new"


def backfill(db=None) -> dict:
    owns_session = db is None
    db = db or SessionLocal()
    try:
        svc = TeamIdentityService(db)
        alias_map, name_map = _build_exact_maps(db)
        mappings = {"AUTO_VERIFIED": 0, "CANDIDATE": 0}
        aliases = 0
        provider_id_conflicts = 0
        for name, team_id in TEAMS.items():
            canonical_id, status, confidence, reason = _resolve_or_create(svc, name, alias_map, name_map)
            existing_mapping = db.query(TeamProviderId).filter_by(
                provider="fotmob",
                provider_team_id=str(team_id),
            ).first()
            if existing_mapping and existing_mapping.canonical_team_id != canonical_id:
                provider_id_conflicts += 1
                canonical_id = existing_mapping.canonical_team_id
            else:
                svc.upsert_provider_mapping(
                    canonical_id,
                    "fotmob",
                    team_id,
                    name,
                    confidence=confidence,
                    status=status,
                    source=f"fotmob_backfill:{reason}",
                )
                mappings[status] = mappings.get(status, 0) + 1
            svc.upsert_alias(canonical_id, name, provider="fotmob", source="fotmob_backfill")
            svc.upsert_alias(canonical_id, name, provider=None, source="fotmob_backfill")
            aliases += 1
        db.commit()
        return {
            "source_rows": len(TEAMS),
            "provider_mappings": mappings,
            "aliases_created": aliases,
            "provider_id_conflicts": provider_id_conflicts,
        }
    finally:
        if owns_session:
            db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill canonical identities from FotMob static TEAMS")
    parser.parse_args()
    init_db()
    print(json.dumps(backfill(), indent=2))


if __name__ == "__main__":
    main()
