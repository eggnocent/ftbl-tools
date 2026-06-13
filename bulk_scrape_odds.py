#!/usr/bin/env python3
"""
Bulk fetch odds (1xBet) untuk match yang belum punya odds.

1xBet self-resolve game_id (fuzzy team+tanggal) → TIDAK butuh sofascore_event_id
lagi (premis lama via Sofascore sudah usang). Cukup panggil fetch_and_save_odds
yang kini bersumber 1xBet (resolve + save + delete-old + commit, semua internal).

Usage: venv/bin/python bulk_scrape_odds.py [--limit 100] [--delay 5] [--all]
"""
import sys
import os
import argparse
import time

# ── Parse args ────────────────────────────────────────────────────────────────
parser = argparse.ArgumentParser()
parser.add_argument("--limit", type=int, default=100, help="Jumlah match (default 100)")
parser.add_argument("--delay", type=float, default=5.0, help="Jeda antar match detik (default 5)")
parser.add_argument("--all",   action="store_true", help="Scrape semua (abaikan --limit)")
args = parser.parse_args()

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from backend.models.database import SessionLocal, Match, MatchOdds
from backend.services.odds_service import fetch_and_save_odds


def get_targets(db, limit):
    # Match yang BELUM punya odds (sumber apa pun). 1xBet resolve sendiri → tak
    # perlu filter sofascore_event_id seperti versi lama.
    subq = db.query(MatchOdds.match_id).distinct()
    return (
        db.query(Match.id, Match.home_team, Match.away_team, Match.match_date)
        .filter(Match.id.notin_(subq))
        .order_by(Match.match_date.desc())
        .limit(limit)
        .all()
    )


def main():
    limit = 99999 if args.all else args.limit
    db = SessionLocal()
    targets = get_targets(db, limit)
    db.close()

    print(f"Target: {len(targets)} match (tanpa odds)  |  sumber=1xBet  |  delay={args.delay}s\n")

    ok = 0
    failed = 0

    for i, row in enumerate(targets, 1):
        label = f"{row.home_team} vs {row.away_team}"
        print(f"[{i:3d}/{len(targets)}] {label[:45]:45s}  ...", end=" ", flush=True)

        db2 = SessionLocal()
        try:
            saved = fetch_and_save_odds(row.id, db2)
            if saved:
                print(f"✓ {saved} markets")
                ok += 1
            else:
                print("⚠ 0 markets")
                failed += 1
        except Exception as e:
            print(f"✗ {e}")
            failed += 1
        finally:
            db2.close()

        if i < len(targets):
            time.sleep(args.delay)

    print(f"\n{'='*60}")
    print(f"Done: {ok} OK, {failed} failed  (total {len(targets)})")


if __name__ == "__main__":
    main()
