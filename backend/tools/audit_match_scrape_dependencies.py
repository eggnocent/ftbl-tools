"""Audit whether matches have verified provider IDs needed for scraping."""

from __future__ import annotations

import argparse

from backend.models.database import Match, SessionLocal, TeamProviderId, init_db
from backend.services.team_identity_service import VERIFIED_STATUSES
from backend.tools.backfill_team_identity_from_espn_matches import is_international_match


def _provider_statuses(db) -> dict[int, dict[str, set[str]]]:
    out: dict[int, dict[str, set[str]]] = {}
    for row in db.query(TeamProviderId).all():
        out.setdefault(row.canonical_team_id, {}).setdefault(row.provider, set()).add(row.status)
    return out


def build_audit(international_only: bool = False, sample_limit: int = 50) -> str:
    db = SessionLocal()
    try:
        provider_status = _provider_statuses(db)
        matches = db.query(Match).all()
        if international_only:
            matches = [m for m in matches if is_international_match(m)]

        ready = 0
        required = 0
        missing_espn_canonical = 0
        missing_fotmob = 0
        missing_whoscored = 0
        candidate_rejected = 0
        samples: list[str] = []

        for match in matches:
            missing: list[str] = []
            for side in ("home", "away"):
                cid = getattr(match, f"{side}_canonical_team_id")
                if not cid:
                    missing.append(f"{side}.canonical_team_id")
                    missing_espn_canonical += 1
                    continue
                by_provider = provider_status.get(cid, {})
                for provider in ("espn", "fotmob", "whoscored"):
                    statuses = by_provider.get(provider, set())
                    if not (statuses & VERIFIED_STATUSES):
                        missing.append(f"{side}.{provider}_team_id")
                        if "CANDIDATE" in statuses:
                            candidate_rejected += 1
                        if provider == "fotmob":
                            missing_fotmob += 1
                        elif provider == "whoscored":
                            missing_whoscored += 1
                        elif provider == "espn":
                            missing_espn_canonical += 1
            if missing:
                required += 1
                if len(samples) < sample_limit:
                    samples.append(
                        f"{match.id} | {match.league} | {match.home_team} | {match.away_team} | "
                        f"{','.join(missing)}"
                    )
            else:
                ready += 1

        lines = [
            f"international matches total: {len(matches)}",
            f"READY: {ready}",
            f"TEAM_MAPPING_REQUIRED: {required}",
            f"missing ESPN canonical: {missing_espn_canonical}",
            f"missing FotMob provider: {missing_fotmob}",
            f"missing WhoScored provider: {missing_whoscored}",
            f"candidate-only rejected: {candidate_rejected}",
            "",
            "sample not ready:",
            "match_id | league | home | away | missing",
        ]
        lines.extend(samples)
        return "\n".join(lines)
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit match scrape dependency readiness")
    parser.add_argument("--international-only", action="store_true")
    parser.add_argument("--sample-limit", type=int, default=50)
    args = parser.parse_args()
    init_db()
    print(build_audit(args.international_only, args.sample_limit))


if __name__ == "__main__":
    main()

