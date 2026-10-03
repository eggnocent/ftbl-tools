"""Scrape venue-split WhoScored (Overall+Home+Away) untuk liga Tier A.

Dipanggil harian (cron) sebelum matchday supaya `team_stats` punya split venue
musim berjalan SEBELUM kickoff — akar masalahnya: scrape yang hanya sesekali
membuat xG musim-kini belum ada saat prediksi prematch.
"""
from __future__ import annotations

import argparse
import logging
import sys

from backend.core.tier_a_catalog import TIER_A_LEAGUES
from backend.models.database import SessionLocal, init_db
from backend.services.tier_a_team_stats_runner import run_tier_a_team_stats

logger = logging.getLogger("ws_tier_a_venue")


def resolve_league_keys(raw: str | None) -> list[str]:
    """`--leagues a,b` → [a,b]; kosong → semua league_key Tier A (urut katalog)."""
    if raw:
        return [k.strip() for k in raw.split(",") if k.strip()]
    return [league.league_key for league in TIER_A_LEAGUES]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scrape WhoScored venue split (Tier A)")
    parser.add_argument("--leagues", default=None, help="komma; default semua Tier A")
    parser.add_argument("--persist", type=int, default=1, choices=(0, 1))
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname).1s %(message)s",
                        datefmt="%H:%M:%S", stream=sys.stdout)
    keys = resolve_league_keys(args.leagues)
    init_db()
    db = SessionLocal()
    ok, failed = [], []
    try:
        for key in keys:
            try:
                result = run_tier_a_team_stats(
                    db, key, scopes=("Overall", "Home", "Away"),
                    include_xg_venue=True, persist=bool(args.persist),
                )
                ok.append((key, int((result or {}).get("saved_teams") or 0)))
            except Exception as exc:  # noqa: BLE001
                logger.warning("[WS-VENUE] %s gagal: %r", key, exc)
                failed.append(key)
    finally:
        db.close()
    print(f"[WS-VENUE] selesai: ok={len(ok)} gagal={len(failed)} failed={failed}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
