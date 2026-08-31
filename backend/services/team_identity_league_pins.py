"""Pin identitas klub per (liga, nama tim) untuk nama yang AMBIGU antar-klub.

MASALAH YANG DITUTUP
--------------------
`backfill_team_identity_from_espn_matches` menetapkan
`Match.{side}_canonical_team_id` dari `resolve_team_by_provider("espn", pid)`
dengan `pid = {side}_team_espn_id or f"name:{nama}"`. Anchor ID provider itu
benar dan tak ambigu — TAPI kolom `*_team_espn_id` sering kosong (mis. liga
ber-label lama yang tak pernah di-scrape ulang, atau slug ESPN yang sudah mati),
sehingga jalur `name:` yang dipakai. Satu `name:<nama>` hanya bisa menunjuk SATU
identitas (unik pada `(provider, provider_team_id)`), jadi begitu dua KLUB
BERBEDA memakai nama yang sama, salah satunya pasti salah.

Terukur 2026-08-31: `Alianza FC` dipakai klub Kolombia (Liga BetPlay + Copa
Colombia) DAN klub El Salvador (Salvadoran Primera Division). 19 sisi Kolombia
dan 24 sisi Salvador sama-sama jatuh ke `name:Alianza FC`. Slug ESPN `slv.1`
membalas HTTP 400 (mati), jadi baris Salvador TAK AKAN PERNAH bisa mendapat
`team_espn_id` — jalur nama itu permanen untuk mereka.

KENAPA PIN, BUKAN PERBAIKAN DATA SAJA
-------------------------------------
`POST /scrape/espn/all` memanggil backfill itu dengan `update_matches=True`
setiap kali, dan loop-nya MENIMPA `canonical_team_id` semua match tanpa syarat.
Memperbaiki baris `matches` secara langsung akan dibatalkan pada scrape
berikutnya. Pin ini dibaca DI DALAM loop tersebut, jadi perbaikannya bertahan.

KENAPA ALLOW-LIST, BUKAN HEURISTIK
-----------------------------------
Doktrin yang sama dengan `merge_split_team_names.VERIFIED_PAIRS`: menebak klub
mana yang dimaksud dari kemiripan nama sudah dua kali menghasilkan positif-palsu
berbahaya di repo ini. Salah menebak di sini berarti riwayat satu klub ditempel
ke klub lain secara permanen dan senyap. Setiap entri di bawah diverifikasi
manual terhadap negara entitas kanonik, pemetaan provider yang sudah ada, dan
liga tempat laganya benar-benar dimainkan.

Pin hanya boleh dipakai untuk nama yang MEMANG ambigu antar-klub. Ia bukan
tempat menambal nama yang cuma berbeda ejaan — itu urusan alias/merge.
"""
from __future__ import annotations

from dataclasses import dataclass

from backend.services.team_identity_service import normalize_team_name


@dataclass(frozen=True)
class TeamLeaguePin:
    league: str
    team_name: str
    canonical_team_id: int
    reason: str


# Diverifikasi manual 2026-08-31.
VERIFIED_PINS: tuple[TeamLeaguePin, ...] = (
    # ── `Alianza FC`: DUA klub, nama identik ────────────────────────────────
    # cid 340 = Kolombia (Alianza Valledupar; whoscored 8648/col.1, espn 9761,
    # fotmob 193029 country=COL, sofascore 504899).
    # cid 341 = El Salvador (whoscored 4081/slv.1) — sebelumnya KOSONG karena
    # 24 laganya tersedot ke 340 lewat `name:Alianza FC`.
    TeamLeaguePin("Salvadoran Primera Division", "Alianza FC", 341,
                  "Alianza FC El Salvador; slug slv.1 mati → tak akan pernah "
                  "punya team_espn_id, jalur nama permanen"),
    TeamLeaguePin("Liga BetPlay", "Alianza FC", 340,
                  "Alianza Valledupar (Kolombia); dipin juga supaya hasilnya "
                  "tak bergantung entitas mana yang kebetulan memiliki "
                  "`name:Alianza FC`"),
    TeamLeaguePin("Copa Colombia", "Alianza FC", 340,
                  "Alianza Valledupar (Kolombia), piala domestik"),

    # ── `Fortaleza`: DUA klub, nama BERBEDA di `matches` ────────────────────
    # Di sini anchor provider sebenarnya sudah cukup (`name:Fortaleza`→738,
    # `name:Fortaleza FC`→739) setelah pemetaan dipindah. Pin ditulis sebagai
    # lapis kedua DAN sebagai satu-satunya sumber kebenaran untuk perbaikan
    # baris `matches` — dua daftar untuk satu konsep adalah kelas bug yang
    # berulang di repo ini. Sifat struktural itu diuji terpisah
    # (`test_brazil_side_resolves_without_any_pin`).
    TeamLeaguePin("Brasileirão Série A", "Fortaleza", 738,
                  "Fortaleza EC (Brasil); cid 739 adalah entitas KOLOMBIA"),
    TeamLeaguePin("Brasileirão Série B", "Fortaleza", 738, "Fortaleza EC (Brasil)"),
    TeamLeaguePin("Copa do Brasil", "Fortaleza", 738, "Fortaleza EC (Brasil)"),
    # cid 739 digabung ke 1878 pada 2026-08-31 (dua identitas untuk satu klub
    # Kolombia). Pin WAJIB ikut dipindah: `resolve_pin` mengembalikan int mentah
    # dan tak mengikuti rantai merge, jadi pin yang masih menunjuk 739 akan
    # mendorong 20 laga ini kembali ke identitas ber-status MERGED setiap
    # backfill — persis kelas kegagalan yang pin ini ada untuk mencegahnya.
    TeamLeaguePin("Colombian Primera A", "Fortaleza FC", 1878,
                  "Fortaleza CEIF (Kolombia) di label liga lama"),
)


def _key(league: str | None, team_name: str | None) -> tuple[str, str]:
    return (str(league or "").strip(), normalize_team_name(team_name or ""))


_PIN_INDEX: dict[tuple[str, str], TeamLeaguePin] = {
    _key(pin.league, pin.team_name): pin for pin in VERIFIED_PINS
}


def resolve_pin(league: str | None, team_name: str | None) -> int | None:
    """Canonical id yang dipin untuk (liga, nama), atau None bila tak ada.

    Nama dinormalisasi (aksen/tanda baca) supaya varian penulisan provider tak
    diam-diam melewati pin; LIGA dicocokkan persis karena label liga adalah
    kunci yang sengaja dipakai membedakan kedua klub.
    """
    pin = _PIN_INDEX.get(_key(league, team_name))
    return pin.canonical_team_id if pin else None


def pins_for_league(league: str) -> tuple[TeamLeaguePin, ...]:
    return tuple(pin for pin in VERIFIED_PINS if pin.league == league)
