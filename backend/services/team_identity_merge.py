"""Menggabungkan DUA identitas kanonik jadi satu — satu sumber kebenaran.

Diekstrak agar `merge_split_canonical_ids.py` (menyatukan id terbelah di
`matches`) dan `merge_twin_canonical_entities.py` (menggabungkan entitas kembar)
memakai mekanika yang SAMA. Menyalinnya adalah kelas bug yang berulang di repo
ini — dan di sini konsekuensinya permanen: dua tool yang berbeda pendapat soal
"apa artinya menggabungkan identitas" akan meninggalkan DB setengah-tergabung.

KONVENSI yang diikuti (sudah ada di DB sejak lama, 4 baris `status='MERGED'`):

1. Alias milik yang kalah DISALIN ke pemenang, bukan dipindah.
   `TeamIdentityService._alias_team_rows` menyaring entitas `MERGED`, jadi alias
   yang dibiarkan tertinggal di sana tak akan pernah terbaca lagi.
2. Provider-mapping DIPINDAH. Bentrok mustahil: `ux_team_provider_ids_provider_id`
   unik pada `(provider, provider_team_id)` secara GLOBAL, jadi satu provider-id
   hanya bisa dimiliki satu entitas.
3. Referensi identitas di-repoint. `team_stat_snapshots` SENGAJA di luar daftar:
   tabel itu APPEND-ONLY (ditegakkan trigger) dan memang harus begitu — snapshot
   merekam apa yang berlaku SAAT ditulis, menulis ulang identitasnya memalsukan
   rekaman. Pembacanya wajib mengikuti rantai merge.
4. Yang kalah ditandai `status='MERGED'` — bukan dihapus, agar rantai merge
   tetap bisa ditelusuri.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.models.database import TeamCanonical, TeamAliasCanonical, TeamProviderId
from backend.services.canonical_identity_resolver import resolve_canonical_id

# Kolom yang menunjuk identitas dan ikut dipindah saat merge.
REF_COLUMNS: tuple[str, ...] = (
    "matches.home_canonical_team_id",
    "matches.away_canonical_team_id",
    "team_stats.canonical_team_id",
)

MERGE_SOURCE = "canonical_identity_merge"


def merge_canonical_entities(db: Session, survivor_id: int, loser_id: int) -> dict:
    """Gabungkan `loser_id` ke `survivor_id`. Mengembalikan hitungan per langkah.

    Idempoten: memanggil ulang untuk pasangan yang sama tak melakukan apa-apa
    karena yang kalah sudah berstatus `MERGED`.
    """
    if survivor_id == loser_id:
        raise ValueError("survivor dan loser tidak boleh sama")
    resolved_survivor = resolve_canonical_id(db, survivor_id)
    if resolved_survivor is None:
        raise ValueError(f"survivor {survivor_id} tidak ditemukan")
    survivor_id = int(resolved_survivor)
    survivor = db.get(TeamCanonical, survivor_id)
    if survivor is None:
        raise ValueError(f"survivor {survivor_id} tidak ditemukan")
    loser = db.query(TeamCanonical).filter(TeamCanonical.id == loser_id).first()
    empty = {
        "aliases": 0,
        "providers": 0,
        "refs": 0,
        "redirects": 0,
        "skipped": True,
    }
    if loser is None:
        return empty
    if loser.status == "MERGED":
        if loser.merged_into_canonical_id is None:
            loser.merged_into_canonical_id = survivor_id
            return {**empty, "redirects": 1}
        if resolve_canonical_id(db, loser_id) != survivor_id:
            raise ValueError(
                f"loser {loser_id} sudah diarahkan ke canonical lain"
            )
        return empty

    stat = {
        "aliases": 0,
        "providers": 0,
        "refs": 0,
        "redirects": 0,
        "skipped": False,
    }

    # 1. Alias — DISALIN, karena entitas MERGED tak lagi dibaca.
    have = {
        ((a.alias or "").casefold(), a.provider or "")
        for a in db.query(TeamAliasCanonical).filter(
            TeamAliasCanonical.canonical_team_id == survivor_id).all()
    }
    donors = [a.alias for a in db.query(TeamAliasCanonical).filter(
        TeamAliasCanonical.canonical_team_id == loser_id).all() if a.alias]
    if loser.canonical_name:
        donors.append(loser.canonical_name)
    for alias in donors:
        key = ((alias or "").casefold(), "")
        if key in have:
            continue
        db.add(TeamAliasCanonical(canonical_team_id=survivor_id, alias=alias,
                                  provider=None, source=MERGE_SOURCE))
        have.add(key)
        stat["aliases"] += 1

    # 2. Provider-mapping — dipindah; bentrok mustahil (unik global).
    for m in db.query(TeamProviderId).filter(
            TeamProviderId.canonical_team_id == loser_id).all():
        m.canonical_team_id = survivor_id
        stat["providers"] += 1

    # 3. Referensi.
    for ref in REF_COLUMNS:
        table, col = ref.split(".")
        stat["refs"] += db.execute(
            text(f"UPDATE {table} SET {col} = :s WHERE {col} = :l"),
            {"s": survivor_id, "l": loser_id}).rowcount or 0

    # 4. Tandai, jangan hapus.
    loser.status = "MERGED"
    loser.merged_into_canonical_id = survivor_id
    stat["redirects"] = 1
    return stat
