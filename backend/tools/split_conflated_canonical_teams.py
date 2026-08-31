"""Pecah identitas kanonik yang MENCAMPUR dua klub berbeda.

Ini kebalikan dari `merge_split_team_names.py` / `team_identity_merge.py`, dan
jauh lebih berbahaya: menggabungkan yang salah masih bisa dilacak dari satu
entitas, sedangkan MEMECAH ke entitas yang keliru menyebar data ke dua tempat.
Karena itu tool ini tidak punya detektor sama sekali — hanya menerapkan
`SPLITS` yang sudah diverifikasi manusia.

TEMUAN (2026-08-31, dari audit identitas Tier B)
------------------------------------------------
Dua entitas kanonik memegang laga DUA klub sekaligus:

* **cid 340 `Alianza FC` (Colombia)** — 33 laga Liga BetPlay + 2 Copa Colombia
  (Alianza Valledupar, Kolombia) BERSAMA 24 laga `Salvadoran Primera Division`
  (Alianza FC, El Salvador). Kedua klub memakai nama yang PERSIS SAMA.
* **cid 739 `Fortaleza FC` (Colombia)** — 143 laga Brasil (Série A 108,
  Série B 33, Copa do Brasil 2) BERSAMA 20 laga `Colombian Primera A`. Di sini
  namanya sudah berbeda di `matches` (`Fortaleza` vs `Fortaleza FC`); yang
  tercampur cuma identitasnya.

MEKANISMENYA, dan kenapa ini bukan sekadar salah ketik: keduanya lahir dari
`espn_match_backfill:ambiguous_exact_prefer_verified` — saat sebuah nama cocok
ke lebih dari satu entitas, backfill memilih entitas yang punya pemetaan
provider TERVERIFIKASI terbanyak. Aturan itu masuk akal untuk memilih di antara
entitas KEMBAR, tapi salah total untuk klub yang genuinely berbeda.

ENTITAS TUJUAN SUDAH ADA DAN KOSONG — jadi ini me-repoint, bukan mencipta:
`cid 341 Alianza FC (El Salvador)` sudah punya `whoscored 4081/slv.1`, dan
`cid 738 Fortaleza (Brazil)` sudah punya `whoscored 2065/bra.1`.

DUA JALUR PERBAIKAN, KARENA DUA KASUSNYA BEDA
---------------------------------------------
* **Fortaleza** cukup dengan memindahkan PEMETAAN PROVIDER. Setelah
  `espn name:Fortaleza`, `espn 6272`, dan `sofascore 2020` pindah ke 738,
  backfill identitas akan me-resolve laga Brasil ke 738 dan laga Kolombia
  (`name:Fortaleza FC`) ke 739 dengan sendirinya. Anchor-nya ID provider —
  doktrin yang sama dengan `team_name_registry`.
* **Alianza** TIDAK BISA diperbaiki lewat pemetaan: 19 sisi Kolombia dan 24 sisi
  Salvador sama-sama jatuh ke `name:Alianza FC`, dan kunci itu unik global.
  Pemisahnya harus LIGA → `team_identity_league_pins.VERIFIED_PINS`, yang dibaca
  di dalam loop backfill sehingga tak bisa ditimpa scrape berikutnya.

`matches` di kedua kasus di-repoint dari daftar pin yang SAMA (satu sumber
kebenaran); pemindahan `team_stats` dan pemetaan provider dieja eksplisit di
bawah karena keduanya tak bisa diturunkan dari nama.

Pemakaian (dari root repo):
    venv/bin/python -m backend.tools.split_conflated_canonical_teams          # dry-run
    venv/bin/python -m backend.tools.split_conflated_canonical_teams --apply
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field

from sqlalchemy import or_

from backend.models.database import (
    Match, SessionLocal, TeamCanonical, TeamProviderId, TeamStats, init_db,
)
from backend.services.team_identity_league_pins import VERIFIED_PINS
from backend.services.team_identity_service import normalize_team_name


@dataclass(frozen=True)
class ProviderMove:
    provider: str
    provider_team_id: str
    from_canonical_team_id: int
    to_canonical_team_id: int
    expected_name: str
    reason: str


@dataclass(frozen=True)
class TeamStatsMove:
    league: str
    from_canonical_team_id: int
    to_canonical_team_id: int
    reason: str


@dataclass(frozen=True)
class ProviderLeagueKeyFix:
    provider: str
    provider_team_id: str
    canonical_team_id: int
    league_key: str
    reason: str


@dataclass(frozen=True)
class Split:
    label: str
    provider_moves: tuple[ProviderMove, ...] = field(default_factory=tuple)
    team_stats_moves: tuple[TeamStatsMove, ...] = field(default_factory=tuple)
    league_key_fixes: tuple[ProviderLeagueKeyFix, ...] = field(default_factory=tuple)


SPLITS: tuple[Split, ...] = (
    Split(
        label="Fortaleza EC (Brasil) keluar dari cid 739 (Fortaleza FC, Kolombia)",
        provider_moves=(
            ProviderMove("espn", "name:Fortaleza", 739, 738, "Fortaleza",
                         "seluruh laga ber-nama `Fortaleza` ada di liga Brasil"),
            ProviderMove("espn", "6272", 739, 738, "Fortaleza",
                         "league_key bra.2"),
            ProviderMove("sofascore", "2020", 739, 738, "Fortaleza",
                         "Sofascore 2020 = Fortaleza EC, roster Brasileirão"),
        ),
        team_stats_moves=(
            TeamStatsMove("Brasileirão Série A", 739, 738, "stats klub Brasil"),
            TeamStatsMove("Brasileirão Série B", 739, 738, "stats klub Brasil"),
        ),
    ),
    Split(
        label="FotMob 8287 (Fortaleza EC, BRASIL) keluar dari cid 1878 (Fortaleza CEIF)",
        # Ditemukan saat menyiapkan merge 739→1878: `GET fotmob/teams?id=8287`
        # mengembalikan `Fortaleza | BRA`, tapi pemetaannya menempel di entitas
        # KOLOMBIA dengan `league_key='Liga BetPlay'`. Kontaminasi yang sama
        # kelasnya dengan dua yang diperbaiki di atas, cuma lewat provider lain.
        # Efek sampingnya nyata: alias `Fortaleza` di 1878 lahir dari pemetaan
        # ini (`fotmob_tier_b_suggest_safe_v1`) dan alias itulah yang membuat
        # entitas Kolombia bisa MENCURI `espn:name:Fortaleza` saat merge.
        provider_moves=(
            ProviderMove("fotmob", "8287", 1878, 738, "Fortaleza",
                         "FotMob 8287 = Fortaleza EC (BRA), terverifikasi via API"),
        ),
    ),
    Split(
        label="Alianza FC (El Salvador) keluar dari cid 340 (Alianza FC, Kolombia)",
        # Tak ada pemetaan provider yang pindah: `whoscored 8648`, `espn 9761`,
        # `fotmob 193029` (country=COL, diverifikasi lewat API) dan
        # `sofascore 504899` semuanya milik klub KOLOMBIA, dan cid 341 sudah
        # punya `whoscored 4081`. `espn name:Alianza FC` SENGAJA tetap di 340
        # (mayoritas pemakainya Kolombia); pemisahannya dikerjakan pin.
        #
        # `league_key` pada `espn:name:Alianza FC` menyatakan `slv.1` padahal
        # pemetaannya menunjuk klub Kolombia. SENGAJA TIDAK DIPERBAIKI: nilainya
        # ditulis ulang `backfill_team_identity_from_espn_matches` dari
        # `match.league_id or match.league` milik match PERTAMA yang kebetulan
        # ditemui untuk nama itu, jadi koreksi apa pun kembali dalam satu scrape
        # (diuji: dikoreksi ke `col.1`, kembali `slv.1` setelah backfill).
        # Untuk kunci sintetis yang memang dipakai DUA liga, kolom ini tak punya
        # jawaban benar — memperbaikinya cuma menciptakan kesan keliru bahwa
        # ambiguitasnya sudah hilang.
    ),
)


def _pin_match_moves(db) -> list[tuple[Match, str, int, int]]:
    """Baris `matches` yang canonical-nya tak sesuai pin. Satu sumber kebenaran."""
    moves: list[tuple[Match, str, int, int]] = []
    for pin in VERIFIED_PINS:
        wanted = normalize_team_name(pin.team_name)
        rows = db.query(Match).filter(Match.league == pin.league).filter(
            or_(Match.home_team == pin.team_name, Match.away_team == pin.team_name)
        ).all()
        for row in rows:
            for side in ("home", "away"):
                if normalize_team_name(getattr(row, f"{side}_team")) != wanted:
                    continue
                current = getattr(row, f"{side}_canonical_team_id")
                if current == pin.canonical_team_id:
                    continue
                moves.append((row, side, current, pin.canonical_team_id))
    return moves


def _guard_targets(db) -> list[str]:
    """Entitas tujuan harus ADA dan tidak berstatus MERGED."""
    problems: list[str] = []
    targets = {pin.canonical_team_id for pin in VERIFIED_PINS}
    for split in SPLITS:
        targets.update(m.to_canonical_team_id for m in split.provider_moves)
        targets.update(m.to_canonical_team_id for m in split.team_stats_moves)
    for cid in sorted(targets):
        team = db.get(TeamCanonical, cid)
        if team is None:
            problems.append(f"cid {cid} TIDAK ADA")
        elif team.status == "MERGED":
            problems.append(f"cid {cid} berstatus MERGED ({team.canonical_name!r})")
    return problems


def run(apply: bool = False) -> dict:
    init_db()
    db = SessionLocal()
    stat = {"provider_moved": 0, "provider_skipped": 0, "team_stats_moved": 0,
            "league_key_fixed": 0, "match_sides_moved": 0, "guard_problems": 0}
    try:
        problems = _guard_targets(db)
        stat["guard_problems"] = len(problems)
        for problem in problems:
            print(f"  TOLAK: entitas tujuan tak layak — {problem}")
        if problems:
            print("\nDibatalkan: perbaiki entitas tujuan dulu.")
            return stat

        for split in SPLITS:
            print(f"\n=== {split.label}")
            for move in split.provider_moves:
                row = db.query(TeamProviderId).filter(
                    TeamProviderId.provider == move.provider,
                    TeamProviderId.provider_team_id == move.provider_team_id,
                ).first()
                if row is None:
                    stat["provider_skipped"] += 1
                    print(f"  SKIP pemetaan {move.provider}:{move.provider_team_id} tak ada")
                    continue
                if int(row.canonical_team_id) != move.from_canonical_team_id:
                    # Dunia sudah bergeser sejak review manual → keputusan lama
                    # tak berlaku. Jangan menulis di atas keadaan yang berbeda.
                    stat["provider_skipped"] += 1
                    print(f"  SKIP {move.provider}:{move.provider_team_id} — "
                          f"cid {row.canonical_team_id} ≠ {move.from_canonical_team_id}")
                    continue
                if normalize_team_name(row.provider_team_name) != normalize_team_name(move.expected_name):
                    stat["provider_skipped"] += 1
                    print(f"  SKIP {move.provider}:{move.provider_team_id} — nama "
                          f"{row.provider_team_name!r} ≠ {move.expected_name!r}")
                    continue
                stat["provider_moved"] += 1
                print(f"  MOVE {move.provider}:{move.provider_team_id} "
                      f"{move.from_canonical_team_id} → {move.to_canonical_team_id}  ({move.reason})")
                if apply:
                    row.canonical_team_id = move.to_canonical_team_id

            for move in split.team_stats_moves:
                rows = db.query(TeamStats).filter(
                    TeamStats.league == move.league,
                    TeamStats.canonical_team_id == move.from_canonical_team_id,
                ).all()
                for row in rows:
                    stat["team_stats_moved"] += 1
                    print(f"  MOVE team_stats #{row.id} {row.team_name!r} "
                          f"{move.league} {row.season} → cid {move.to_canonical_team_id}")
                    if apply:
                        row.canonical_team_id = move.to_canonical_team_id

            for fix in split.league_key_fixes:
                row = db.query(TeamProviderId).filter(
                    TeamProviderId.provider == fix.provider,
                    TeamProviderId.provider_team_id == fix.provider_team_id,
                    TeamProviderId.canonical_team_id == fix.canonical_team_id,
                ).first()
                if row is None or row.league_key == fix.league_key:
                    continue
                stat["league_key_fixed"] += 1
                print(f"  FIX league_key {fix.provider}:{fix.provider_team_id} "
                      f"{row.league_key!r} → {fix.league_key!r}  ({fix.reason})")
                if apply:
                    row.league_key = fix.league_key

        print("\n=== repoint `matches` dari VERIFIED_PINS")
        by_target: dict[tuple[str, int, int | None], int] = {}
        for row, side, current, target in _pin_match_moves(db):
            stat["match_sides_moved"] += 1
            key = (row.league, target, current)
            by_target[key] = by_target.get(key, 0) + 1
            if apply:
                setattr(row, f"{side}_canonical_team_id", target)
        for (league, target, current), n in sorted(by_target.items()):
            print(f"  {league:<30} cid {current} → {target}   sisi={n}")

        if apply:
            db.commit()
        else:
            db.rollback()
        print(f"\n{'DITERAPKAN' if apply else 'DRY-RUN (default)'} — "
              f"pemetaan_provider={stat['provider_moved']} (skip {stat['provider_skipped']}) "
              f"team_stats={stat['team_stats_moved']} league_key={stat['league_key_fixed']} "
              f"sisi_match={stat['match_sides_moved']}")
        if not apply:
            print("Tambahkan --apply untuk menulis.")
        return stat
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--apply", action="store_true", help="tulis ke DB (default: dry-run)")
    args = parser.parse_args()
    run(apply=args.apply)
