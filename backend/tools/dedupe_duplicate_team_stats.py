"""Gabungkan baris `team_stats` GANDA untuk satu klub di (liga, musim) yang sama.

MASALAH (ditemukan 2026-08-31 dari `POST /scrape/sofascore/stats-all/B`)
------------------------------------------------------------------------
`_save_sofascore_team_stats` menolak menulis dengan
`RuntimeError: duplicate TeamStats write target …` ketika dua baris `team_stats`
dalam satu (liga, musim) menunjuk klub yang SAMA — lewat `sofascore_team_id`
yang identik atau `canonical_team_id` yang identik. Guard itu benar: dengan dua
baris kandidat, `_find_verified_provider_row` memutakhirkan salah satunya dan
membiarkan yang lain membusuk.

Penyebabnya pergantian nama: baris lama dibuat saat provider/ESPN memakai label
lama (`Club Atlético Belgrano`, `Bucaramanga`), baris baru lahir setelah label
dinormalisasi (`Belgrano (Córdoba)`, `Atlético Bucaramanga`). Kelas yang sama
dengan `merge_split_team_names.py`, tapi di tabel statistik, bukan `matches`.

KERUSAKAN YANG SEDANG BERJALAN — bukan sekadar guard yang berisik
-----------------------------------------------------------------
Baris lama sering memegang kolom yang baris baru TIDAK punya. Terukur di enam
klaster pertama: `xg_per_match`/`xga_per_match` hanya ada di baris LAMA, dan
untuk dua klub Liga Profesional venue-xG (`xg_home_pm`/`xg_away_pm`) juga.
`resolve_team_stats_row` memilih SATU baris, jadi kolom di baris yang kalah
tidak terbaca sama sekali — λ kehilangan xG venue yang sebenarnya ada.

KEBIJAKAN PENGGABUNGAN
----------------------
Survivor = baris yang MEMANG sudah dipilih jalur baca (`resolve_team_stats_row`
→ `_has_real_xg`, lalu `matches_played`), jadi menjalankan tool ini tidak
menggeser pilihan baris siapa pun. Penggabungan hanya MENGISI kolom yang NULL di
survivor dari yang kalah — tak pernah menimpa nilai yang sudah ada, sehingga
tak ada angka yang berubah diam-diam.

`updated_at` survivor distempel ulang ke waktu penggabungan oleh `onupdate`
milik ORM. Itu MEMAJUKAN batas atas PIT yang dibaca
`resolve_team_stats_row(as_of=…)` ("baris ini belum ada sebelum waktu ini") —
arah yang aman: memundurkannya akan membuka kebocoran, memajukannya hanya
membuat baris lebih konservatif. Klaim barisnya juga tetap benar, karena
penggabungan hanya menarik nilai yang sudah teramati LEBIH DULU (lihat
`_mergeable`).

Baris `team_xg_estimates` milik yang kalah DIHAPUS, tidak dipindah: isinya
turunan dari baris yang sudah tidak ada (termasuk `team_name`-nya), dan
memindahkannya berarti mengklaim estimasi itu dihitung dari input survivor.
Estimasi bisa dihitung ulang (`replay_prior_xg_estimates.py`).

`team_stat_snapshots.legacy_team_stats_id` SENGAJA dibiarkan menunjuk baris yang
dihapus: tabel itu append-only (trigger menolak UPDATE) dan merekam apa yang
berlaku saat ditulis. Kolomnya tak punya FK dan tak punya satu pun pembaca
(terverifikasi lewat grep) — hanya penulis.

Pemakaian (dari root repo):
    venv/bin/python -m backend.tools.dedupe_duplicate_team_stats            # dry-run
    venv/bin/python -m backend.tools.dedupe_duplicate_team_stats --apply
    venv/bin/python -m backend.tools.dedupe_duplicate_team_stats --league "Liga BetPlay" --apply
"""
from __future__ import annotations

import argparse
from collections import defaultdict

from sqlalchemy import inspect, text

from backend.models.database import SessionLocal, TeamStats, init_db
from backend.services.canonical_identity_resolver import resolve_canonical_id

# Sentinel musim non-nyata; jalur baca pun mengecualikannya.
_EXCLUDED_SEASONS = ("PIT", "NT_PIT")

# Kolom identitas baris — tak pernah disalin dari yang kalah.
_IDENTITY_COLUMNS = frozenset({"id", "team_name", "league", "season", "updated_at"})


def _has_real_xg(row: TeamStats) -> bool:
    """Salinan semantik `resolve_team_stats_row._has_real_xg` — nol = sentinel."""
    for key in ("xg_per_match", "xg_home_pm", "xg_away_pm",
                "ws_xg_per_match", "sc_xg_per_match"):
        value = getattr(row, key, None)
        try:
            if value is not None and float(value) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _clusters(db, league: str | None = None) -> list[list[TeamStats]]:
    """Kelompokkan baris se-(liga, musim) yang menunjuk klub yang sama.

    Union-find atas DUA kunci sekaligus (`canonical_team_id` dan
    `sofascore_team_id`): baris lama sering hanya punya salah satunya, jadi
    mengelompokkan per satu kunci saja akan melewatkan pasangan yang justru
    memicu guard.
    """
    query = db.query(TeamStats)
    if league:
        query = query.filter(TeamStats.league == league)
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    rows_by_scope: dict[tuple, list[TeamStats]] = defaultdict(list)
    for row in query.all():
        if row.season in _EXCLUDED_SEASONS:
            continue
        rows_by_scope[(row.league or "", row.season or "")].append(row)

    clusters: list[list[TeamStats]] = []
    for rows in rows_by_scope.values():
        parent = {int(r.id): int(r.id) for r in rows}
        by_key: dict[tuple[str, str], int] = {}
        for row in rows:
            keys: list[tuple[str, str]] = []
            if row.canonical_team_id is not None:
                keys.append(("canonical", str(resolve_canonical_id(db, row.canonical_team_id))))
            if row.sofascore_team_id is not None:
                keys.append(("sofascore", str(row.sofascore_team_id)))
            for key in keys:
                if key in by_key:
                    union(by_key[key], int(row.id))
                else:
                    by_key[key] = int(row.id)
        grouped: dict[int, list[TeamStats]] = defaultdict(list)
        for row in rows:
            grouped[find(int(row.id))].append(row)
        clusters.extend(group for group in grouped.values() if len(group) > 1)
    return clusters


def _verified_provider_anchor(db, rows: list[TeamStats]) -> int | None:
    """Canonical yang DIKLAIM provider untuk `sofascore_team_id` bersama.

    Kalau semua baris membawa provider ID yang sama DAN ID itu punya pemetaan
    `AUTO_VERIFIED`, providernya sendiri yang menyatakan ini satu klub — jadi
    `canonical_team_id` yang tak sepakat adalah label baris yang salah, bukan
    bukti dua klub. Anchor-nya ID provider, bukan kemiripan nama; doktrin yang
    sama dengan `team_name_registry`.
    """
    from backend.models.database import TeamProviderId
    from backend.services.team_identity_service import VERIFIED_STATUSES

    provider_ids = {str(r.sofascore_team_id) for r in rows if r.sofascore_team_id is not None}
    if len(provider_ids) != 1:
        return None
    mapping = (
        db.query(TeamProviderId)
        .filter(
            TeamProviderId.provider == "sofascore",
            TeamProviderId.provider_team_id == provider_ids.pop(),
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        )
        .first()
    )
    if mapping is None or mapping.canonical_team_id is None:
        return None
    return resolve_canonical_id(db, int(mapping.canonical_team_id))


def _is_same_club(db, rows: list[TeamStats]) -> tuple[bool, str]:
    """Guard: tolak apa pun yang bisa jadi DUA klub berbeda."""
    provider = {str(r.sofascore_team_id) for r in rows if r.sofascore_team_id is not None}
    if len(provider) > 1:
        return False, f"TOLAK: sofascore_team_id berbeda {sorted(provider)}"
    canonical = {
        resolve_canonical_id(db, r.canonical_team_id)
        for r in rows if r.canonical_team_id is not None
    }
    if len(canonical) > 1 and _verified_provider_anchor(db, rows) is None:
        return False, f"TOLAK: canonical berbeda {sorted(canonical)} tanpa anchor provider"
    return True, "aman"


def _mergeable(rows: list[TeamStats], survivor: TeamStats) -> tuple[bool, str]:
    """Hanya gabungkan bila yang kalah adalah SNAPSHOT LEBIH AWAL dari musim yang sama.

    Syaratnya DUA: yang kalah lebih tua (`updated_at`) DAN `matches_played`-nya
    tidak lebih besar. Itu memisahkan "baris yang sama, di-scrape lebih dulu"
    dari "dua SUMBER dengan cakupan berbeda" — kasus kedua nyata di korpus:
    Europa League menyimpan baris mp=8 (fase liga) berdampingan dengan mp=10,
    keduanya ber-`updated_at` hari yang sama. Mengisi rate per-laga dari sampel
    mp=10 ke baris yang mengaku mp=8 akan membuat barisnya bohong tentang
    ukuran sampelnya sendiri, dan `matches_played` itu yang dipakai gate
    thin-sample serta NB.
    """
    for loser in rows:
        if loser.id == survivor.id:
            continue
        if (loser.matches_played or 0) > (survivor.matches_played or 0):
            return False, (
                f"mp yang kalah ({loser.matches_played}) > survivor "
                f"({survivor.matches_played})"
            )
        if loser.updated_at is None or survivor.updated_at is None:
            return False, "updated_at kosong — urutan snapshot tak terbukti"
        if loser.updated_at >= survivor.updated_at:
            return False, "yang kalah tidak lebih tua — kemungkinan sumber berbeda"
    return True, "snapshot lebih awal"


def _pick_survivor(db, rows: list[TeamStats]) -> TeamStats:
    """Aturan yang SAMA dengan jalur baca, supaya pilihan baris tak bergeser.

    Pengecualian tunggal: bila provider ID terverifikasi menunjuk satu
    canonical tertentu, baris ber-canonical itulah yang bertahan — kalau tidak,
    baris yang bertahan akan membawa identitas yang provider sendiri bantah.
    """
    anchor = _verified_provider_anchor(db, rows)
    if anchor is not None:
        anchored = [
            r for r in rows
            if r.canonical_team_id is not None
            and resolve_canonical_id(db, r.canonical_team_id) == anchor
        ]
        if len(anchored) == 1:
            return anchored[0]
    return max(
        rows,
        key=lambda r: (
            _has_real_xg(r),
            r.matches_played or 0,
            r.updated_at or __import__("datetime").datetime.min,
            int(r.id),
        ),
    )


def _merge_into(survivor: TeamStats, loser: TeamStats) -> list[str]:
    """Isi kolom NULL di survivor dari yang kalah. Tak pernah menimpa."""
    filled: list[str] = []
    for column in inspect(TeamStats).mapper.column_attrs:
        name = column.key
        if name in _IDENTITY_COLUMNS:
            continue
        if getattr(survivor, name, None) is None:
            value = getattr(loser, name, None)
            if value is not None:
                setattr(survivor, name, value)
                filled.append(name)
    return filled


def run(apply: bool = False, league: str | None = None) -> dict:
    init_db()
    db = SessionLocal()
    stat = {"clusters": 0, "rejected": 0, "deleted": 0, "filled": 0, "estimates": 0}
    try:
        clusters = _clusters(db, league)
        stat["clusters"] = len(clusters)
        for rows in clusters:
            ok, why = _is_same_club(db, rows)
            scope = f"{rows[0].league} {rows[0].season}"
            if not ok:
                stat["rejected"] += 1
                print(f"  {why}: {scope} — {[r.team_name for r in rows]}")
                continue
            survivor = _pick_survivor(db, rows)
            can_merge, why_merge = _mergeable(rows, survivor)
            if not can_merge:
                stat["rejected"] += 1
                print(f"  TOLAK: {why_merge}: {scope} — "
                      f"{[(r.id, r.team_name, r.matches_played) for r in rows]}")
                continue
            for loser in rows:
                if loser.id == survivor.id:
                    continue
                filled = _merge_into(survivor, loser)
                stat["deleted"] += 1
                stat["filled"] += len(filled)
                n_est = db.execute(
                    text("SELECT COUNT(*) FROM team_xg_estimates WHERE team_stats_id = :i"),
                    {"i": int(loser.id)},
                ).scalar() or 0
                stat["estimates"] += n_est
                print(f"  {scope}: simpan #{survivor.id} {survivor.team_name!r} "
                      f"(mp={survivor.matches_played}) ← buang #{loser.id} "
                      f"{loser.team_name!r} (mp={loser.matches_played})")
                if filled:
                    print(f"      isi kolom kosong: {filled}")
                if n_est:
                    print(f"      hapus {n_est} baris team_xg_estimates milik #{loser.id}")
                if apply:
                    db.execute(
                        text("DELETE FROM team_xg_estimates WHERE team_stats_id = :i"),
                        {"i": int(loser.id)},
                    )
                    db.delete(loser)
        if apply:
            db.commit()
        else:
            db.rollback()
        print(f"\n{'DITERAPKAN' if apply else 'DRY-RUN (default)'} — "
              f"klaster={stat['clusters']} ditolak={stat['rejected']} "
              f"baris_dihapus={stat['deleted']} kolom_terisi={stat['filled']} "
              f"estimasi_dihapus={stat['estimates']}")
        if not apply:
            print("Tambahkan --apply untuk menulis.")
        return stat
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--apply", action="store_true",
                        help="tulis ke DB (default: dry-run)")
    parser.add_argument("--league", default=None, help="batasi ke satu liga")
    args = parser.parse_args()
    run(apply=args.apply, league=args.league)
