"""
Fase 1 (kalibrasi Player Module v3) — backfill terarah skuad FotMob.

Baca backfill_priority dari pm_corpus.json (tim yang membuka match one-side-covered
terbanyak), resolve ID via fotmob._find_team_id, scrape via scrape_and_save_team
(infra existing, upsert by (player_id, league, season, source='fotmob')).

Setelah selesai → jalankan ulang pm_corpus.py untuk korpus yang lebih besar.

Run: PYTHONPATH=. venv/bin/python -u pm_backfill_squads.py [--min-unlock N] [--delay S]
"""
import argparse
import json
import logging
import time

logging.disable(logging.INFO)

from backend.models.database import SessionLocal, PlayerStats
from backend.scraper.fotmob import _find_team_id
from backend.scraper.fotmob_player import scrape_and_save_team


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-unlock", type=int, default=1)
    ap.add_argument("--delay", type=float, default=1.5)
    args = ap.parse_args()

    corpus = json.load(open("pm_corpus.json"))
    targets = [b for b in corpus["backfill_priority"]
               if b["matches_unlocked"] >= args.min_unlock]
    print(f"Target: {len(targets)} tim (min_unlock={args.min_unlock})")

    db = SessionLocal()
    try:
        covered = {r[0] for r in db.query(PlayerStats.team_name)
                   .filter(PlayerStats.source == "fotmob").distinct()}
        ok = fail = skip = 0
        for i, b in enumerate(targets, 1):
            team = b["team"]
            if team in covered:
                skip += 1
                continue
            tid = _find_team_id(team)
            if not tid:
                print(f"[{i}/{len(targets)}] ✗ {team}: FotMob ID tak ditemukan")
                fail += 1
                continue
            try:
                n = scrape_and_save_team(tid, db, delay=args.delay)
                print(f"[{i}/{len(targets)}] ✓ {team} (id={tid}): {n} pemain "
                      f"(unlock {b['matches_unlocked']} match)")
                ok += 1 if n else 0
                fail += 0 if n else 1
            except Exception as e:
                print(f"[{i}/{len(targets)}] ✗ {team}: {e}")
                fail += 1
                db.rollback()   # session poisoned oleh IntegrityError → wajib reset
            time.sleep(2.0)   # jeda antar-tim di atas jeda antar-pemain
        print(f"\nSelesai: ok={ok} fail={fail} skip={skip}")
        print("→ jalankan ulang: PYTHONPATH=. venv/bin/python -u pm_corpus.py")
    finally:
        db.close()


if __name__ == "__main__":
    main()
