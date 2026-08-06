"""Kosongkan `team_stats.sofascore_team_id` yang menunjuk KLUB LAIN.

Ditemukan 2026-08-06: baris `team_stats` Carabao Cup membawa id milik klub lain —
`Burnley`→23 (**Barnsley**), `Hull City`→92 (**Lincoln City**), `Stoke City`→58
(**Bristol City**), `Southampton`→3, `Mansfield Town`→59 (**Huddersfield Town**).
Nilai di baris kompetisi lain untuk klub yang sama justru BENAR (Burnley=6,
Hull=96, Stoke=29).

OTORITASNYA API, BUKAN TABEL INTERNAL
-------------------------------------
Versi pertama tool ini membandingkan id antar-baris ber-NAMA sama dan gagal dua
kali: ia menandai KEDUA sisi setiap ketidaksepakatan (tak tahu mana yang benar),
dan ia salah menuduh nama yang memang dipakai KLUB BERBEDA (`Liverpool` Inggris
vs Montevideo, `Al Ittihad` Saudi vs Mesir, `Libertad` Paraguay vs Ekuador).

Sekarang setiap id dicek ke `/team/{id}` dan dibandingkan dengan nama BARIS-nya.
Itu memisahkan dua masalah yang berbeda dengan sendirinya:

  `Burnley`/Carabao id=23   → API: "Barnsley"   ≠ nama baris → id SALAH, kosongkan
  `Liverpool`/Uruguay 6879  → API: "Liverpool"  = nama baris → id BENAR, biarkan
                               (yang salah `canonical_team_id`-nya — masalah lain)

KENAPA DIKOSONGKAN, BUKAN DITAMBAL
----------------------------------
Nilai yang benar sebenarnya diketahui dari baris kompetisi lain, jadi menambal
menggoda. Tapi menulis `Burnley=6` berarti MENYATAKAN "statistik di baris ini
milik Burnley" — dan itu tak bisa dibuktikan: bila payload yang tersimpan
sebenarnya milik Barnsley (yang id-nya ikut tertulis), menambal id mengubah
kesalahan yang KELIHATAN jadi kesalahan yang TERSEMBUNYI. Mengosongkan hanya
menyatakan "tidak diketahui", dan itu benar. Doktrin yang sama dipakai berulang
di repo ini: silent-wrong → loud-miss.

AKAR PENYEBAB TIDAK DIKETAHUI dan sengaja tidak ditebak. Hipotesis pertama
(fuzzy-match di `_save_sofascore_team_stats`) TERBANTAH: ambangnya 0.82 sementara
rasio pasangan yang terkena semuanya di bawah itu (`Barnsley`/`Burnley` 0.800,
`Newport County`/`Stockport County` 0.733, `Bristol City`/`Stoke City` 0.727).

EKSPOSUR yang ditutup: `prior_season_sofascore_backfill.py` mencocokkan baris
lewat `sofascore_team_id`, jadi id salah membuatnya menempelkan data klub lain.
Jalur λ TIDAK terdampak — `_MIN_MATCHES_FOR_COMPETITION_STATS`=20 sementara mp
tertinggi di Carabao Cup 5, jadi fallback domestik selalu menang.

Pemakaian (dari root repo):
    venv/bin/python -m backend.tools.clear_wrong_sofascore_team_ids           # dry-run
    venv/bin/python -m backend.tools.clear_wrong_sofascore_team_ids --apply
"""
from __future__ import annotations

import argparse
from collections import defaultdict

from backend.models.database import SessionLocal, TeamStats, init_db
from backend.services.team_identity_service import (identity_team_names,
                                                    normalize_team_name)


def _name_agrees(api_norm: str, row_norm: str, identity_norms: set[str]) -> bool:
    """Apakah nama dari API menunjuk klub yang sama dengan baris ini?"""
    def _squash(v: str) -> str:
        return "".join(v.split())

    a = _squash(api_norm)
    if not a:
        return False
    for candidate in {row_norm} | identity_norms:
        b = _squash(candidate)
        if b and (a == b or a in b or b in a):
            return True
    return False


def _conflicting_ids(db) -> dict[int, list]:
    """Hanya identitas yang mengangkut >1 `sofascore_team_id`.

    Membatasi verifikasi ke konflik saja: identitas yang konsisten tak perlu
    ditanyakan ke API sama sekali (1.218 dari 1.243 identitas).
    """
    g: dict[int, dict[int, list]] = defaultdict(lambda: defaultdict(list))
    for row in db.query(TeamStats).filter(
            TeamStats.canonical_team_id.isnot(None),
            TeamStats.sofascore_team_id.isnot(None)).all():
        g[int(row.canonical_team_id)][int(row.sofascore_team_id)].append(row)
    return {cid: v for cid, v in g.items() if len(v) > 1}


def run(apply: bool = False, fetch=None) -> dict:
    init_db()
    db = SessionLocal()
    stat = {"identities": 0, "ids_checked": 0, "cleared": 0,
            "kept": 0, "unverifiable": 0}
    hits, kept = [], []
    try:
        conflicts = _conflicting_ids(db)
        stat["identities"] = len(conflicts)
        if fetch is None:
            from backend.scraper.sofascore_http import make_session, api_get
            session = make_session()

            def fetch(team_id):                      # noqa: E306
                d = api_get(session, f"/team/{team_id}")
                return ((d or {}).get("team") or {}).get("name")

        cache: dict[int, str | None] = {}
        for cid, by_id in sorted(conflicts.items()):
            allowed = {normalize_team_name(n) for n in identity_team_names(db, cid)}
            for sid, rows in sorted(by_id.items()):
                if sid not in cache:
                    cache[sid] = fetch(sid)
                    stat["ids_checked"] += 1
                api_name = cache[sid]
                if not api_name:
                    stat["unverifiable"] += 1
                    continue
                api_norm = normalize_team_name(api_name)
                for row in rows:
                    # Cocok bila nama API = nama BARIS / salah satu nama
                    # identitas, ATAU salah satunya memuat yang lain sebagai
                    # substring — `Bournemouth` ⊂ `AFC Bournemouth`,
                    # `Liverpool` ⊂ `Liverpool UY`. CONTAINMENT, bukan rasio
                    # fuzzy: rasio justru yang menyesatkan di repo ini, dan
                    # containment menolak persis kasus yang harus ditolak
                    # (`barnsley` ⊄ `burnley`, `southampton` ⊄ `wolverhampton`).
                    if _name_agrees(api_norm, normalize_team_name(row.team_name), allowed):
                        stat["kept"] += 1
                        kept.append((row.team_name, row.league, sid, api_name))
                        continue
                    stat["cleared"] += 1
                    hits.append((row.id, row.team_name, row.league, sid, api_name))
                    if apply:
                        row.sofascore_team_id = None
        if apply:
            db.commit()

        print(f"identitas ber-konflik id : {stat['identities']}")
        print(f"  id ditanyakan ke API   : {stat['ids_checked']}")
        print(f"  baris DIKOSONGKAN      : {stat['cleared']}")
        print(f"  baris dibiarkan (cocok): {stat['kept']}")
        print(f"  id tak terverifikasi   : {stat['unverifiable']}")
        if hits:
            print(f"\n{'baris':<7}{'klub (baris)':<24}{'kompetisi':<18}{'id':>8}  id itu milik")
            for h in hits:
                print(f"  {h[0]:<7}{h[1][:22]:<23}{h[2][:16]:<17}{h[3]:>8}  {h[4]}")
        if kept:
            print("\n  dibiarkan — id BENAR untuk baris itu (yang salah identitasnya):")
            for k in kept[:10]:
                print(f"    {k[0][:22]:<23}{k[1][:20]:<21}{k[2]:>8}  {k[3]}")
        print(f"\n{'DITERAPKAN.' if apply else 'DRY-RUN (default). Tambahkan --apply untuk menulis.'}")
        return stat
    finally:
        db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="tulis ke DB (default: dry-run)")
    run(apply=p.parse_args().apply)
