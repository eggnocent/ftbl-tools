"""Smoke test FotMob match identity discovery without scraping lineups."""

from __future__ import annotations

import argparse

from backend.models.database import Match, SessionLocal, init_db
from backend.services.match_identity_service import MatchIdentityService
from backend.services.team_identity_service import TeamIdentityService
from backend.tools.backfill_team_identity_from_espn_matches import is_international_match


def run_smoke(
    *,
    international_only: bool = False,
    limit: int = 20,
    dry_run: bool = True,
) -> dict:
    init_db()
    db = SessionLocal()
    try:
        match_identity = MatchIdentityService(db)
        team_identity = TeamIdentityService(db)
        matches = db.query(Match).order_by(Match.match_date.asc(), Match.id.asc()).all()
        if international_only:
            matches = [match for match in matches if is_international_match(match)]

        rows = []
        scanned = auto = candidate = rejected = missing = team_missing = 0
        for match in matches:
            if scanned >= limit:
                break
            deps = match_identity.prepare_fotmob_match_dependencies(match.id)
            if deps.get("status") != "READY":
                team_missing += 1
                continue
            scanned += 1
            best = match_identity.best_fotmob_match_candidate(match.id)
            if not best:
                missing += 1
                rows.append({
                    "match_id": str(match.id),
                    "home": match.home_team,
                    "away": match.away_team,
                    "status": "MISSING",
                    "reason": "NO_CANDIDATE",
                })
                continue
            status = best.get("status")
            auto += 1 if status == "AUTO_VERIFIED" else 0
            candidate += 1 if status == "CANDIDATE" else 0
            rejected += 1 if status == "REJECTED" else 0
            rows.append({
                "match_id": str(match.id),
                "league": match.league,
                "kickoff": match.match_date.isoformat() if match.match_date else None,
                "home": match.home_team,
                "away": match.away_team,
                "provider_match_id": best.get("provider_match_id"),
                "confidence": best.get("confidence"),
                "status": status,
                "reason": best.get("reason"),
                "dry_run": dry_run,
            })

        if dry_run:
            db.rollback()
        return {
            "scanned": scanned,
            "team_mapping_required_skipped": team_missing,
            "auto_verified": auto,
            "candidate": candidate,
            "rejected": rejected,
            "missing": missing,
            "rows": rows,
        }
    finally:
        db.close()


def _print_report(data: dict) -> None:
    print("Smoke FotMob match identity:")
    print(f"- scanned: {data['scanned']}")
    print(f"- team_mapping_required_skipped: {data['team_mapping_required_skipped']}")
    print(f"- AUTO_VERIFIED candidates: {data['auto_verified']}")
    print(f"- CANDIDATE: {data['candidate']}")
    print(f"- REJECTED: {data['rejected']}")
    print(f"- missing: {data['missing']}")
    print("")
    print("match_id | league | kickoff | home | away | provider_match_id | confidence | status | reason")
    for row in data["rows"]:
        print(
            f"{row.get('match_id')} | {row.get('league')} | {row.get('kickoff')} | "
            f"{row.get('home')} | {row.get('away')} | {row.get('provider_match_id')} | "
            f"{row.get('confidence')} | {row.get('status')} | {row.get('reason')}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke test FotMob match identity discovery")
    parser.add_argument("--international-only", action="store_true")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    _print_report(run_smoke(
        international_only=args.international_only,
        limit=args.limit,
        dry_run=args.dry_run,
    ))


if __name__ == "__main__":
    main()
