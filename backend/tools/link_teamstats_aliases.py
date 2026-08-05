"""Hubungkan nama tim di `matches` dengan baris `team_stats` yang namanya BEDA.

Kelas masalah yang TERSISA sesudah `merge_split_team_names.py`: tool itu
menyatukan nama di sisi PERTANDINGAN, tapi baris `TeamStats` tetap memakai nama
provider-nya sendiri. Kalau nama itu tak ada di himpunan identitas si klub,
`resolve_team_stats_row` mengembalikan None → λ jatuh ke placeholder 1.3
meskipun statistiknya ADA di DB.

Contoh nyata (2026-08-05): `matches` memakai `Tenerife`, `team_stats` menyimpan
`CD Tenerife` (42 laga). Form-nya sudah benar sesudah normalisasi nama, tapi
statistiknya nol.

MENAMBAH ALIAS, BUKAN MENGGANTI NAMA BARIS `team_stats`
-------------------------------------------------------
Alias justru yang dikonsumsi `resolve_team_stats_row`, dan menambahnya tidak
menyentuh kunci `(team_name, league, season)` — mengganti nama baris bisa
bertabrakan dengan baris lain di musim yang sama. `ux_team_aliases_canonical_alias`
unik pada (canonical_team_id, alias, provider), jadi satu alias BOLEH dimiliki
beberapa entitas — menambah di sini tak mencabutnya dari pemilik lain.

Sama seperti tool penyembuh nama: penerapan HANYA dari allow-list terverifikasi.
Alias yang salah membuat sebuah klub memakai statistik klub LAIN — gagal-senyap
yang jauh lebih mahal daripada membiarkan λ placeholder.

Pemakaian (dari root repo):
    venv/bin/python -m backend.tools.link_teamstats_aliases           # dry-run
    venv/bin/python -m backend.tools.link_teamstats_aliases --apply
"""
from __future__ import annotations

import argparse

from sqlalchemy import or_

from backend.models.database import (SessionLocal, Match, TeamStats, TeamAliasCanonical,
                                     init_db)
from backend.services.team_identity_service import resolve_team_stats_row

# (liga, nama di `matches`, nama di `team_stats`)
# Diverifikasi satu per satu 2026-08-05: semuanya klub yang SAMA.
VERIFIED_LINKS: list[tuple[str, str, str]] = [
    ("La Liga 2",           "Tenerife",           "CD Tenerife"),
    ("La Liga 2",           "Eldense",            "CD Eldense"),
    ("Eredivisie",          "Willem II",          "Willem II Tilburg"),
    ("Brasileirão Série B", "Novorizontino",      "Grêmio Novorizontino"),
    ("Liga Profesional",    "Talleres (Córdoba)", "CA Talleres"),
    ("Bundesliga",          "SV Elversberg",      "SV 07 Elversberg"),
    ("Pro League",          "Waasland-Beveren",   "SK Beveren"),
    # Baris "lebih kaya" ada di bawah nama lain; tanpa alias, resolver memilih
    # baris milik nama itu sendiri yang justru tak ber-xG.
    ("Liga Profesional",    "Unión (Santa Fe)",   "Club Atlético Unión de Santa Fe"),
    ("Serie B",             "Sudtirol",           "Suditrol"),   # salah ketik "Südtirol" di sumber
]


def _has_real_xg(row) -> bool:
    """Nol itu sentinel "kolom sumber kosong", bukan nilai (doktrin `_pos()`)."""
    for key in ("xg_per_match", "xg_home_pm", "xg_away_pm",
                "ws_xg_per_match", "sc_xg_per_match"):
        value = getattr(row, key, None)
        try:
            if value is not None and float(value) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _canonical_id(db, league: str, team: str) -> int | None:
    row = db.query(Match).filter(
        Match.league == league, Match.home_team == team,
        Match.home_canonical_team_id.isnot(None)).first()
    if row:
        return row.home_canonical_team_id
    row = db.query(Match).filter(
        Match.league == league, Match.away_team == team,
        Match.away_canonical_team_id.isnot(None)).first()
    return row.away_canonical_team_id if row else None


def run(apply: bool = False) -> int:
    init_db()
    db = SessionLocal()
    added = 0
    try:
        print(f"{'LIGA':<22}{'nama match':<22}{'nama team_stats':<24}{'cid':>6}  status")
        print("-" * 96)
        for league, match_team, ts_team in VERIFIED_LINKS:
            cid = _canonical_id(db, league, match_team)
            if not cid:
                print(f"{league:<22}{match_team:<22}{ts_team:<24}{'-':>6}  "
                      f"SKIP: tak ada canonical_team_id di `matches`")
                continue
            # Jangan menambah alias yang tak perlu — TAPI "ter-resolve" saja tak
            # cukup: sebagian kasus memang resolve, hanya ke baris yang justru
            # KOSONG sementara baris kaya ada di bawah nama lain. Yang menentukan
            # adalah apakah hasil resolusi sudah membawa xG riil.
            current = resolve_team_stats_row(db, match_team, league, canonical_team_id=cid)
            if current is not None and (current.team_name == ts_team or _has_real_xg(current)):
                why = ("sudah menunjuk baris ini" if current.team_name == ts_team
                       else f"sudah ter-resolve ber-xG ({current.team_name})")
                print(f"{league:<22}{match_team:<22}{ts_team:<24}{cid:>6}  SKIP: {why}")
                continue
            target = db.query(TeamStats).filter(
                TeamStats.league == league, TeamStats.team_name == ts_team).first()
            if not target:
                print(f"{league:<22}{match_team:<22}{ts_team:<24}{cid:>6}  "
                      f"SKIP: baris team_stats tak ada")
                continue
            dup = db.query(TeamAliasCanonical).filter(
                TeamAliasCanonical.canonical_team_id == cid,
                TeamAliasCanonical.alias == ts_team).first()
            if dup:
                print(f"{league:<22}{match_team:<22}{ts_team:<24}{cid:>6}  "
                      f"SKIP: alias sudah ada (idempoten)")
                continue
            print(f"{league:<22}{match_team:<22}{ts_team:<24}{cid:>6}  "
                  f"tambah alias (mp={target.matches_played})")
            added += 1
            if apply:
                db.add(TeamAliasCanonical(canonical_team_id=cid, alias=ts_team,
                                          provider=None, source="link_teamstats_aliases"))
        if apply:
            db.commit()
            print(f"\nDITERAPKAN: {added} alias ditambahkan.")
        else:
            print("\nDRY-RUN (default). Tambahkan --apply untuk menulis.")
        return added
    finally:
        db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="tulis ke DB (default: dry-run)")
    run(apply=p.parse_args().apply)
