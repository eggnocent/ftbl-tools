"""Isi `team_stats.canonical_team_id` — TAHAP SATU, tanpa mengubah perilaku.

`team_stats` adalah SATU-SATUNYA tabel stats yang masih dikunci NAMA; `matches`,
`player_stats`, `team_stat_snapshots`, dan `fifa_team_rankings` sudah lama
terikat identitas. Akibatnya seluruh resolusi statistik tim berjalan lewat
pencocokan nama, dan sepanjang 2026-08-05/06 kita menambal GEJALANYA berulang
kali: penambahan alias, tie-break sadar-xG di resolver, preferensi nama-persis di
UI, dan param `canonical_team_id` di `GET /stats`. Semuanya menambal ketiadaan
satu kolom.

KONTRAK TAHAP SATU
------------------
Mengisi kolom SAJA. Tak ada pembaca yang dialihkan ke sini, jadi menjalankan
tool ini TIDAK boleh mengubah satu pun output prediksi. Pengalihan pembaca
(`resolve_team_stats_row`, `_find_domestic_league_stats`, `GET /stats`) adalah
langkah terpisah dengan review sendiri.

UJI SILANG LIGA — PELAPOR, BUKAN PEMBLOKIR
------------------------------------------
Resolusi `best_canonical_id_for_name` bersifat NAMA-saja, jadi setiap hasil
diadu dengan `matches`: adakah tim bernama ini yang benar-benar main di liga
tersebut? Versi pertama tool ini MEMBLOKIR yang gagal uji. Setelah keempat
kelompoknya diperiksa satu per satu, semuanya ternyata SAH:

  - Carabao Cup — fixture-nya memang tak ada di window DB
  - Eliteserien / Liga 1 Peru / Venezuela — nama di `matches` baru
    dinormalisasi 2026-08-05, sementara `team_stats` masih memakai nama lama
  - seluruh nama ambigu ternyata entitas KEMBAR untuk klub yang SAMA
    (`Hajduk Split`/`HNK Hajduk Split`, `FC Krasnodar`/`Krasnodar`,
    `Czech Republic`/`Czechia`) — sudah ditangani benar oleh
    `best_canonical_id_for_name` (menang = provider-mapping terbanyak)

Memblokirnya menyisakan 27% baris kosong tanpa satu pun kesalahan terhindarkan,
jadi uji ini menurunkan status jadi LAPORAN. `--strict` mengembalikan perilaku
memblokir bagi yang mau hanya baris terkonfirmasi liga.

Pemakaian (dari root repo):
    venv/bin/python -m backend.tools.backfill_team_stats_identity            # dry-run
    venv/bin/python -m backend.tools.backfill_team_stats_identity --apply
    venv/bin/python -m backend.tools.backfill_team_stats_identity --league "Serie A"
"""
from __future__ import annotations

import argparse
from collections import defaultdict

from backend.models.database import SessionLocal, TeamStats, Match, init_db
from backend.services.team_identity_service import (
    TeamIdentityService,
    identity_team_names,
    normalize_team_name,
)


def _league_name_index(db) -> dict[str, set[str]]:
    """Peta liga → himpunan NAMA tim yang benar-benar bermain di situ.

    Diuji lewat NAMA, bukan lewat `canonical_team_id`. Versi pertama tool ini
    memakai id dan menolak 288 baris yang sebenarnya benar — `Athletic Club`
    muncul 31× di `matches` La Liga tapi baris-baris itu id-nya masih NULL
    (La Liga baru 605/636 terisi), sehingga ketiadaan id terbaca sebagai
    "tim ini tak main di sini". Nama tersedia 100% dan menjawab persis
    pertanyaannya: apakah ada tim bernama ini di liga ini.
    """
    index: dict[str, set[str]] = defaultdict(set)
    for league, home, away in db.query(
            Match.league, Match.home_team, Match.away_team).all():
        if not league:
            continue
        if home:
            index[league].add(normalize_team_name(home))
        if away:
            index[league].add(normalize_team_name(away))
    return index


def run(apply: bool = False, league: str | None = None,
        strict: bool = False) -> dict:
    init_db()
    db = SessionLocal()
    svc = TeamIdentityService(db)
    stat = {"rows": 0, "already": 0, "filled": 0, "unresolved": 0, "unverified": 0}
    unresolved: list[tuple[str, str]] = []
    unverified: list[tuple[str, str, int]] = []
    try:
        index = _league_name_index(db)
        q = db.query(TeamStats)
        if league:
            q = q.filter(TeamStats.league == league)
        rows = q.all()
        stat["rows"] = len(rows)

        # Cache per (nama) — resolusi identitas mahal dan namanya banyak berulang
        # lintas musim.
        resolved: dict[str, int | None] = {}
        for row in rows:
            if row.canonical_team_id:
                stat["already"] += 1
                continue
            name = row.team_name or ""
            if name not in resolved:
                resolved[name] = svc.best_canonical_id_for_name(name)
            cid = resolved[name]
            if not cid:
                stat["unresolved"] += 1
                unresolved.append((name, row.league or ""))
                continue
            # Uji silang: apakah ADA tim bernama ini (atau salah satu nama
            # identitasnya) yang benar-benar main di liga ini?
            #
            # Ini PELAPOR, bukan pemblokir — dan itu keputusan berdasarkan
            # pemeriksaan, bukan kelonggaran. Keempat kelompok yang gagal uji ini
            # sudah diperiksa satu per satu dan SEMUANYA sah: (a) Carabao Cup —
            # fixture-nya memang tak ada di window DB; (b) Eliteserien/Liga 1
            # Peru/Venezuela — nama di `matches` baru dinormalisasi 2026-08-05
            # sementara `team_stats` masih memakai nama lama; (c) seluruh nama
            # ambigu ternyata entitas KEMBAR untuk klub yang sama
            # (`Hajduk Split`/`HNK Hajduk Split`, `FC Krasnodar`/`Krasnodar`,
            # `Czech Republic`/`Czechia`), yang sudah ditangani benar oleh
            # `best_canonical_id_for_name` (menang = provider-mapping terbanyak).
            # Memblokirnya akan menyisakan 27% baris kosong tanpa manfaat terukur.
            # `--strict` tersedia untuk yang mau hanya baris terverifikasi liga.
            league_names = index.get(row.league or "", set())
            candidates = {normalize_team_name(name)}
            candidates |= {normalize_team_name(n) for n in identity_team_names(db, cid)}
            if not (candidates & league_names):
                stat["unverified"] += 1
                unverified.append((name, row.league or "", cid))
                if strict:
                    continue
            stat["filled"] += 1
            if apply:
                row.canonical_team_id = cid
        if apply:
            db.commit()

        print(f"baris diperiksa      : {stat['rows']}")
        print(f"  sudah terisi       : {stat['already']}")
        print(f"  DIISI              : {stat['filled']}")
        print(f"  tak ter-resolve    : {stat['unresolved']}")
        print(f"  ter-resolve tapi tak terkonfirmasi liga: {stat['unverified']}"
              f"{' (DILEWATI, --strict)' if strict else ' (tetap diisi — lihat docstring)'}")
        if unresolved:
            print("\n  contoh tak ter-resolve:")
            for n, lg in unresolved[:10]:
                print(f"    {n:<36}{lg}")
        if unverified:
            print("\n  contoh tak terkonfirmasi liga (diperiksa: Carabao Cup tanpa fixture,")
            print("  liga yang nama match-nya baru dinormalisasi, entitas kembar):")
            for n, lg, cid in unverified[:10]:
                print(f"    {n:<36}{lg:<28}→ id={cid}")
        print(f"\n{'DITERAPKAN.' if apply else 'DRY-RUN (default). Tambahkan --apply untuk menulis.'}")
        return stat
    finally:
        db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="tulis ke DB (default: dry-run)")
    p.add_argument("--league", default=None, help="batasi ke satu liga")
    p.add_argument("--strict", action="store_true",
                   help="isi HANYA baris yang namanya terkonfirmasi main di liga itu")
    a = p.parse_args()
    run(apply=a.apply, league=a.league, strict=a.strict)
