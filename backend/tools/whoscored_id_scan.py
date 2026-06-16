"""CLI for WhoScored ID-only discovery scanner."""

from __future__ import annotations

import argparse
import json

from backend.models.database import SessionLocal, init_db
from backend.services.whoscored_id_scanner import LeagueScanSeed, WhoscoredIdScanner


def main() -> None:
    parser = argparse.ArgumentParser(description="WhoScored ID-only scanner")
    parser.add_argument("--league", required=True, dest="league_key_internal")
    parser.add_argument("--country")
    parser.add_argument("--competition-name")
    parser.add_argument("--season")
    parser.add_argument("--seed-url", required=True)
    parser.add_argument("--expected-teams", type=int)
    parser.add_argument("--expected-matches", type=int)
    parser.add_argument("--expected-matches-mode", choices=["fixed", "dynamic", "unknown"])
    parser.add_argument("--scan-teams", action="store_true")
    parser.add_argument("--scan-matches", action="store_true")
    parser.add_argument("--scan-stages", action="store_true")
    parser.add_argument("--no-scan-teams", action="store_true")
    parser.add_argument("--no-scan-matches", action="store_true")
    parser.add_argument("--no-scan-stages", action="store_true")
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args()

    init_db()
    seed = LeagueScanSeed(
        league_key_internal=args.league_key_internal,
        country=args.country,
        competition_name=args.competition_name,
        season=args.season,
        seed_url=args.seed_url,
        scan_teams=False if args.no_scan_teams else True,
        scan_matches=False if args.no_scan_matches else True,
        scan_stages=False if args.no_scan_stages else True,
        expected_teams=args.expected_teams,
        expected_matches=args.expected_matches,
        expected_matches_mode=args.expected_matches_mode,
    )
    session = SessionLocal()
    try:
        result = WhoscoredIdScanner(headless=not args.headed).scan_league(session, seed)
        print(json.dumps(result.__dict__, ensure_ascii=False, indent=2, default=str))
    finally:
        session.close()


if __name__ == "__main__":
    main()
