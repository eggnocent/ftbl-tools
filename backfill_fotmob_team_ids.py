"""Backfill `fotmob_team_id` (TeamProviderId) untuk tim di fixture mendatang.

Kenapa perlu: match-detail (lineup/H2H/form/player stats) 100% FotMob untuk SEMUA
tier sejak fallback Sofascore dicabut (commit 2d03d60). Tanpa `fotmob_team_id`
kedua sisi, `/scrape/match/{id}/all` tak bisa discovery match → job FAILED.
Auto-heal per-match sudah ada, tapi backfill memindahkan biaya resolve (~5-10s)
dari tiap klik ke sekali di muka, DAN menyingkap tim yang tak ter-resolve lebih awal.

Desain:
- Fase 1 (PARALEL, tanpa DB): `resolve_fotmob_team_ids_via_fixture` — deterministik,
  divalidasi lawan + tanggal (bukan tebak nama). Thread aman: murni HTTP.
- Fase 2 (SEKUENSIAL, DB): persist lewat `_autoresolve_fotmob_team_mapping` dengan
  `pair` di-inject → logika relink-orphan / skip-konflik TIDAK diduplikasi.

Jalankan: venv/bin/python -u backfill_fotmob_team_ids.py [--days 30] [--workers 5] [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

from backend.models.database import Match, SessionLocal, TeamProviderId  # noqa: E402
from backend.scraper.espn import TIER_A_LEAGUES, TIER_B_LEAGUES, TIER_C_LEAGUES  # noqa: E402
from backend.scraper.fotmob_match import resolve_fotmob_team_ids_via_fixture  # noqa: E402
from backend.services.scrape_planner_service import ScrapePlannerService  # noqa: E402


def _tier(league: str) -> str:
    if league in TIER_A_LEAGUES:
        return "A"
    if league in TIER_B_LEAGUES:
        return "B"
    if league in TIER_C_LEAGUES:
        return "C"
    return "cup/NT"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30, help="jendela fixture ke depan")
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--dry-run", action="store_true", help="resolve saja, tanpa tulis DB")
    args = ap.parse_args()

    db = SessionLocal()
    now = datetime.now()
    planner = ScrapePlannerService(db)

    matches = (
        db.query(Match)
        .filter(Match.match_date >= now, Match.match_date <= now + timedelta(days=args.days))
        .order_by(Match.match_date)
        .all()
    )
    mapped = {r.canonical_team_id for r in db.query(TeamProviderId.canonical_team_id)
              .filter(TeamProviderId.provider == "fotmob").all()}
    from backend.models.database import MatchProviderId
    has_match_id = {str(r.match_id) for r in db.query(MatchProviderId.match_id)
                    .filter(MatchProviderId.provider == "fotmob").all()}
    # Match yang kurang fotmob team-id ATAU fotmob match-id — jalur fixture-pair
    # menghasilkan KEDUANYA sekali jalan (payload matchSuggest memuat id match).
    todo = [
        m for m in matches
        if (m.home_canonical_team_id and m.home_canonical_team_id not in mapped)
        or (m.away_canonical_team_id and m.away_canonical_team_id not in mapped)
        or str(m.id) not in has_match_id
    ]
    print(f"Fixture {args.days} hari ke depan: {len(matches)} | butuh mapping: {len(todo)}")
    print(f"  per tier: {dict(Counter(_tier(m.league) for m in todo))}\n")
    if not todo:
        db.close()
        return

    # ── Fase 1: resolve PARALEL (HTTP saja) ──────────────────────────────────
    payload = [(m.id, m.home_team, m.away_team, m.match_date, m.league) for m in todo]
    db.close()
    pairs: dict[int, dict] = {}
    misses: list[tuple] = []
    done = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {
            ex.submit(resolve_fotmob_team_ids_via_fixture, h, a, d): (mid, h, a, lg)
            for (mid, h, a, d, lg) in payload
        }
        for fut in as_completed(futs):
            mid, h, a, lg = futs[fut]
            done += 1
            try:
                res = fut.result()
            except Exception:
                res = None
            if res:
                pairs[mid] = res
            else:
                misses.append((mid, h, a, lg))
            if done % 25 == 0:
                print(f"  resolve {done}/{len(payload)}...", flush=True)
    print(f"\nFase 1 selesai: resolved {len(pairs)}/{len(payload)}, miss {len(misses)}")

    if args.dry_run:
        print("(dry-run — tak menulis DB)")
        _report_misses(misses)
        return

    # ── Fase 2: persist SEKUENSIAL lewat fungsi produksi ─────────────────────
    from backend.api.routes import _autoresolve_fotmob_team_mapping

    db = SessionLocal()
    changed = 0
    for mid, res in pairs.items():
        try:
            if _autoresolve_fotmob_team_mapping(db, mid, pair=res):
                changed += 1
        except Exception as e:
            print(f"  persist gagal match {mid}: {e}")
    print(f"Fase 2 selesai: {changed} match dapat mapping baru")

    # ── Verifikasi: berapa plan yang kini READY ──────────────────────────────
    planner = ScrapePlannerService(db)
    ready = sum(1 for m in db.query(Match).filter(
        Match.match_date >= now, Match.match_date <= now + timedelta(days=args.days)
    ).all() if planner.build_match_all_data_plan(m.id).get("status") == "READY")
    print(f"\nPlan READY dalam {args.days} hari: {ready}/{len(matches)}")
    db.close()
    _report_misses(misses)


def _report_misses(misses: list[tuple]) -> None:
    if not misses:
        print("\nTak ada miss — semua ter-resolve.")
        return
    print(f"\n=== {len(misses)} match TAK ter-resolve (butuh review manual) ===")
    for mid, h, a, lg in misses[:40]:
        print(f"  match {mid:6d} [{_tier(lg)}] {h} vs {a}  ({lg})")
    if len(misses) > 40:
        print(f"  ... dan {len(misses) - 40} lagi")


if __name__ == "__main__":
    main()
