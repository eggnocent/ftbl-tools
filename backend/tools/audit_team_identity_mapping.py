"""Audit canonical team identity mapping coverage."""

from __future__ import annotations

import argparse
from collections import defaultdict

from backend.models.database import Match, SessionLocal, TeamCanonical, TeamProviderId, init_db
from backend.services.team_identity_service import VERIFIED_STATUSES, TeamIdentityService


def _count_provider(db, provider: str, national_only: bool = False) -> int:
    q = db.query(TeamProviderId).join(TeamCanonical, TeamCanonical.id == TeamProviderId.canonical_team_id).filter(
        TeamProviderId.provider == provider,
        TeamProviderId.status.in_(VERIFIED_STATUSES),
    )
    if national_only:
        q = q.filter(TeamCanonical.is_national_team.is_(True))
    return q.count()


def build_audit(national_teams: bool = False) -> str:
    db = SessionLocal()
    try:
        svc = TeamIdentityService(db)
        lines: list[str] = []
        total = db.query(TeamCanonical).count()
        lines.append(f"canonical teams total: {total}")
        lines.append("provider mappings:")
        for provider in ("espn", "fotmob", "whoscored"):
            lines.append(f"- {provider}: {_count_provider(db, provider)}")

        nat_q = db.query(TeamCanonical).filter(TeamCanonical.is_national_team.is_(True))
        nat_total = nat_q.count()
        nat_ids = [row.id for row in nat_q.all()]
        lines.append("")
        lines.append("national teams:")
        lines.append(f"- total canonical: {nat_total}")
        mapped = {}
        for provider in ("espn", "fotmob", "whoscored"):
            provider_ids = {
                row.canonical_team_id
                for row in db.query(TeamProviderId).filter(
                    TeamProviderId.provider == provider,
                    TeamProviderId.status.in_(VERIFIED_STATUSES),
                    TeamProviderId.canonical_team_id.in_(nat_ids or [-1]),
                ).all()
            }
            mapped[provider] = provider_ids
            lines.append(f"- mapped {provider}: {len(provider_ids)}")
        all_three = mapped["espn"] & mapped["fotmob"] & mapped["whoscored"]
        lines.append(f"- mapped all three: {len(all_three)}")
        for provider in ("espn", "fotmob", "whoscored"):
            lines.append(f"- missing {provider}: {len(set(nat_ids) - mapped[provider])}")

        lines.append("")
        lines.append("ambiguous candidates:")
        lines.append("provider | provider_team_id | provider_team_name | candidate canonical ids | reason")
        candidate_rows = db.query(TeamProviderId).filter(TeamProviderId.status == "CANDIDATE").all()
        for row in candidate_rows:
            reason = row.source or "candidate"
            lines.append(
                f"{row.provider} | {row.provider_team_id} | {row.provider_team_name} | "
                f"{row.canonical_team_id} | {reason}"
            )

        lines.append("")
        lines.append("unresolved matches:")
        lines.append("match_id | league | home_team | away_team | missing_side | reason")
        q = db.query(Match)
        if national_teams:
            q = q.filter(Match.league.in_([
                "FIFA World Cup",
                "UEFA WC Qualifiers",
                "CONMEBOL WC Qualifiers",
                "CONCACAF WC Qualifiers",
                "AFC WC Qualifiers",
                "CAF WC Qualifiers",
                "UEFA Nations League",
                "CONCACAF Nations League",
                "FIFA Friendlies",
                "Copa America",
                "EURO",
                "Africa Cup of Nations",
                "AFC Asian Cup",
            ]))
        for match in q.all():
            deps = svc.prepare_match_scrape_dependencies(match.id)
            if deps.get("status") == "TEAM_MAPPING_REQUIRED":
                missing_by_side: dict[str, list[str]] = defaultdict(list)
                for item in deps.get("missing", []):
                    side, _, field = item.partition(".")
                    missing_by_side[side].append(field)
                for side, fields in missing_by_side.items():
                    lines.append(
                        f"{match.id} | {match.league} | {match.home_team} | {match.away_team} | "
                        f"{side} | missing {','.join(fields)}"
                    )
        return "\n".join(lines)
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit canonical team identity mapping")
    parser.add_argument("--national-teams", action="store_true")
    args = parser.parse_args()
    init_db()
    print(build_audit(national_teams=args.national_teams))


if __name__ == "__main__":
    main()

