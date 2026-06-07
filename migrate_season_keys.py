"""
One-time migration: normalisasi TeamStats.season → canonical season key.

KENAPA: sebelum ini, season string berantakan (4 format: "2025-2026",
"Ligue 1 25/26", "2026", None). Setelah upsert TeamStats di-key by
(team, league, season), read path butuh season string yang konsisten +
sortable agar "latest season" benar dan backtest bisa filter musim.

APA: untuk setiap baris TeamStats domestik (BUKAN NT), set
season = canonical_season(league). Baris NT (league di NT_COMPETITIONS,
atau season=="NT"/None) DIBIARKAN — pipeline NT punya sentinel sendiri.

PENTING — JALANKAN SEKALI, SEKARANG (Juni 2026). canonical_season tergantung
tanggal: kalau dijalankan setelah Juli 2026 untuk liga Eropa, dia akan
me-relabel data 25/26 jadi "2026-2027" (SALAH). Script ini sengaja TIDAK
ditaruh di init_db() justru karena alasan ini.

Usage:
    venv/bin/python migrate_season_keys.py --dry-run   # lihat rencana
    venv/bin/python migrate_season_keys.py             # eksekusi
"""
import sys
from collections import Counter

from backend.models.database import get_db, TeamStats
from backend.scraper.espn import canonical_season, NT_COMPETITIONS

_NT = set(NT_COMPETITIONS.keys())


def main(dry_run: bool) -> None:
    db = next(get_db())
    rows = db.query(TeamStats).all()

    changed: list[tuple[str, str, str, str]] = []   # (team, league, old, new)
    skipped_nt = 0

    for r in rows:
        # NT: dibiarkan (pipeline NT pakai season "NT" / None sebagai sentinel)
        if r.league in _NT or r.season == "NT":
            skipped_nt += 1
            continue
        new_season = canonical_season(r.league or "")
        if r.season != new_season:
            changed.append((r.team_name, r.league, r.season, new_season))
            if not dry_run:
                r.season = new_season

    # Ringkasan
    print(f"Total TeamStats rows      : {len(rows)}")
    print(f"NT rows (dibiarkan)       : {skipped_nt}")
    print(f"Domestik akan diubah      : {len(changed)}")
    print()
    print("Distribusi season target (domestik):")
    target_dist = Counter(c[3] for c in changed)
    # tambahkan yang sudah benar (tidak berubah)
    for r in rows:
        if r.league in _NT or r.season == "NT":
            continue
        if r.season == canonical_season(r.league or ""):
            target_dist[r.season] += 0  # ensure key exists
    for season, cnt in sorted(target_dist.items(), key=lambda x: -x[1]):
        print(f"  {season!r:<14} ← {cnt} baris diubah")

    print()
    print("Contoh perubahan (maks 20):")
    for team, league, old, new in changed[:20]:
        print(f"  [{league}] {team}: {old!r} → {new!r}")

    if dry_run:
        print("\n[DRY-RUN] Tidak ada yang ditulis. Jalankan tanpa --dry-run untuk eksekusi.")
    else:
        db.commit()
        print(f"\n✓ Committed: {len(changed)} baris dinormalisasi.")


if __name__ == "__main__":
    main(dry_run="--dry-run" in sys.argv)
