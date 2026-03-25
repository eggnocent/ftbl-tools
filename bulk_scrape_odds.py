#!/usr/bin/env python3
"""
Bulk scrape Sofascore odds untuk match yang belum punya odds.
Usage: venv/bin/python bulk_scrape_odds.py [--limit 100] [--delay 5]
"""
import sys
import asyncio
import argparse
import time

# ── Parse args ────────────────────────────────────────────────────────────────
parser = argparse.ArgumentParser()
parser.add_argument("--limit",  type=int, default=100, help="Jumlah match (default 100)")
parser.add_argument("--delay",  type=float, default=5.0, help="Jeda antar match detik (default 5)")
parser.add_argument("--all",    action="store_true", help="Scrape semua (abaikan --limit)")
args = parser.parse_args()

import os; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from backend.models.database import SessionLocal, Match, MatchLineup, MatchOdds
from backend.scraper.sofascore_odds import scrape_sofascore_odds
from backend.services.odds_service import save_odds_from_markets, detect_value_bets

def get_targets(db, limit):
    subq = db.query(MatchOdds.match_id).filter(MatchOdds.source == "sofascore").distinct()
    rows = (
        db.query(Match.id, Match.home_team, Match.away_team, Match.match_date, MatchLineup.sofascore_event_id)
        .join(MatchLineup, Match.id == MatchLineup.match_id)
        .filter(MatchLineup.sofascore_event_id.isnot(None))
        .filter(Match.id.notin_(subq))
        .order_by(Match.match_date.desc())
        .limit(limit)
        .all()
    )
    return rows


def main():
    limit = 99999 if args.all else args.limit
    db = SessionLocal()
    targets = get_targets(db, limit)
    db.close()

    print(f"Target: {len(targets)} match  |  delay={args.delay}s\n")

    ok = 0
    failed = 0

    for i, row in enumerate(targets, 1):
        match_id   = row.id
        event_id   = row.sofascore_event_id
        label      = f"{row.home_team} vs {row.away_team}"
        print(f"[{i:3d}/{len(targets)}] {label[:45]:45s} event={event_id}  ...", end=" ", flush=True)

        try:
            markets = scrape_sofascore_odds(event_id)
            if not markets:
                print("⚠ 0 markets")
                failed += 1
            else:
                db2 = SessionLocal()
                try:
                    saved = save_odds_from_markets(match_id, markets, db2)
                    totals = [m for m in markets if m["market"] == "totals" and m.get("over_under_line") == 2.5]
                    ou_str = f"O/U2.5={totals[0]['home_odds']:.2f}/{totals[0]['away_odds']:.2f}" if totals else "no O/U"
                    print(f"✓ {saved} markets  {ou_str}")
                    ok += 1
                finally:
                    db2.close()
        except Exception as e:
            print(f"✗ {e}")
            failed += 1

        if i < len(targets):
            time.sleep(args.delay)

    print(f"\n{'='*60}")
    print(f"Done: {ok} OK, {failed} failed  (total {len(targets)})")


if __name__ == "__main__":
    main()
