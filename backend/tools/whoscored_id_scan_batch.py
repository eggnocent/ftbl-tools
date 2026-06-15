"""Batch CLI for WhoScored ID-only discovery scanner."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.models.database import SessionLocal, init_db
from backend.services.whoscored_id_scanner import LeagueScanSeed, WhoscoredIdScanner


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch WhoScored ID-only scanner")
    parser.add_argument("--config", required=True)
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args()

    payload = json.loads(Path(args.config).read_text(encoding="utf-8"))
    leagues = payload.get("leagues", payload if isinstance(payload, list) else [])
    init_db()
    scanner = WhoscoredIdScanner(headless=not args.headed)
    session = SessionLocal()
    results = []
    try:
        for item in leagues:
            seed = LeagueScanSeed(
                league_key_internal=item["league_key_internal"],
                country=item.get("country"),
                competition_name=item.get("competition_name"),
                season=item.get("season"),
                seed_url=item.get("seed_url"),
                scan_teams=item.get("scan_teams", True),
                scan_matches=item.get("scan_matches", True),
                scan_stages=item.get("scan_stages", True),
                expected_teams=item.get("expected_teams"),
            )
            try:
                result = scanner.scan_league(session, seed)
                results.append(result.__dict__)
            except Exception as exc:
                results.append({"league_key_internal": seed.league_key_internal, "ok": False, "error": str(exc)})
        print(json.dumps({"results": results}, ensure_ascii=False, indent=2, default=str))
    finally:
        session.close()


if __name__ == "__main__":
    main()
