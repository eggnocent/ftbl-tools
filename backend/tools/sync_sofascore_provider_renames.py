"""Selaraskan nama tampilan Sofascore yang BERUBAH pada provider ID terverifikasi.

MASALAH (ditemukan 2026-08-31 dari run `POST /scrape/sofascore/stats-all/B`)
--------------------------------------------------------------------------
`persist_sofascore_snapshots` menolak payload bila sebuah provider ID yang sudah
`AUTO_VERIFIED` datang membawa nama yang bukan milik identitas kanoniknya
(`ProviderIdentityConflictError`). Guard itu BENAR — ia menangkap kemungkinan
Sofascore memakai ulang ID untuk klub lain. Tapi penyebab nyata di run itu
adalah hal yang jauh lebih biasa: **Sofascore mengganti LABEL klubnya**
(`RB Salzburg` → `Red Bull Salzburg`, `Atlético Junior` → `Junior Barranquilla`,
`Malut United` → `Java United FC`). ID-nya sama, klubnya sama, namanya baru.

Karena guard-nya membatalkan SATU TRANSAKSI PER LIGA, satu klub yang berganti
nama mematikan ingestion statistik untuk seluruh liga (13-30 klub). 11 liga
Tier B berhenti karena 18 penggantian nama.

APA YANG DITULIS TOOL INI — DAN APA YANG SENGAJA TIDAK
------------------------------------------------------
Hanya `TeamProviderId.provider_team_name` (+ `updated_at`). Kolom itu memang
merekam "nama tampilan provider untuk ID ini", jadi memutakhirkannya adalah
mengoreksi data yang basi, bukan mengajari sistem kesetaraan baru.

TIDAK menambah alias, dan itu keputusan sadar: `resolve_team_by_name` hanya
membaca `team_aliases_canonical` + `canonical_name`, TIDAK membaca
`provider_team_name`. Jadi memutakhirkan kolom ini melebarkan
`identity_team_names(cid)` (yang dipakai guard + `resolve_team_stats_row`)
TANPA menciptakan padanan nama→kanonik global. Bedanya nyata: `Fortaleza FC`
sudah dimiliki entitas LAIN (cid 739); menambahkannya sebagai alias untuk
Fortaleza CEIF akan membuat dua klub berebut satu nama secara permanen.

TIDAK menggabungkan entitas kembar. Deteksi di bawah memang menemukan bahwa 11
dari 18 nama baru sudah dimiliki entitas kanonik LAIN (`RB Salzburg` 1647 vs
`Red Bull Salzburg` 2412, keduanya punya laga) — itu perpecahan identitas yang
SUDAH ADA sebelum run ini dan menuntut review sendiri (dua di antaranya,
cid 340 dan cid 739, malah sudah mencampur dua klub berbeda). Menggabungkannya
sebagai efek samping perbaikan scrape akan menyeret `matches` dan `dc_ratings`
tanpa pengujian yang setimpal.

PENERAPAN HANYA DARI `VERIFIED_RENAMES`, TIDAK PERNAH DARI DETEKTOR
------------------------------------------------------------------
Mengikuti doktrin `merge_split_team_names.py`. Detektor tak bisa membedakan
"provider ganti label" dari "provider pakai ulang ID untuk klub lain"; yang
kedua akan menempelkan statistik klub asing ke identitas kita secara senyap.
Setiap entri di bawah diverifikasi manual dengan tiga bukti: (1) ID-nya ADA di
roster musim berjalan liga tersebut, (2) identitas kanoniknya punya laga di liga
tersebut, (3) `GET /team/{id}` mengembalikan klub dengan negara & kompetisi yang
konsisten.

Pemakaian (dari root repo):
    venv/bin/python -m backend.tools.sync_sofascore_provider_renames            # deteksi (butuh jaringan)
    venv/bin/python -m backend.tools.sync_sofascore_provider_renames --plan     # rencana offline
    venv/bin/python -m backend.tools.sync_sofascore_provider_renames --apply
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime

from backend.models.database import Match, SessionLocal, TeamProviderId, init_db
from backend.services.canonical_identity_resolver import resolve_canonical_id
from backend.services.team_identity_service import (
    VERIFIED_STATUSES,
    TeamIdentityService,
    identity_team_names,
    normalize_team_name,
)

PROVIDER = "sofascore"


@dataclass(frozen=True)
class Rename:
    league: str
    provider_team_id: str
    old_name: str
    new_name: str
    canonical_team_id: int
    note: str


# Diverifikasi manual 2026-08-31 (roster musim berjalan + `GET /team/{id}`).
VERIFIED_RENAMES: tuple[Rename, ...] = (
    Rename("Austrian Bundesliga", "2046", "RB Salzburg", "Red Bull Salzburg",
           1647, "singkatan → nama penuh"),
    Rename("Brasileirão Série B", "2021", "Vila Nova", "Vila Nova FC",
           1352, "penambahan suffiks FC"),
    Rename("Chilean Primera División", "5032", "Everton CD",
           "Everton de Viña del Mar", 660, "nama lengkap klub Chile"),
    Rename("Chilean Primera División", "5031", "La Serena",
           "Deportes La Serena", 893, "nama lengkap klub Chile"),
    Rename("Chinese Super League", "221240", "Liaoning Tieren",
           "Liaoning Tieren FC", 911, "penambahan suffiks FC"),
    Rename("Chinese Super League", "474989", "Chongqing Tonglianglong",
           "Chongqing Tonglianglong FC", 1675, "penambahan suffiks FC"),
    Rename("Liga BetPlay", "6105", "Atlético Junior", "Junior Barranquilla",
           1877, "Junior de Barranquilla, klub sama"),
    Rename("Liga BetPlay", "89368", "Fortaleza CEIF", "Fortaleza FC",
           1878, "Fortaleza CEIF Kolombia; nama BARU juga dipakai cid 739 "
                 "(konflik identitas terpisah, lihat docstring)"),
    Rename("Liga BetPlay", "504899", "Alianza FC", "Alianza Valledupar FC",
           340, "Alianza Petrolera → Alianza → Alianza Valledupar (relokasi)"),
    Rename("LigaPro Ecuador", "388234", "Leones", "Leones del Norte",
           907, "klub Ekuador; cid 907 hanya dipakai di LigaPro Ecuador"),
    Rename("LigaPro Ecuador", "21942", "Universidad Católica (Quito)",
           "Universidad Católica del Ecuador", 1903, "nama resmi klub Quito"),
    Rename("LigaPro Ecuador", "394127", "Libertad (Ecuador)", "Libertad FC",
           913, "Libertad FC Loja; nama baru tak dimiliki entitas lain"),
    Rename("Egyptian Premier League", "134190", "El Qanah FC", "Canal SC",
           2578, "El Qanah = 'the canal'; terjemahan label provider"),
    Rename("Egyptian Premier League", "43564", "Al Sharqiya Enppi",
           "El-Sharkia Enppi FC", 1563, "transliterasi berbeda"),
    Rename("Egyptian Premier League", "43567", "Montakhab Suez Petrojet",
           "Suez Petrojet FC", 2571, "transliterasi berbeda"),
    Rename("J1 League", "3144", "JEF United Ichihara-Chiba",
           "JEF United Chiba", 1672, "penyingkatan label provider"),
    Rename("Liga 1 Peru", "511206", "ADC Juan Pablo II", "ACD Juan Pablo II",
           279, "transposisi singkatan provider; fixture Liga 1 Peru tetap "
           "mengarah ke klub kanonis yang sama"),
    Rename("Saudi Pro League", "853574", "Al Diriyah", "Diriyah",
           2522, "provider menghilangkan prefiks Al; fixture Saudi tetap "
           "mengarah ke klub kanonis yang sama"),
    Rename("Arabian Gulf League", "264115", "Al-Wahda FC", "Al-Wahda FC II",
           1999, "suffiks 'II' keliru dari provider — ID ini SATU-SATUNYA "
                 "Al Wahda di roster UAE Pro League 26/27"),
    Rename("Liga 1", "491968", "Malut United", "Java United FC",
           949, "relokasi/rebranding; tak ada Malut United senior di roster"),
)


def _canonical_owner_of(db, name: str) -> list[tuple[int, str]]:
    """Entitas kanonik yang MEMILIKI nama ini lewat alias/canonical_name."""
    service = TeamIdentityService(db)
    return [
        (int(c.canonical_team_id), c.canonical_name)
        for c in service.resolve_team_by_name(PROVIDER, name, include_fuzzy=False)
    ]


def detect(db, leagues: list[str]) -> list[dict]:
    """Bandingkan roster provider musim berjalan vs identitas yang tersimpan."""
    from backend.scraper.sofascore import LEAGUES as SOFA_LEAGUES
    from backend.scraper.sofascore_http import api_get, make_session
    from backend.scraper.sofascore_team_stats import _pick_reporting_season

    findings: list[dict] = []
    session = make_session()
    for league in leagues:
        tournament_id = SOFA_LEAGUES.get(league)
        if not tournament_id:
            print(f"  SKIP {league}: tak ada tournament id Sofascore")
            continue
        season_id, season_name = _pick_reporting_season(session, tournament_id)
        if not season_id:
            print(f"  SKIP {league}: tak ada musim")
            continue
        payload = api_get(
            session, f"/unique-tournament/{tournament_id}/season/{season_id}/teams"
        ) or {}
        for team in payload.get("teams", []):
            provider_id = str(team.get("id") or "")
            incoming = str(team.get("name") or "")
            if not provider_id or not incoming:
                continue
            row = (
                db.query(TeamProviderId)
                .filter(
                    TeamProviderId.provider == PROVIDER,
                    TeamProviderId.provider_team_id == provider_id,
                    TeamProviderId.status.in_(VERIFIED_STATUSES),
                )
                .first()
            )
            if row is None or row.canonical_team_id is None:
                continue
            canonical_id = resolve_canonical_id(db, int(row.canonical_team_id))
            accepted = identity_team_names(db, canonical_id)
            normalized = {normalize_team_name(n) for n in accepted if n}
            if normalize_team_name(incoming) in normalized:
                continue
            findings.append({
                "league": league,
                "season": season_name,
                "provider_team_id": provider_id,
                "stored_name": row.provider_team_name,
                "incoming_name": incoming,
                "canonical_team_id": canonical_id,
                "accepted": sorted(accepted),
                "matches_in_league": db.query(Match).filter(
                    Match.league == league,
                    (Match.home_canonical_team_id == canonical_id)
                    | (Match.away_canonical_team_id == canonical_id),
                ).count(),
                "new_name_owned_by": _canonical_owner_of(db, incoming),
            })
        print(f"  {league}: roster={len(payload.get('teams', []))} "
              f"konflik={sum(1 for f in findings if f['league'] == league)}")
    return findings


def plan(db, renames: tuple[Rename, ...]) -> list[tuple[Rename, str, TeamProviderId | None]]:
    """Cocokkan allow-list dengan keadaan DB SEKARANG (tanpa jaringan)."""
    result = []
    for rename in renames:
        row = (
            db.query(TeamProviderId)
            .filter(
                TeamProviderId.provider == PROVIDER,
                TeamProviderId.provider_team_id == rename.provider_team_id,
            )
            .first()
        )
        if row is None:
            result.append((rename, "SKIP: provider id tak terdaftar", None))
            continue
        if row.status not in VERIFIED_STATUSES:
            result.append((rename, f"SKIP: status {row.status} belum verified", row))
            continue
        canonical_id = resolve_canonical_id(db, int(row.canonical_team_id))
        if canonical_id != rename.canonical_team_id:
            result.append((
                rename,
                f"SKIP: canonical bergeser {rename.canonical_team_id}→{canonical_id}",
                row,
            ))
            continue
        if normalize_team_name(row.provider_team_name) == normalize_team_name(rename.new_name):
            result.append((rename, "SUDAH: nama sudah mutakhir", row))
            continue
        # Guard drift: allow-list menyatakan nama LAMA tertentu. Kalau yang
        # tersimpan bukan itu, dunia sudah berubah sejak review manual dan
        # keputusan lama tak lagi berlaku.
        if normalize_team_name(row.provider_team_name) != normalize_team_name(rename.old_name):
            result.append((
                rename,
                f"SKIP: nama tersimpan {row.provider_team_name!r} "
                f"≠ {rename.old_name!r} (allow-list basi)",
                row,
            ))
            continue
        result.append((rename, "UPDATE", row))
    return result


def run(apply: bool = False, detect_only: bool = False,
        leagues: list[str] | None = None, plan_only: bool = False) -> dict:
    init_db()
    db = SessionLocal()
    try:
        if detect_only:
            from backend.scraper.espn import TIER_B_LEAGUES

            targets = leagues or list(TIER_B_LEAGUES)
            print(f"Deteksi {len(targets)} liga (roster musim berjalan)…")
            findings = detect(db, targets)
            print(f"\n{len(findings)} konflik nama pada provider ID terverifikasi:\n")
            for f in findings:
                owned = f["new_name_owned_by"]
                print(f"  {f['league']:<28} id={f['provider_team_id']:<7} "
                      f"{f['stored_name']!r} → {f['incoming_name']!r}")
                print(f"      cid={f['canonical_team_id']} "
                      f"laga_di_liga={f['matches_in_league']} "
                      f"nama_baru_dimiliki={owned or '—'}")
            print("\nTambahkan entri terverifikasi ke VERIFIED_RENAMES, "
                  "lalu jalankan --apply.")
            return {"findings": len(findings)}

        rows = plan(db, VERIFIED_RENAMES)
        stat = {"update": 0, "already": 0, "skip": 0}
        for rename, verdict, row in rows:
            if verdict == "UPDATE":
                stat["update"] += 1
                print(f"  UPDATE {rename.league:<28} id={rename.provider_team_id:<7} "
                      f"{rename.old_name!r} → {rename.new_name!r}  ({rename.note})")
                if apply:
                    row.provider_team_name = rename.new_name
                    row.updated_at = datetime.utcnow()
            elif verdict.startswith("SUDAH"):
                stat["already"] += 1
            else:
                stat["skip"] += 1
                print(f"  {verdict:<60} {rename.league} id={rename.provider_team_id}")
        if apply:
            db.commit()
        print(f"\n{'DITERAPKAN' if apply else ('RENCANA' if plan_only else 'DRY-RUN (default)')} — "
              f"update={stat['update']} sudah_mutakhir={stat['already']} "
              f"dilewati={stat['skip']}")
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
    parser.add_argument("--detect", action="store_true",
                        help="pindai roster provider (butuh jaringan)")
    parser.add_argument("--plan", action="store_true",
                        help="rencana offline dari VERIFIED_RENAMES")
    parser.add_argument("--league", action="append", default=None,
                        help="batasi --detect ke liga ini (boleh diulang)")
    args = parser.parse_args()
    run(apply=args.apply, detect_only=args.detect,
        leagues=args.league, plan_only=args.plan)
