"""Backfill FotMob national-team provider IDs into canonical identity tables."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from backend.models.database import (
    SessionLocal,
    TeamAliasCanonical,
    TeamCanonical,
    TeamProviderId,
    init_db,
)
from backend.services.team_identity_service import VERIFIED_STATUSES, TeamIdentityService, normalize_team_name

DEFAULT_CONFIG = Path("config/fotmob_national_team_ids.json")


def _canonical_candidates(db, names: list[str]) -> list[TeamCanonical]:
    norms = {normalize_team_name(n) for n in names if n}
    out: dict[int, TeamCanonical] = {}
    for team in db.query(TeamCanonical).filter(TeamCanonical.is_national_team.is_(True)).all():
        if normalize_team_name(team.canonical_name) in norms:
            out[team.id] = team
    for alias in db.query(TeamAliasCanonical).all():
        if normalize_team_name(alias.alias) not in norms:
            continue
        team = db.query(TeamCanonical).filter(
            TeamCanonical.id == alias.canonical_team_id,
            TeamCanonical.is_national_team.is_(True),
        ).first()
        if team:
            out[team.id] = team
    return list(out.values())


def _verified_provider_count(db, canonical_team_id: int) -> int:
    return db.query(TeamProviderId).filter(
        TeamProviderId.canonical_team_id == canonical_team_id,
        TeamProviderId.status.in_(VERIFIED_STATUSES),
    ).count()


def resolve_config_team(db, svc: TeamIdentityService, item: dict[str, Any]) -> tuple[int, str]:
    names = [item.get("canonical_name"), item.get("fotmob_team_name"), *(item.get("aliases") or [])]
    candidates = _canonical_candidates(db, [n for n in names if n])
    if candidates:
        candidates.sort(key=lambda t: (_verified_provider_count(db, t.id), t.id), reverse=True)
        return candidates[0].id, "exact_prefer_verified"

    team = svc.upsert_canonical_team(
        item["canonical_name"],
        country=item.get("canonical_name"),
        is_national_team=True,
        confederation=item.get("confederation"),
    )
    return team.id, "created_from_config"


def backfill(config_file: str | Path = DEFAULT_CONFIG, db=None) -> dict:
    owns_session = db is None
    db = db or SessionLocal()
    try:
        payload = json.loads(Path(config_file).read_text(encoding="utf-8"))
        svc = TeamIdentityService(db)
        counts = {"MANUAL_APPROVED": 0, "CANDIDATE": 0}
        rejected_ambiguous = 0
        aliases = 0

        for item in payload:
            status = item.get("status") or "CANDIDATE"
            if status not in ("MANUAL_APPROVED", "CANDIDATE"):
                status = "CANDIDATE"
            canonical_id, reason = resolve_config_team(db, svc, item)
            existing = db.query(TeamProviderId).filter_by(
                provider="fotmob",
                provider_team_id=str(item["fotmob_team_id"]),
            ).first()
            if existing and existing.canonical_team_id != canonical_id:
                rejected_ambiguous += 1
                status = "CANDIDATE"
                canonical_id = existing.canonical_team_id

            svc.upsert_provider_mapping(
                canonical_id,
                "fotmob",
                str(item["fotmob_team_id"]),
                item["fotmob_team_name"],
                confidence=1.0 if status == "MANUAL_APPROVED" else 0.5,
                status=status,
                source=f"fotmob_national_team_ids_seed:{reason}:{item.get('source', 'config')}",
            )
            for alias in [item.get("canonical_name"), item.get("fotmob_team_name"), *(item.get("aliases") or [])]:
                if alias:
                    svc.upsert_alias(canonical_id, alias, provider="fotmob", source="fotmob_national_team_ids_seed")
                    svc.upsert_alias(canonical_id, alias, provider=None, source="fotmob_national_team_ids_seed")
                    aliases += 1
            counts[status] = counts.get(status, 0) + 1
        db.commit()
        return {
            "config_entries": len(payload),
            "provider_mappings": counts,
            "aliases_touched": aliases,
            "rejected_ambiguous": rejected_ambiguous,
        }
    finally:
        if owns_session:
            db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill FotMob national-team identity mappings")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    args = parser.parse_args()
    init_db()
    print(json.dumps(backfill(args.config), indent=2))


if __name__ == "__main__":
    main()

