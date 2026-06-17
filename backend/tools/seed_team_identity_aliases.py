"""Seed manual canonical team aliases."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.models.database import SessionLocal, TeamCanonical, init_db
from backend.services.team_identity_service import TeamIdentityService, normalize_team_name

DEFAULT_SEED = Path("config/team_identity_aliases_seed.json")


def seed_aliases(seed_file: str | Path = DEFAULT_SEED) -> dict:
    path = Path(seed_file)
    payload = json.loads(path.read_text(encoding="utf-8"))
    db = SessionLocal()
    try:
        svc = TeamIdentityService(db)
        teams_created = 0
        aliases_created = 0
        for item in payload:
            before_team_ids = {
                t.id for t in db.query(TeamCanonical).all()
                if normalize_team_name(t.canonical_name) == normalize_team_name(item["canonical_name"])
                and normalize_team_name(t.country) == normalize_team_name(item.get("country"))
                and bool(t.is_national_team) == bool(item.get("is_national_team", False))
            }
            team = svc.upsert_canonical_team(
                item["canonical_name"],
                country=item.get("country"),
                is_national_team=bool(item.get("is_national_team", False)),
                confederation=item.get("confederation"),
            )
            if team.id not in before_team_ids:
                teams_created += 1
            for alias in item.get("aliases") or []:
                before_alias_ids = {a.id for a in team.aliases}
                row = svc.upsert_alias(team.id, alias, provider=None, source="manual_seed")
                db.flush()
                if row and row.id not in before_alias_ids:
                    aliases_created += 1
        db.commit()
        return {"canonical_teams_seeded": teams_created, "aliases_seeded": aliases_created}
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed canonical team identity aliases")
    parser.add_argument("--seed-file", default=str(DEFAULT_SEED))
    args = parser.parse_args()
    init_db()
    print(json.dumps(seed_aliases(args.seed_file), indent=2))


if __name__ == "__main__":
    main()
