"""CLI for WhoScored international/national-team ID-only discovery."""

from __future__ import annotations

import argparse
import json

from backend.models.database import SessionLocal, init_db
from backend.services.whoscored_id_scanner import (
    LeagueScanSeed,
    WhoscoredInternationalIdScanner,
    normalize_international_seed,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="WhoScored international ID-only scanner")
    parser.add_argument("--competition-key", required=True, dest="competition_key_internal")
    parser.add_argument("--competition-name")
    parser.add_argument(
        "--competition-type",
        choices=["international", "qualifier", "cup"],
        default="international",
    )
    parser.add_argument("--season")
    parser.add_argument("--seed-url", required=True)
    parser.add_argument("--confederation")
    parser.add_argument("--scan-teams", action="store_true")
    parser.add_argument("--scan-matches", action="store_true")
    parser.add_argument("--scan-stages", action="store_true")
    parser.add_argument("--no-scan-teams", action="store_true")
    parser.add_argument("--no-scan-matches", action="store_true")
    parser.add_argument("--no-scan-stages", action="store_true")
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args()

    init_db()
    seed = normalize_international_seed(LeagueScanSeed(
        league_key_internal=args.competition_key_internal,
        country="International",
        competition_name=args.competition_name,
        season=args.season,
        seed_url=args.seed_url,
        scan_teams=False if args.no_scan_teams else True,
        scan_matches=False if args.no_scan_matches else True,
        scan_stages=False if args.no_scan_stages else True,
        expected_matches_mode="dynamic",
        competition_type=args.competition_type,
        season_completeness="UNKNOWN_OR_DYNAMIC",
        is_national_team=True,
        confederation=args.confederation,
    ))
    session = SessionLocal()
    try:
        result = WhoscoredInternationalIdScanner(headless=not args.headed).scan_competition(session, seed)
        print(json.dumps(result.__dict__, ensure_ascii=False, indent=2, default=str))
    finally:
        session.close()


if __name__ == "__main__":
    main()
