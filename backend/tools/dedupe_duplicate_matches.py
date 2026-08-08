"""Gabungkan baris `matches` GANDA untuk satu pertandingan yang sama.

TEMUAN (2026-08-05): 672 klaster — SEMUANYA berukuran 2, 664 di antaranya
`finished` di kedua sisi dengan skor IDENTIK. Penyebabnya bukan logika dedup yang
hilang melainkan dedup yang TERLALU KETAT: `_upsert_espn_match` mencocokkan
`Match.match_date == f["match_date"]` secara EKSAK, sementara **605 dari 672
pasangan berselisih tepat 7,0 jam** — satu baris ber-timestamp UTC dan satu WIB.
Selisih itu membuat pencocokan meleset, lalu baris kedua disisipkan.

Kerusakannya nyata dan sedang berjalan: `form_calculator` dan `dc_ratings`
menghitung pertandingan yang sama DUA KALI (J1 League 306 klaster, Allsvenskan
158, Brasileirão 57) — L5 sebuah tim bisa memuat satu laga dua kali dan MLE
Dixon-Coles melihat bukti ganda.

YANG SENGAJA TIDAK DIKERJAKAN DI SINI
------------------------------------
Membetulkan ZONA WAKTU. Konvensi `match_date` ternyata sudah campur bahkan di
baris NON-duplikat (J1 League punya kickoff jam 5/10 = UTC dan 12/17 = WIB
berdampingan), jadi "pilih yang benar" tak bisa diturunkan dari data ini.
Survivor mempertahankan timestamp-nya sendiri → tak ada regresi, tapi juga bukan
perbaikan. Normalisasi zona waktu adalah pekerjaan terpisah dengan review PIT
tersendiri (mengubah `match_date` menggeser cutoff prediksi & window form).

Pemakaian (dari root repo):
    venv/bin/python -m backend.tools.dedupe_duplicate_matches           # dry-run
    venv/bin/python -m backend.tools.dedupe_duplicate_matches --apply
"""
from __future__ import annotations

import argparse
from collections import defaultdict

from sqlalchemy import text

from backend.models.database import SessionLocal, Match, init_db

# Tabel yang benar-benar menunjuk baris duplikat (diukur, bukan seluruh 28 tabel
# yang punya kolom `match_id`). Nilai = kolom kunci unik SELAIN match_id; None =
# tak ada constraint unik sehingga baris bisa langsung di-repoint.
_REF_TABLES: dict[str, list[str] | None] = {
    "match_provider_ids": ["provider"],  # UNIQUE(match_id, provider)
    "predictions": None,
    "match_odds": None,
    "forward_eval_snapshots": None,
    "match_statistics": [],            # UNIQUE(match_id)
    "match_lineups": [],               # UNIQUE(match_id)
    "backtest_run_matches": ["run_id"],  # UNIQUE(run_id, match_id)
}


def _ref_count(db, match_id: int) -> int:
    return sum(
        db.execute(text(f"SELECT COUNT(*) FROM {t} WHERE match_id = :m"),
                   {"m": match_id}).scalar() or 0
        for t in _REF_TABLES
    )


def find_clusters(db) -> list[list[Match]]:
    """Kelompokkan per (liga, home, away, TANGGAL) — bukan datetime penuh.

    Memakai tanggal, bukan datetime, memang justru itulah yang membuat pasangan
    ber-offset 7 jam terlihat. Dua tim yang sama tak mungkin bertanding dua kali
    dalam satu hari kalender, jadi pengelompokan ini tak bisa menyatukan dua
    pertandingan yang berbeda.
    """
    buckets: dict[tuple, list[Match]] = defaultdict(list)
    for m in db.query(Match).filter(Match.match_date.isnot(None)).all():
        buckets[(m.league, m.home_team, m.away_team, m.match_date.date())].append(m)
    return [rows for rows in buckets.values() if len(rows) > 1]


def _is_same_match(rows: list[Match]) -> tuple[bool, str]:
    """Guard: menolak apa pun yang bisa jadi DUA pertandingan berbeda."""
    scored = [(r.home_score, r.away_score) for r in rows
              if r.home_score is not None and r.away_score is not None]
    if len(set(scored)) > 1:
        return False, f"TOLAK: skor berbeda {sorted(set(scored))}"
    return True, "aman"


def _pick_survivor(db, rows: list[Match]) -> Match:
    """Yang bertahan = paling banyak referensi hilir (repoint paling sedikit),
    lalu yang PUNYA skor, lalu id terkecil (baris tertua = paling banyak dirujuk
    di luar DB, mis. tautan UI yang sudah tersebar)."""
    return max(rows, key=lambda r: (_ref_count(db, r.id),
                                    r.home_score is not None, -r.id))


def _merge_refs(db, loser: Match, survivor: Match) -> tuple[int, int]:
    """Pindahkan referensi loser → survivor. Bentrok constraint unik = data
    survivor MENANG dan baris loser dibuang (bukan menimpa)."""
    moved = dropped = 0
    for table, extra_keys in _REF_TABLES.items():
        if extra_keys is None:
            moved += db.execute(
                text(f"UPDATE {table} SET match_id = :s WHERE match_id = :l"),
                {"s": survivor.id, "l": loser.id}).rowcount or 0
            continue
        cols = ", ".join(["id"] + extra_keys)
        for row in db.execute(
                text(f"SELECT {cols} FROM {table} WHERE match_id = :l"),
                {"l": loser.id}).fetchall():
            rid, keyvals = row[0], row[1:]
            where = " AND ".join([f"{k} = :k{i}" for i, k in enumerate(extra_keys)])
            params = {f"k{i}": v for i, v in enumerate(keyvals)}
            clash = db.execute(
                text(f"SELECT 1 FROM {table} WHERE match_id = :s"
                     + (f" AND {where}" if where else "") + " LIMIT 1"),
                {"s": survivor.id, **params}).fetchone()
            if clash:
                db.execute(text(f"DELETE FROM {table} WHERE id = :i"), {"i": rid})
                dropped += 1
            else:
                db.execute(text(f"UPDATE {table} SET match_id = :s WHERE id = :i"),
                           {"s": survivor.id, "i": rid})
                moved += 1
    return moved, dropped


def run(apply: bool = False, limit: int | None = None) -> dict:
    init_db()
    db = SessionLocal()
    stat = {"clusters": 0, "rejected": 0, "deleted": 0, "moved": 0, "dropped": 0}
    try:
        clusters = find_clusters(db)
        stat["clusters"] = len(clusters)
        by_league: dict[str, int] = defaultdict(int)
        for rows in clusters[:limit] if limit else clusters:
            ok, why = _is_same_match(rows)
            if not ok:
                stat["rejected"] += 1
                print(f"  {why}: {rows[0].league} | {rows[0].home_team} vs "
                      f"{rows[0].away_team} {rows[0].match_date.date()}")
                continue
            survivor = _pick_survivor(db, rows)
            for loser in rows:
                if loser.id == survivor.id:
                    continue
                by_league[loser.league] += 1
                stat["deleted"] += 1
                if not apply:
                    continue
                mv, dp = _merge_refs(db, loser, survivor)
                stat["moved"] += mv
                stat["dropped"] += dp
                db.delete(loser)
        if apply:
            db.commit()
        print(f"\n{'DITERAPKAN' if apply else 'DRY-RUN (default)'} — "
              f"klaster={stat['clusters']} ditolak={stat['rejected']} "
              f"baris_dihapus={stat['deleted']} referensi_dipindah={stat['moved']} "
              f"referensi_dibuang={stat['dropped']}")
        for lg, n in sorted(by_league.items(), key=lambda x: -x[1])[:10]:
            print(f"    {lg:<32}{n}")
        if not apply:
            print("\nTambahkan --apply untuk menulis.")
        return stat
    finally:
        db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="tulis ke DB (default: dry-run)")
    p.add_argument("--limit", type=int, default=None, help="proses N klaster pertama saja")
    args = p.parse_args()
    run(apply=args.apply, limit=args.limit)
