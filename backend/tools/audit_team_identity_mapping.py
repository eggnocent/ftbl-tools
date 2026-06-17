"""Audit canonical team identity mapping coverage."""

from __future__ import annotations

import argparse
from backend.models.database import SessionLocal, TeamCanonical, TeamProviderId, init_db
from backend.services.team_identity_service import VERIFIED_STATUSES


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
        lines.append(f"canonical national teams: {nat_total}")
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
            label = {"espn": "ESPN", "fotmob": "FotMob", "whoscored": "WhoScored"}[provider]
            lines.append(f"mapped {label}: {len(provider_ids)}")
        all_three = mapped["espn"] & mapped["fotmob"] & mapped["whoscored"]
        lines.append(f"mapped all three: {len(all_three)}")

        lines.append("")
        lines.append("top missing FotMob:")
        lines.append("canonical_team_id | canonical_name | espn_id | whoscored_id | reason")
        missing_fotmob = set(nat_ids) - mapped["fotmob"]
        ranked_missing = sorted(
            db.query(TeamCanonical).filter(TeamCanonical.id.in_(missing_fotmob or {-1})).all(),
            key=lambda t: (
                t.id not in mapped["espn"],
                t.id not in mapped["whoscored"],
                t.canonical_name,
            ),
        )[:50]
        for team in ranked_missing:
            espn = db.query(TeamProviderId).filter(
                TeamProviderId.canonical_team_id == team.id,
                TeamProviderId.provider == "espn",
                TeamProviderId.status.in_(VERIFIED_STATUSES),
            ).first()
            ws = db.query(TeamProviderId).filter(
                TeamProviderId.canonical_team_id == team.id,
                TeamProviderId.provider == "whoscored",
                TeamProviderId.status.in_(VERIFIED_STATUSES),
            ).first()
            reason = []
            if not espn:
                reason.append("missing_espn")
            if not ws:
                reason.append("missing_whoscored")
            lines.append(
                f"{team.id} | {team.canonical_name} | "
                f"{espn.provider_team_id if espn else ''} | "
                f"{ws.provider_team_id if ws else ''} | "
                f"{','.join(reason) or 'missing_fotmob'}"
            )

        lines.append("")
        lines.append("ambiguous FotMob candidates:")
        lines.append("fotmob_team_id | fotmob_team_name | candidate canonical ids | reason")
        candidate_rows = db.query(TeamProviderId).filter(
            TeamProviderId.provider == "fotmob",
            TeamProviderId.status == "CANDIDATE",
        ).all()
        for row in candidate_rows:
            reason = row.source or "candidate"
            lines.append(
                f"{row.provider_team_id} | {row.provider_team_name} | "
                f"{row.canonical_team_id} | {reason}"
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
