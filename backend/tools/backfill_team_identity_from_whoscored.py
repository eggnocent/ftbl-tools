"""Backfill canonical team identity tables from whoscored_teams."""

from __future__ import annotations

import argparse
import json

from backend.models.database import SessionLocal, TeamProviderId, WhoScoredTeam, init_db
from backend.services.team_identity_service import TeamIdentityService


def _json_aliases(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except Exception:
        return []
    return [str(x) for x in parsed if x]


def backfill(national_teams_first: bool = False, include_clubs: bool = True, db=None) -> dict:
    owns_session = db is None
    db = db or SessionLocal()
    try:
        svc = TeamIdentityService(db)
        rows = db.query(WhoScoredTeam).all()
        if national_teams_first:
            rows = sorted(rows, key=lambda r: (not bool(r.is_national_team), r.team_name or ""))
        elif not include_clubs:
            rows = [r for r in rows if r.is_national_team]

        before_teams = db.query(WhoScoredTeam).count()
        created_canonical_ids: set[int] = set()
        mappings_created = 0
        aliases_created = 0
        provider_id_conflicts = 0

        for row in rows:
            if not include_clubs and not row.is_national_team:
                continue
            team = svc.upsert_canonical_team(
                row.canonical_team_name or row.team_name,
                country=row.country_name or row.team_country,
                is_national_team=bool(row.is_national_team),
                confederation=row.confederation,
            )
            created_canonical_ids.add(team.id)
            existing_mapping = db.query(TeamProviderId).filter_by(
                provider="whoscored",
                provider_team_id=str(row.whoscored_team_id),
            ).first()
            if existing_mapping and existing_mapping.canonical_team_id != team.id:
                provider_id_conflicts += 1
                team_id_for_alias = existing_mapping.canonical_team_id
            else:
                mapping = svc.upsert_provider_mapping(
                    team.id,
                    "whoscored",
                    row.whoscored_team_id,
                    row.team_name,
                    league_key=row.league_key_internal,
                    season_key=row.season_id,
                    stage_id=row.stage_id,
                    confidence=1.0,
                    status="AUTO_VERIFIED",
                    source="whoscored_backfill",
                )
                team_id_for_alias = mapping.canonical_team_id
                mappings_created += 1
            for alias in [row.team_name, row.canonical_team_name, *_json_aliases(row.aliases)]:
                if alias:
                    svc.upsert_alias(team_id_for_alias, alias, provider="whoscored", source="whoscored_backfill")
                    svc.upsert_alias(team_id_for_alias, alias, provider=None, source="whoscored_backfill")
                    aliases_created += 1

        db.commit()
        return {
            "source_rows": before_teams,
            "canonical_teams_touched": len(created_canonical_ids),
            "provider_mappings_created": mappings_created,
            "aliases_created": aliases_created,
            "provider_id_conflicts": provider_id_conflicts,
        }
    finally:
        if owns_session:
            db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill canonical identities from WhoScored teams")
    parser.add_argument("--national-teams-first", action="store_true")
    parser.add_argument("--national-teams-only", action="store_true")
    args = parser.parse_args()
    init_db()
    result = backfill(
        national_teams_first=args.national_teams_first,
        include_clubs=not args.national_teams_only,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
