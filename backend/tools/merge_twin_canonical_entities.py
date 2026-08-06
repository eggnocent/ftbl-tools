"""Gabungkan entitas kanonik KEMBAR — satu klub yang terdaftar dua kali.

Sistem identitas memuat pasangan seperti `Arsenal`(England, 3 provider, 99 laga)
dan `Arsenal`(Europe, 0 provider, 0 laga): klub yang SAMA, terdaftar ulang saat
kompetisi kontinental di-scrape sehingga `country` terisi label konfederasi.
Duplikat itu membuat satu nama menunjuk >1 entitas, dan ambiguitas itulah yang
membuat resolusi berbasis identitas tak bisa diandalkan.

KRITERIA — KOLOM `country`, BUKAN KEMIRIPAN NAMA
------------------------------------------------
Nama mirip sudah dua kali menipu di repo ini (`Guinea` vs `Guinea-Bissau`,
`Barcelona SC` vs `FC Barcelona`), jadi nama saja TIDAK dipakai. Sebuah klaster
hanya layak bila:

  1. nama kanoniknya IDENTIK setelah `normalize_team_name` (tanpa membuang
     suffiks — normalizer agresif pernah menyatukan `Andorra` timnas dengan
     `FC Andorra` klub), DAN
  2. `is_national_team` sama — mencegah timnas tergabung dengan klub, DAN
  3. paling banyak SATU negara RIIL di antara anggotanya. Label konfederasi
     (`Europe`, `International`) dan `None` bukan negara.

Syarat (3) yang melakukan pekerjaan berat. Ia menolak klub berbeda yang senama:
`Al Ahli` Saudi vs Qatar, `Alianza FC` Kolombia vs El Salvador, `Libertad`
Ekuador vs Paraguay, `Nacional` Portugal/Uruguay/Paraguay, `River Plate`
Argentina vs Uruguay, `Athletic Club` Spanyol vs Brasil.

CATATAN JUJUR: ia juga menolak beberapa kembar SUNGGUHAN karena satu sisinya
ber-`country` salah — sekumpulan entitas ber-label `Belgium` yang sebenarnya
klub Brasil (`Avaí`, `Ceará`, `Criciúma`, `Ferroviária`). Menolak yang benar
lebih murah daripada menggabungkan dua klub, jadi itu dibiarkan; label negara
yang salah adalah perbaikan terpisah.

Pemakaian (dari root repo):
    venv/bin/python -m backend.tools.merge_twin_canonical_entities            # dry-run
    venv/bin/python -m backend.tools.merge_twin_canonical_entities --apply
"""
from __future__ import annotations

import argparse
from collections import defaultdict

from backend.models.database import (SessionLocal, Match, TeamStats, TeamCanonical,
                                     TeamProviderId, init_db)
from backend.services.team_identity_merge import merge_canonical_entities
from backend.services.team_identity_service import normalize_team_name

# Nilai `country` yang BUKAN negara. Diturunkan dari data (`teams_canonical`
# hanya memuat None, "International", dan "Europe" sebagai label non-negara),
# bukan ditebak.
PLACEHOLDER_COUNTRIES = {None, "", "International", "Europe"}


def _usage(db) -> dict[int, int]:
    """Berapa banyak baris produksi yang menunjuk tiap identitas."""
    use: dict[int, int] = defaultdict(int)
    for col in (Match.home_canonical_team_id, Match.away_canonical_team_id,
                TeamStats.canonical_team_id):
        for (i,) in db.query(col).filter(col.isnot(None)).all():
            use[int(i)] += 1
    return use


def _clusters(db) -> dict[tuple[str, bool], list[TeamCanonical]]:
    g: dict[tuple[str, bool], list[TeamCanonical]] = defaultdict(list)
    for t in db.query(TeamCanonical).filter(TeamCanonical.status != "MERGED").all():
        key = normalize_team_name(t.canonical_name or "")
        if key:
            g[(key, bool(t.is_national_team))].append(t)
    return {k: v for k, v in g.items() if len(v) > 1}


def run(apply: bool = False) -> dict:
    init_db()
    db = SessionLocal()
    stat = {"clusters": 0, "eligible": 0, "rejected": 0,
            "merged": 0, "refs": 0, "aliases": 0, "providers": 0}
    rejected = []
    try:
        pv: dict[int, int] = defaultdict(int)
        for (i,) in db.query(TeamProviderId.canonical_team_id).all():
            pv[int(i)] += 1
        use = _usage(db)

        for (name, is_nt), members in sorted(_clusters(db).items()):
            stat["clusters"] += 1
            real = {m.country for m in members if m.country not in PLACEHOLDER_COUNTRIES}
            if len(real) > 1:
                stat["rejected"] += 1
                rejected.append((name, sorted((m.id, m.country) for m in members)))
                continue
            stat["eligible"] += 1
            # Pemenang = provider-mapping terbanyak, lalu pemakaian, lalu id
            # terkecil — memperluas aturan `best_canonical_id_for_name` dengan
            # pemakaian, karena di sini banyak kandidat sama-sama 0 provider.
            survivor = max(members, key=lambda m: (pv.get(m.id, 0), use.get(m.id, 0), -m.id))
            for loser in sorted((m for m in members if m.id != survivor.id), key=lambda m: m.id):
                stat["merged"] += 1
                print(f"  {name[:30]:<31}{loser.id}:{str(loser.country)[:14]:<16}"
                      f"→ {survivor.id}:{survivor.country} "
                      f"({pv.get(survivor.id,0)}pv, {use.get(survivor.id,0)} ref)")
                if not apply:
                    continue
                res = merge_canonical_entities(db, survivor.id, loser.id)
                for k in ("aliases", "providers", "refs"):
                    stat[k] += res[k]
        if apply:
            db.commit()

        print(f"\nklaster nama-identik : {stat['clusters']}")
        print(f"  layak (≤1 negara riil) : {stat['eligible']}")
        print(f"  DITOLAK (negara beda)  : {stat['rejected']}")
        print(f"  entitas digabung       : {stat['merged']}")
        print(f"  referensi dipindah     : {stat['refs']}  | alias disalin: {stat['aliases']}"
              f"  | provider dipindah: {stat['providers']}")
        if rejected:
            print("\n  DITOLAK — klub berbeda yang kebetulan senama:")
            for n, v in rejected:
                print(f"    {n:<26}{v}")
        print(f"\n{'DITERAPKAN.' if apply else 'DRY-RUN (default). Tambahkan --apply untuk menulis.'}")
        return stat
    finally:
        db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="tulis ke DB (default: dry-run)")
    run(apply=p.parse_args().apply)
