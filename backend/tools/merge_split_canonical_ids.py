"""Satukan `canonical_team_id` yang terbelah — sisa normalisasi nama 2026-08-05.

Saat `merge_split_team_names.py` menyatukan NAMA di `matches` (mis. `FC Barcelona`
→ `Barcelona`), baris yang di-rename tetap membawa `canonical_team_id` LAMA
sementara baris yang sudah bernama baru membawa id lain. Hasilnya satu
(liga, nama) mengangkut DUA identitas — terukur **64 pasangan, 100% sisa merge
itu, nol pre-existing**. Selama itu ada, resolusi berbasis id ambigu tepat di
liga papan atas (`Barcelona`, `Napoli`, `Wolverhampton Wanderers`).

PASANGAN DITURUNKAN, TIDAK DIKETIK ULANG
----------------------------------------
Kandidat diambil MEKANIS dari `merge_split_team_names.VERIFIED_PAIRS`: sebuah
pasangan hanya layak bila kedua entitasnya bernama persis (nama LAMA, nama BARU)
dari merge yang sudah diverifikasi. Merge itu sudah membuktikan kedua nama milik
SATU klub, jadi kedua entitasnya pasti kembar — tak ada penilaian baru yang
perlu dibuat di sini. 59 dari 64 lolos.

LIMA SISANYA SENGAJA TIDAK DISENTUH, dan dua di antaranya BUKAN kembar:
  La Liga/`Barcelona`        → 420 `Barcelona SC` (EKUADOR) + 2430 `FC Barcelona`
  Uruguayan Primera/`Liverpool` → 920 `Liverpool FC` (INGGRIS) + 2374 `Liverpool UY`
Itu mis-assignment `canonical_team_id` di `matches` yang PRE-EXISTING (id 420
juga dipakai 29 laga Champions League, id 920 di 59 laga Premier League) —
menyatukannya akan menggabungkan dua klub berbeda. Tiga sisanya (Burgos, Aris,
Henan) kembar tapi namanya di luar pola merge; masuk `EXTRA_PAIRS` sesudah
diperiksa satu per satu.

Mengikuti konvensi merge yang SUDAH ada di DB (4 baris `status='MERGED'`):
alias milik yang kalah DISALIN ke pemenang (bukan dipindah — `_alias_team_rows`
menyaring entitas MERGED, jadi alias yang tertinggal di sana tak lagi terbaca),
referensi di-repoint, lalu yang kalah ditandai `MERGED`.

Pemakaian (dari root repo):
    venv/bin/python -m backend.tools.merge_split_canonical_ids            # dry-run
    venv/bin/python -m backend.tools.merge_split_canonical_ids --apply
"""
from __future__ import annotations

import argparse
from collections import defaultdict

from sqlalchemy import text

from backend.models.database import (SessionLocal, Match, TeamStats, TeamCanonical,
                                     TeamAliasCanonical, TeamProviderId, init_db)
from backend.services.team_identity_service import normalize_team_name
from backend.tools.merge_split_team_names import VERIFIED_PAIRS

# Pasangan kembar yang TERBUKTI tapi namanya di luar pola (nama lama, nama baru).
# Diperiksa satu per satu 2026-08-06.
EXTRA_PAIRS: list[tuple[str, str]] = [
    ("La Liga 2", "Burgos"),                   # Burgos CF ≡ Burgos Club de Fútbol
    ("Super League", "Aris"),                  # Aris Thessaloniki FC ≡ Aris
    ("Chinese Super League", "Henan"),         # Henan FC ≡ Henan Songshan Longmen
]

# Tabel yang menunjuk identitas dan HARUS ikut dipindah.
#
# `team_stat_snapshots` SENGAJA tidak ada di sini: tabel itu APPEND-ONLY dan
# ditegakkan trigger DB (`UPDATE` → "team_stat_snapshots is append-only").
# Itu benar dan bukan penghalang — snapshot merekam apa yang berlaku SAAT
# ditulis, jadi menulis ulang identitasnya justru memalsukan rekaman. 25 baris
# di sana tetap menunjuk entitas yang kini MERGED; pembacanya harus mengikuti
# rantai merge, bukan mengandalkan snapshot ikut berubah.
_REF_TABLES = ("matches.home_canonical_team_id", "matches.away_canonical_team_id",
               "team_stats.canonical_team_id")


def _split_pairs(db) -> dict[tuple[str, str], set[int]]:
    d: dict[tuple[str, str], set[int]] = defaultdict(set)
    for lg, t, cid in db.query(Match.league, Match.home_team, Match.home_canonical_team_id).filter(
            Match.home_canonical_team_id.isnot(None)).all():
        d[(lg, t)].add(int(cid))
    for lg, t, cid in db.query(Match.league, Match.away_team, Match.away_canonical_team_id).filter(
            Match.away_canonical_team_id.isnot(None)).all():
        d[(lg, t)].add(int(cid))
    return {k: v for k, v in d.items() if len(v) > 1}


def _eligible(db, key, ids, names) -> bool:
    """Kedua entitas harus persis pasangan (nama lama, nama baru) dari merge."""
    lg, new = key
    if key in {(l, n) for l, n in EXTRA_PAIRS}:
        return True
    old = {(l, n): o for l, o, n, _ in VERIFIED_PAIRS}.get(key)
    if not old:
        return False
    return {normalize_team_name(names.get(i) or "") for i in ids} == \
           {normalize_team_name(old), normalize_team_name(new)}


def run(apply: bool = False) -> dict:
    init_db()
    db = SessionLocal()
    stat = {"pairs": 0, "merged": 0, "skipped": 0, "refs": 0, "aliases": 0, "providers": 0}
    skipped = []
    try:
        names = {t.id: t.canonical_name for t in db.query(TeamCanonical).all()}
        pv = defaultdict(int)
        for (i,) in db.query(TeamProviderId.canonical_team_id).all():
            pv[i] += 1

        for key, ids in sorted(_split_pairs(db).items()):
            stat["pairs"] += 1
            if not _eligible(db, key, ids, names):
                stat["skipped"] += 1
                skipped.append((key, sorted((i, names.get(i)) for i in ids)))
                continue
            # Pemenang = provider-mapping terbanyak, tie-break id terkecil —
            # aturan yang SAMA dengan `best_canonical_id_for_name`, bukan aturan baru.
            survivor = max(ids, key=lambda i: (pv.get(i, 0), -i))
            for loser in sorted(ids - {survivor}):
                stat["merged"] += 1
                print(f"  {key[0][:24]:<25}{key[1][:22]:<23}"
                      f"{loser}:{str(names.get(loser))[:20]:<22} → {survivor}:{names.get(survivor)}")
                if not apply:
                    continue
                # 1. Alias milik yang kalah DISALIN ke pemenang.
                have = {a.alias for a in db.query(TeamAliasCanonical).filter(
                    TeamAliasCanonical.canonical_team_id == survivor).all()}
                for a in db.query(TeamAliasCanonical).filter(
                        TeamAliasCanonical.canonical_team_id == loser).all():
                    if a.alias and a.alias not in have:
                        db.add(TeamAliasCanonical(canonical_team_id=survivor, alias=a.alias,
                                                  provider=None, source="merge_split_canonical_ids"))
                        have.add(a.alias)
                        stat["aliases"] += 1
                if names.get(loser) and names[loser] not in have:
                    db.add(TeamAliasCanonical(canonical_team_id=survivor, alias=names[loser],
                                              provider=None, source="merge_split_canonical_ids"))
                    stat["aliases"] += 1
                # 2. Provider mapping — dipindah langsung. Bentrok MUSTAHIL:
                #    `ux_team_provider_ids_provider_id` unik pada
                #    (provider, provider_team_id) secara GLOBAL, jadi satu
                #    provider-id hanya bisa dimiliki satu entitas dan pemenang
                #    tak mungkin sudah memegang milik yang kalah. Cabang
                #    penanganan bentrok sengaja TIDAK ditulis — kode yang tak
                #    bisa dieksekusi hanya menyesatkan pembaca berikutnya.
                for m in db.query(TeamProviderId).filter(
                        TeamProviderId.canonical_team_id == loser).all():
                    m.canonical_team_id = survivor
                    stat["providers"] += 1
                # 3. Referensi identitas.
                for ref in _REF_TABLES:
                    tbl, col = ref.split(".")
                    stat["refs"] += db.execute(
                        text(f"UPDATE {tbl} SET {col} = :s WHERE {col} = :l"),
                        {"s": survivor, "l": loser}).rowcount or 0
                # 4. Tandai MERGED — konvensi yang sudah dipakai 4 baris di DB.
                row = db.query(TeamCanonical).filter(TeamCanonical.id == loser).first()
                if row:
                    row.status = "MERGED"
        if apply:
            db.commit()

        print(f"\npasangan terbelah   : {stat['pairs']}")
        print(f"  digabung          : {stat['merged']}")
        print(f"  DILEWATI          : {stat['skipped']}")
        print(f"  referensi dipindah: {stat['refs']}")
        print(f"  alias disalin     : {stat['aliases']}  | provider mapping dipindah: {stat['providers']}")
        if skipped:
            print("\n  dilewati (bukan pasangan merge terverifikasi — PERIKSA MANUAL):")
            for k, v in skipped:
                print(f"    {k[0]:<26}{k[1]:<22}{v}")
        print(f"\n{'DITERAPKAN.' if apply else 'DRY-RUN (default). Tambahkan --apply untuk menulis.'}")
        return stat
    finally:
        db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="tulis ke DB (default: dry-run)")
    run(apply=p.parse_args().apply)
