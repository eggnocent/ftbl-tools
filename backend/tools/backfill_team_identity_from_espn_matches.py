"""Backfill canonical team identities from stored ESPN match rows."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict

from backend.models.database import Match, SessionLocal, TeamAliasCanonical, TeamCanonical, TeamProviderId, init_db
from backend.services.team_identity_league_pins import (
    resolve_pin as resolve_team_league_pin,
)
from backend.services.team_identity_service import VERIFIED_STATUSES, TeamIdentityService, normalize_team_name

INTERNATIONAL_LEAGUE_TOKENS = (
    "world cup", "qualifier", "qualifiers", "friendlies", "friendly",
    "nations league", "euro", "copa america", "africa cup", "asian cup",
    "conmebol", "concacaf", "afc", "caf", "uefa",
)
CLUB_CONFEDERATION_TOKENS = (
    "champions league", "champions cup", "libertadores", "sudamericana",
    "europa league", "conference league",
)


def is_international_match(match: Match) -> bool:
    text = f"{match.league or ''} {match.league_id or ''}".casefold()
    if any(token in text for token in CLUB_CONFEDERATION_TOKENS):
        return False
    return any(token in text for token in INTERNATIONAL_LEAGUE_TOKENS)


def _team_rows(matches: list[Match]) -> dict[tuple[str, str], dict]:
    rows: dict[tuple[str, str], dict] = {}
    synthetic: dict[str, int] = defaultdict(int)
    for match in matches:
        for side in ("home", "away"):
            name = getattr(match, f"{side}_team")
            provider_id = getattr(match, f"{side}_team_espn_id", None)
            if not provider_id:
                synthetic[name] += 1
                provider_id = f"name:{name}"
            key = ("espn", str(provider_id))
            rows.setdefault(key, {
                "provider_team_id": str(provider_id),
                "provider_team_name": name,
                "league_key": match.league_id or match.league,
                "season_key": match.season,
            })
    return rows


def _build_exact_maps(db) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    alias_map: dict[str, set[int]] = {}
    for alias in db.query(TeamAliasCanonical).all():
        alias_map.setdefault(normalize_team_name(alias.alias), set()).add(alias.canonical_team_id)
    name_map: dict[str, set[int]] = {}
    for team in db.query(TeamCanonical).filter(TeamCanonical.status != "MERGED").all():
        name_map.setdefault(normalize_team_name(team.canonical_name), set()).add(team.id)
    return alias_map, name_map


def _resolve_or_create(svc: TeamIdentityService, name: str, alias_map: dict[str, set[int]], name_map: dict[str, set[int]]):
    norm = normalize_team_name(name)
    ids = alias_map.get(norm) or name_map.get(norm) or set()
    if len(ids) == 1:
        return next(iter(ids)), "AUTO_VERIFIED", 1.0, "exact"
    if len(ids) > 1:
        ranked = sorted(
            ids,
            key=lambda cid: svc.db.query(TeamProviderId).filter(
                TeamProviderId.canonical_team_id == cid,
                TeamProviderId.status.in_(VERIFIED_STATUSES),
            ).count(),
            reverse=True,
        )
        best = ranked[0]
        best_count = svc.db.query(TeamProviderId).filter(
            TeamProviderId.canonical_team_id == best,
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        ).count()
        second_count = svc.db.query(TeamProviderId).filter(
            TeamProviderId.canonical_team_id == ranked[1],
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        ).count()
        if best_count > second_count:
            return best, "AUTO_VERIFIED", 1.0, "ambiguous_exact_prefer_verified"
        return sorted(ids)[0], "CANDIDATE", 0.5, "ambiguous_exact"
    team = svc.upsert_canonical_team(name)
    svc.upsert_alias(team.id, name, provider="espn", source="espn_match_backfill")
    svc.upsert_alias(team.id, name, provider=None, source="espn_match_backfill")
    alias_map.setdefault(norm, set()).add(team.id)
    name_map.setdefault(norm, set()).add(team.id)
    return team.id, "AUTO_VERIFIED", 1.0, "single_source_new"


def backfill(update_matches: bool = True, international_only: bool = False, db=None) -> dict:
    owns_session = db is None
    db = db or SessionLocal()
    try:
        svc = TeamIdentityService(db)
        matches = db.query(Match).all()
        if international_only:
            matches = [m for m in matches if is_international_match(m)]
        mappings = {"AUTO_VERIFIED": 0, "CANDIDATE": 0}
        provider_id_conflicts = 0
        alias_map, name_map = _build_exact_maps(db)

        for row in _team_rows(matches).values():
            canonical_id, status, confidence, reason = _resolve_or_create(
                svc, row["provider_team_name"], alias_map, name_map
            )
            existing_mapping = db.query(TeamProviderId).filter_by(
                provider="espn",
                provider_team_id=str(row["provider_team_id"]),
            ).first()
            if existing_mapping and existing_mapping.canonical_team_id != canonical_id:
                existing_count = db.query(TeamProviderId).filter(
                    TeamProviderId.canonical_team_id == existing_mapping.canonical_team_id,
                    TeamProviderId.status.in_(VERIFIED_STATUSES),
                ).count()
                target_count = db.query(TeamProviderId).filter(
                    TeamProviderId.canonical_team_id == canonical_id,
                    TeamProviderId.status.in_(VERIFIED_STATUSES),
                ).count()
                can_reassign_synthetic = (
                    str(row["provider_team_id"]).startswith("name:")
                    and target_count > existing_count
                    and status in ("AUTO_VERIFIED", "MANUAL_APPROVED")
                )
                if (
                    existing_mapping.status == "CANDIDATE"
                    and status in ("AUTO_VERIFIED", "MANUAL_APPROVED")
                ) or can_reassign_synthetic:
                    existing_mapping.canonical_team_id = canonical_id
                    existing_mapping.provider_team_name = row["provider_team_name"]
                    existing_mapping.league_key = row.get("league_key")
                    existing_mapping.season_key = row.get("season_key")
                    existing_mapping.confidence = confidence
                    existing_mapping.status = status
                    existing_mapping.source = f"espn_match_backfill:{reason}:upgraded_or_reassigned_synthetic"
                    mappings[status] = mappings.get(status, 0) + 1
                else:
                    provider_id_conflicts += 1
                    canonical_id = existing_mapping.canonical_team_id
            elif existing_mapping and existing_mapping.status == "CANDIDATE" and status in ("AUTO_VERIFIED", "MANUAL_APPROVED"):
                existing_mapping.provider_team_name = row["provider_team_name"]
                existing_mapping.league_key = row.get("league_key")
                existing_mapping.season_key = row.get("season_key")
                existing_mapping.confidence = confidence
                existing_mapping.status = status
                existing_mapping.source = f"espn_match_backfill:{reason}:upgraded_candidate"
                mappings[status] = mappings.get(status, 0) + 1
            else:
                svc.upsert_provider_mapping(
                    canonical_id,
                    "espn",
                    row["provider_team_id"],
                    row["provider_team_name"],
                    league_key=row.get("league_key"),
                    season_key=row.get("season_key"),
                    confidence=confidence,
                    status=status,
                    source=f"espn_match_backfill:{reason}",
                )
                mappings[status] = mappings.get(status, 0) + 1
            svc.upsert_alias(canonical_id, row["provider_team_name"], provider="espn", source="espn_match_backfill")

        unresolved = 0
        updated = 0
        if update_matches:
            for match in matches:
                missing = []
                for side in ("home", "away"):
                    espn_id = getattr(match, f"{side}_team_espn_id", None)
                    name = getattr(match, f"{side}_team")
                    # Nama yang dipakai DUA klub berbeda tak bisa dipisahkan oleh
                    # `name:<nama>`: kuncinya unik global, jadi satu klub pasti
                    # salah. Pin (liga, nama) yang sudah diverifikasi manusia
                    # menang di sini — kalau tidak, perbaikan identitasnya akan
                    # ditimpa lagi setiap `POST /scrape/espn/all`.
                    pinned = resolve_team_league_pin(match.league, name)
                    if pinned is not None:
                        setattr(match, f"{side}_canonical_team_id", pinned)
                        continue
                    provider_id = espn_id or f"name:{name}"
                    canonical_id = svc.resolve_team_by_provider("espn", provider_id, production_only=True)
                    setattr(match, f"{side}_canonical_team_id", canonical_id)
                    if not canonical_id:
                        missing.append(side)
                if missing:
                    match.mapping_status = "TEAM_MAPPING_REQUIRED"
                    unresolved += 1
                else:
                    match.mapping_status = "READY"
                    updated += 1
        db.commit()
        return {
            "matches_seen": len(matches),
            "provider_mappings": mappings,
            "provider_id_conflicts": provider_id_conflicts,
            "matches_ready": updated,
            "matches_team_mapping_required": unresolved,
        }
    finally:
        if owns_session:
            db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill canonical identities from ESPN matches")
    parser.add_argument("--no-update-matches", action="store_true")
    parser.add_argument("--international-only", action="store_true")
    args = parser.parse_args()
    init_db()
    print(json.dumps(backfill(
        update_matches=not args.no_update_matches,
        international_only=args.international_only,
    ), indent=2))


if __name__ == "__main__":
    main()
