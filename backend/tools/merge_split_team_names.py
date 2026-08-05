"""Satukan SATU klub yang tersimpan di bawah DUA nama di tabel `matches`.

Masalahnya bukan tabel identitas. `form_calculator` dan `dc_ratings` mengunci pada
`Match.home_team`/`away_team` MENTAH (bukan `canonical_team_id`, walau kolom itu
terisi 99,2%), jadi nama yang berganti di tengah jalan memecah riwayat satu klub:
form L5 dihitung dari sisa yang sedikit, dan MLE Dixon-Coles membangun DUA node
untuk satu tim. Terukur 2026-08-05: 107 pasangan di 33 liga, semuanya NOL tumpang
tindih tanggal — nama di sumber berganti di satu titik waktu.

Kenapa menormalisasi NAMA dan bukan me-refactor konsumen ke `canonical_team_id`:
satu perubahan data memperbaiki SEMUA konsumen berbasis-nama sekaligus (form,
DC-ratings, H2H, goal-streak, venue-form, BTTS/AH rate) tanpa harus menemukan
setiap pemanggil — dan "ada satu konsumen lagi yang terlewat" adalah kelas bug
yang berulang di repo ini. Refactor ke identitas tetap pekerjaan yang benar,
tapi terpisah.

KENAPA ADA ALLOW-LIST DAN BUKAN DETEKSI OTOMATIS
------------------------------------------------
Detektor heuristik menghasilkan positif-palsu yang BERBAHAYA: `Guinea-Bissau` vs
`Guinea` dan `Congo DR` vs `Congo` adalah NEGARA BERBEDA; `Club Brugge` vs
`Cercle Brugge`, `FC Seoul` vs `Seoul E-Land` adalah KLUB BERBEDA. Uji tanggal
tak menangkapnya karena sampelnya kecil. Menggabungkan dua klub berbeda mencemari
form, H2H, dan λ secara permanen dan senyap.

Karena itu `--detect` hanya MELAPORKAN kandidat; penerapan HANYA dari
`VERIFIED_PAIRS` yang sudah diperiksa satu per satu.

Pemakaian (dari root repo):
    venv/bin/python -m backend.tools.merge_split_team_names            # dry-run
    venv/bin/python -m backend.tools.merge_split_team_names --apply
    venv/bin/python -m backend.tools.merge_split_team_names --detect   # cari kandidat baru
"""
from __future__ import annotations

import argparse
import re
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher

from sqlalchemy import or_

from backend.models.database import SessionLocal, Match, HeadToHead, init_db
from backend.scraper.espn import NT_COMPETITIONS

# (kompetisi, nama LAMA, nama BARU, scope)
#
# Arah selalu LAMA → BARU, dengan BARU = nama yang dipakai scrape yang MASUK
# sekarang (rentang tanggalnya paling akhir). Menormalisasi ke arah sebaliknya
# akan dibatalkan sendiri oleh scrape berikutnya.
#
# scope "league" untuk klub. Timnas WAJIB "global": satu timnas main di banyak
# kompetisi (Bosnia ada di Nations League, WC Qualifiers, dan Friendlies), jadi
# rename per-liga justru MENAMBAH pecahan alih-alih menyatukan.
#
# Batch 1 (2026-08-05) — 13 pasangan KRITIS: nama barunya punya fixture mendatang
# TAPI < 5 laga selesai, sehingga form L5 tak mungkin terisi penuh.
VERIFIED_PAIRS: list[tuple[str, str, str, str]] = [
    ("La Liga 2",                   "CD Tenerife",            "Tenerife",             "league"),
    ("La Liga 2",                   "CD Eldense",             "Eldense",              "league"),
    ("Eredivisie",                  "Willem II Tilburg",      "Willem II",            "league"),
    ("Scottish Premiership",        "St. Johnstone",          "St Johnstone",         "league"),
    ("Serie B",                     "Südtirol",               "Sudtirol",             "league"),
    ("Danish Superliga",            "Lyngby",                 "Lyngby Boldklub",      "league"),
    ("Liga BetPlay",                "Boyacá Chicó",           "Boyacá Chicó FC",      "league"),
    ("Liga BetPlay",                "Bucaramanga",            "Atlético Bucaramanga", "league"),
    ("Liga BetPlay",                "Llaneros",               "Llaneros FC",          "league"),
    ("Venezuelan Primera División", "Deportivo Rayo Zuliano", "Rayo Zuliano",         "league"),
    ("Venezuelan Primera División", "Zamora",                 "Zamora FC",            "league"),
    ("UEFA Nations League",         "Bosnia and Herzegovina", "Bosnia-Herzegovina",   "global"),
    ("CONCACAF Nations League",     "Curacao",                "Curaçao",              "global"),

# Batch 2 (2026-08-05) — sisa pasangan: form-nya sudah cukup TAPI node MLE
# Dixon-Coles masih terbelah (satu klub = dua tim di fit λ). Diturunkan dari
#  lalu diperiksa satu per satu; LIMA DITOLAK dan dicatat di sini
# supaya tak diusulkan lagi oleh detektor berikutnya:
#   Club Brugge   vs Cercle Brugge KSV  → dua KLUB berbeda dari kota yang sama
#   FC Seoul      vs Seoul E-Land FC    → dua KLUB berbeda dari kota yang sama
#   Guinea-Bissau vs Guinea             → dua NEGARA berbeda
#   Congo DR      vs Congo              → dua NEGARA berbeda
#   Henan FC vs Henan Songshan Longmen  → rantai 3 nama; keduanya dipetakan
#                                         LANGSUNG ke nama terbaru ("Henan")
    ("Austrian Bundesliga",         "FC Blau Weiss Linz",               "FC Blau-Weiß Linz",        "league"),
    ("Austrian Bundesliga",         "Grazer AK 1902",                   "Grazer AK",                "league"),
    ("Austrian Bundesliga",         "LASK",                             "LASK Linz",                "league"),
    ("Austrian Bundesliga",         "WSG Tirol",                        "WSG Swarovski Tirol",      "league"),
    ("Austrian Bundesliga",         "Wolfsberger AC",                   "Wolfsberger",              "league"),
    ("Brasileirão Série A",         "Athletico",                        "Athletico-PR",             "league"),
    ("Chinese Super League",        "Dalian Yingbo FC",                 "Dalian Yingbo",            "league"),
    ("Chinese Super League",        "Henan FC",                         "Henan",                    "league"),
    ("Chinese Super League",        "Henan Songshan Longmen",           "Henan",                    "league"),
    ("Chinese Super League",        "Zhejiang",                         "Zhejiang Professional FC", "league"),
    ("Colombian Primera B",         "Envigado",                         "Envigado FC",              "league"),
    ("Colombian Primera B",         "Tigres",                           "Tigres FC",                "league"),
    ("Danish Superliga",            "FC København",                     "F.C. København",           "league"),
    ("Danish Superliga",            "Vejle",                            "Vejle Boldklub",           "league"),
    ("Eerste Divisie",              "Jong AZ Alkmaar",                  "Jong AZ",                  "league"),
    ("Eerste Divisie",              "Jong PSV Eindhoven",               "Jong PSV",                 "league"),
    ("Eliteserien",                 "Aalesunds FK",                     "Aalesund",                 "league"),
    ("Eliteserien",                 "Bodø/Glimt",                       "Bodo/Glimt",               "league"),
    ("Eliteserien",                 "Fredrikstad FK",                   "Fredrikstad",              "league"),
    ("Eliteserien",                 "Lillestrøm SK",                    "Lillestrom",               "league"),
    ("Eliteserien",                 "Molde FK",                         "Molde",                    "league"),
    ("Eliteserien",                 "Rosenborg BK",                     "Rosenborg",                "league"),
    ("Eliteserien",                 "Sandefjord Fotball",               "Sandefjord",               "league"),
    ("Eliteserien",                 "Sarpsborg 08",                     "Sarpsborg FK",             "league"),
    ("Eliteserien",                 "Tromsø IL",                        "Tromso",                   "league"),
    ("Eliteserien",                 "Vålerenga IF",                     "Vålerenga",                "league"),
    ("La Liga",                     "Deportivo Alavés",                 "Alavés",                   "league"),
    ("La Liga",                     "FC Barcelona",                     "Barcelona",                "league"),
    ("La Liga",                     "Girona FC",                        "Girona",                   "league"),
    ("La Liga 2",                   "Albacete Balompié",                "Albacete",                 "league"),
    ("La Liga 2",                   "Burgos Club de Fútbol",            "Burgos",                   "league"),
    ("La Liga 2",                   "CD Castellón",                     "Castellón",                "league"),
    ("La Liga 2",                   "Málaga CF",                        "Málaga",                   "league"),
    ("League Two",                  "Barrow AFC",                       "Barrow",                   "league"),
    ("Liga 1 Peru",                 "Alianza Atlético de Sullana",      "Alianza Atlético",         "league"),
    ("Liga 1 Peru",                 "CD Juan Pablo II",                 "Juan Pablo II",            "league"),
    ("Liga 1 Peru",                 "Cienciano",                        "Cienciano del Cusco",      "league"),
    ("Liga 1 Peru",                 "Club Atlético Grau",               "Atlético Grau",            "league"),
    ("Liga 1 Peru",                 "Club Sporting Cristal",            "Sporting Cristal",         "league"),
    ("Liga 1 Peru",                 "Los Chankas CYC",                  "Los Chankas",              "league"),
    ("Liga 1 Peru",                 "Universidad Técnica de Cajamarca", "FC Cajamarca",             "league"),
    ("Liga 1 Peru",                 "Universitario de Deportes",        "Universitario",            "league"),
    ("LigaPro Ecuador",             "Barcelona SC Guayaquil",           "Barcelona SC",             "league"),
    ("LigaPro Ecuador",             "Libertad",                         "Libertad (Ecuador)",       "league"),
    ("LigaPro Ecuador",             "Manta FC",                         "Manta F.C.",               "league"),
    ("LigaPro Ecuador",             "Mushuc Runa SC",                   "Mushuc Runa",              "league"),
    ("LigaPro Ecuador",             "Orense SC",                        "Orense",                   "league"),
    ("MLS",                         "Atlanta United",                   "Atlanta United FC",        "league"),
    ("MLS",                         "Chicago Fire",                     "Chicago Fire FC",          "league"),
    ("MLS",                         "Houston Dynamo",                   "Houston Dynamo FC",        "league"),
    ("MLS",                         "Minnesota United",                 "Minnesota United FC",      "league"),
    ("MLS",                         "New York Red Bulls",               "Red Bull New York",        "league"),
    ("MLS",                         "St.Louis City",                    "St. Louis CITY SC",        "league"),
    ("Paraguayan Primera División", "Guarani",                          "Guaraní",                  "league"),
    ("Paraguayan Primera División", "Nacional",                         "Nacional Asunción",        "league"),
    ("Paraguayan Primera División", "Trinidense",                       "Sportivo Trinidense",      "league"),
    ("Premier League",              "Liverpool FC",                     "Liverpool",                "league"),
    ("Premier League",              "Wolverhampton",                    "Wolverhampton Wanderers",  "league"),
    ("Romanian Superliga",          "FC Dinamo București",              "Dinamo Bucuresti",         "league"),
    ("Romanian Superliga",          "FC Rapid București",               "Rapid Bucuresti",          "league"),
    ("Salvadoran Primera Division", "Aguila",                           "Águila",                   "league"),
    ("Serie A",                     "SSC Napoli",                       "Napoli",                   "league"),
    ("Super League",                "APO Levadiakos",                   "Levadiakos",               "league"),
    ("Super League",                "APS Atromitos Athinon",            "Atromitos",                "league"),
    ("Super League",                "Aris Thessaloniki",                "Aris",                     "league"),
    ("Super League",                "GFS Panetolikos",                  "Panetolikos",              "league"),
    ("Super League",                "MGS Panserraikos",                 "Panserraikos FC",          "league"),
    ("Super League",                "Olympiacos FC",                    "Olympiacos",               "league"),
    ("Super League",                "PAOK",                             "PAOK Salonika",            "league"),
    ("Super League",                "Panathinaikos FC",                 "Panathinaikos",            "league"),
    ("SuperLiga",                   "OFK Beograd Mozzart Bet",          "OFK Beograd",              "league"),
    ("Süper Lig",                   "Başakşehir FK",                    "Istanbul Basaksehir",      "league"),
    ("Süper Lig",                   "Beşiktaş JK",                      "Besiktas",                 "league"),
    ("Süper Lig",                   "Eyüpspor",                         "Eyupspor",                 "league"),
    ("Süper Lig",                   "Fenerbahçe",                       "Fenerbahce",               "league"),
    ("Süper Lig",                   "Göztepe",                          "Goztepe",                  "league"),
    ("Süper Lig",                   "Kasımpaşa",                        "Kasimpasa",                "league"),
    ("Süper Lig",                   "Çaykur Rizespor",                  "Caykur Rizespor",          "league"),
    ("Uruguayan Primera",           "CA Cerro",                         "Cerro",                    "league"),
    ("Uruguayan Primera",           "Juventud de Las Piedras",          "Juventud",                 "league"),
    ("Uruguayan Primera",           "Liverpool UY",                     "Liverpool",                "league"),
    ("Uruguayan Primera",           "Montevideo Wanderers",             "Wanderers",                "league"),
    ("Uruguayan Primera",           "Racing de Montevideo",             "Racing (Montevideo)",      "league"),
    ("Venezuelan Primera División", "Anzoátegui FC",                    "Academia Anzoátegui",      "league"),
    ("Venezuelan Primera División", "Carabobo FC",                      "Carabobo",                 "league"),
    ("Venezuelan Primera División", "Caracas F.C.",                     "Caracas FC",               "league"),
    ("Venezuelan Primera División", "Metropolitanos",                   "Metropolitanos FC",        "league"),
    ("Venezuelan Primera División", "Monagas",                          "Monagas SC",               "league"),
    ("Venezuelan Primera División", "Portuguesa FC",                    "Portuguesa",               "league"),
]

_NOISE = {"fc", "cf", "sc", "ac", "ca", "cd", "adc", "afc", "sk", "fk", "if", "il", "bk",
          "nk", "hnk", "gnk", "ks", "rc", "us", "ud", "sd", "sv", "club", "de", "del",
          "the", "calcio", "futbol", "football"}


def _toks(name: str) -> set[str]:
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return {t for t in re.split(r"[^a-z0-9]+", s) if t and t not in _NOISE}


def _scope_filter(league: str, scope: str):
    return [] if scope == "global" else [Match.league == league]


def check_pair(db, league: str, old: str, new: str, scope: str) -> tuple[bool, str, dict]:
    """Uji pembeda. Menolak apa pun yang bisa jadi DUA klub berbeda."""
    f = _scope_filter(league, scope)

    faced = db.query(Match).filter(
        *f, or_((Match.home_team == old) & (Match.away_team == new),
                (Match.home_team == new) & (Match.away_team == old))).count()
    if faced:
        return False, f"TOLAK: pernah saling berhadapan ({faced}×) → dua klub", {}

    def _dates(name):
        rows = db.query(Match.match_date).filter(
            *f, or_(Match.home_team == name, Match.away_team == name)).all()
        return {r[0].date() for r in rows if r[0]}

    d_old, d_new = _dates(old), _dates(new)
    if not d_old:
        return False, "SKIP: nama lama tak ada (sudah dinormalisasi?)", {}
    overlap = d_old & d_new
    if overlap:
        return False, (f"TOLAK: {len(overlap)} tanggal tumpang tindih → dua tim paralel, "
                       f"bukan pergantian nama"), {}

    # Rename tak boleh melahirkan dua baris identik (liga, home, away, tanggal).
    keys_new = {(m.league, m.home_team, m.away_team, m.match_date.date() if m.match_date else None)
                for m in db.query(Match).filter(
                    *f, or_(Match.home_team == new, Match.away_team == new)).all()}
    collide = 0
    for m in db.query(Match).filter(*f, or_(Match.home_team == old, Match.away_team == old)).all():
        h = new if m.home_team == old else m.home_team
        a = new if m.away_team == old else m.away_team
        if (m.league, h, a, m.match_date.date() if m.match_date else None) in keys_new:
            collide += 1
    if collide:
        return False, f"TOLAK: {collide} baris akan menabrak fixture yang sudah ada", {}

    return True, "aman", {"matches": len(d_old), "dates_old": len(d_old), "dates_new": len(d_new)}


def run(apply: bool = False) -> int:
    init_db()
    db = SessionLocal()
    changed = 0
    try:
        print(f"{'KOMPETISI':<28}{'LAMA':<26}{'BARU':<24}{'scope':<8}{'match':>6}{'h2h':>5}  status")
        print("-" * 112)
        for league, old, new, scope in VERIFIED_PAIRS:
            ok, why, _ = check_pair(db, league, old, new, scope)
            f = _scope_filter(league, scope)
            n_home = db.query(Match).filter(*f, Match.home_team == old).count()
            n_away = db.query(Match).filter(*f, Match.away_team == old).count()
            n_h2h = db.query(HeadToHead).filter(
                or_(HeadToHead.home_team == old, HeadToHead.away_team == old)).count()
            print(f"{league:<28}{old:<26}{new:<24}{scope:<8}{n_home + n_away:>6}{n_h2h:>5}  {why}")
            if not ok or not apply:
                continue
            db.query(Match).filter(*f, Match.home_team == old).update(
                {Match.home_team: new}, synchronize_session=False)
            db.query(Match).filter(*f, Match.away_team == old).update(
                {Match.away_team: new}, synchronize_session=False)
            # H2H tak punya kolom league → selalu global; nama tim di situ absolut.
            db.query(HeadToHead).filter(HeadToHead.home_team == old).update(
                {HeadToHead.home_team: new}, synchronize_session=False)
            db.query(HeadToHead).filter(HeadToHead.away_team == old).update(
                {HeadToHead.away_team: new}, synchronize_session=False)
            changed += n_home + n_away
        if apply:
            db.commit()
            print(f"\nDITERAPKAN: {changed} baris `matches` dinormalisasi.")
        else:
            print("\nDRY-RUN (default). Tambahkan --apply untuk menulis.")
        return changed
    finally:
        db.close()


def detect(min_matches: int = 3) -> None:
    """Cari kandidat BARU. Hanya melaporkan — tak pernah menerapkan."""
    db = SessionLocal()
    try:
        by_league: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
        faced: set[tuple[str, str, str]] = set()
        for m in db.query(Match.league, Match.home_team, Match.away_team, Match.match_date).all():
            lg, h, a, d = m
            if d:
                by_league[lg][h].add(d.date())
                by_league[lg][a].add(d.date())
            faced.add((lg, h, a))
            faced.add((lg, a, h))

        known = {(lg, o, n) for lg, o, n, _ in VERIFIED_PAIRS}
        found = 0
        for lg, names in by_league.items():
            ns = sorted(names)
            for i, a in enumerate(ns):
                for b in ns[i + 1:]:
                    ta, tb = _toks(a), _toks(b)
                    if not ta or not tb:
                        continue
                    if not (ta <= tb or tb <= ta):
                        if SequenceMatcher(None, " ".join(sorted(ta)),
                                           " ".join(sorted(tb))).ratio() < 0.88:
                            continue
                    if (lg, a, b) in faced or names[a] & names[b]:
                        continue
                    if len(names[a]) < min_matches or len(names[b]) < min_matches:
                        continue
                    old, new = (a, b) if min(names[a]) < min(names[b]) else (b, a)
                    if (lg, old, new) in known:
                        continue
                    nt = " [NT: butuh scope=global]" if lg in NT_COMPETITIONS else ""
                    print(f"  {lg:<26}{old:<30}({len(names[old]):>3}) → "
                          f"{new:<28}({len(names[new]):>3}){nt}")
                    found += 1
        print(f"\n{found} kandidat BELUM terverifikasi. Periksa SATU PER SATU sebelum "
              f"menambahkannya ke VERIFIED_PAIRS — positif-palsu di sini menggabungkan "
              f"dua klub berbeda secara permanen.")
    finally:
        db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="tulis ke DB (default: dry-run)")
    p.add_argument("--detect", action="store_true", help="laporkan kandidat baru, tak menulis")
    args = p.parse_args()
    if args.detect:
        detect()
    else:
        run(apply=args.apply)
