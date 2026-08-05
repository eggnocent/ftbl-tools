"""Normalisasi nama tim terbelah di `matches` — dan penjaga agar tak menggabungkan
DUA KLUB BERBEDA.

Konteks (2026-08-05): `form_calculator` dan `dc_ratings` mengunci pada
`Match.home_team`/`away_team` MENTAH, jadi nama sumber yang berganti di tengah
jalan memecah riwayat satu klub jadi dua.

Yang PALING penting di suite ini bukan "rename berhasil" melainkan KONTROL
DISKRIMINATIF-nya: detektor heuristik terbukti menghasilkan positif-palsu
berbahaya (`Guinea-Bissau` vs `Guinea`, `Congo DR` vs `Congo` = negara berbeda;
`Club Brugge` vs `Cercle Brugge` = klub berbeda). Tanpa test penolakan di bawah,
implementasi "gabungkan apa saja yang namanya mirip" juga lolos hijau — dan
mencemari form/H2H/λ secara permanen dan senyap.
"""
import sys
import os
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, HeadToHead
from backend.tools import merge_split_team_names as M


LG = "Liga Uji"
BASE = datetime(2026, 1, 10, 18, 0)


@pytest.fixture()
def db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng)()


def _add(db, mid, home, away, day, league=LG):
    db.add(Match(id=mid, sofascore_id=f"m{mid}", home_team=home, away_team=away,
                 league=league, match_date=BASE + timedelta(days=day), status="finished",
                 home_score=1, away_score=0))


def _seed_split(db, old="Lama FC", new="Baru", n_old=6, n_new=2):
    """Satu klub, dua nama, rentang waktu BERURUTAN (pola nyata di produksi)."""
    mid = 1
    for i in range(n_old):
        _add(db, mid, old, f"Lawan{i}", i * 7); mid += 1
    for i in range(n_new):
        _add(db, mid, new, f"Lawan{i}", 100 + i * 7); mid += 1
    db.commit()
    return old, new


def _run(db, pairs, apply):
    """Jalankan tool terhadap session uji, dengan allow-list yang di-inject."""
    orig_pairs, orig_session = M.VERIFIED_PAIRS, M.SessionLocal
    M.VERIFIED_PAIRS = pairs
    M.SessionLocal = lambda: db
    orig_init = M.init_db
    M.init_db = lambda: None
    try:
        return M.run(apply=apply)
    finally:
        M.VERIFIED_PAIRS, M.SessionLocal, M.init_db = orig_pairs, orig_session, orig_init


def _names(db):
    return sorted({n for m in db.query(Match).all() for n in (m.home_team, m.away_team)})


# ── KONTROL DISKRIMINATIF: yang HARUS ditolak ────────────────────────────────

def test_rejects_pair_that_faced_each_other(db):
    """`Guinea-Bissau` vs `Guinea`: dua entitas berbeda yang pernah bertanding.
    Tanpa test ini, penggabungan dua negara/klub berbeda lolos diam-diam."""
    _seed_split(db)
    _add(db, 90, "Lama FC", "Baru", 200)          # saling berhadapan
    db.commit()
    ok, why, _ = M.check_pair(db, LG, "Lama FC", "Baru", "league")
    assert not ok and "berhadapan" in why


def test_rejects_overlapping_dates(db):
    """Dua tim yang main di tanggal SAMA adalah dua tim paralel, bukan satu klub
    yang berganti nama."""
    _seed_split(db)
    _add(db, 91, "Baru", "LawanX", 0)             # tanggal sama dengan laga nama lama
    db.commit()
    ok, why, _ = M.check_pair(db, LG, "Lama FC", "Baru", "league")
    assert not ok and "tumpang tindih" in why


def test_rejects_when_rename_would_duplicate_fixture(db):
    _seed_split(db, n_old=2, n_new=0)
    _add(db, 92, "Baru", "Lawan0", 0 + 500)
    # fixture identik setelah rename (lawan & tanggal sama dengan laga nama lama)
    _add(db, 93, "Baru", "Lawan0", 0)
    db.query(Match).filter(Match.id == 93).update({Match.match_date: BASE})
    db.commit()
    ok, why, _ = M.check_pair(db, LG, "Lama FC", "Baru", "league")
    assert not ok and ("tumpang tindih" in why or "menabrak" in why)


def test_skips_when_old_name_absent(db):
    """Idempotensi: setelah diterapkan, nama lama hilang → SKIP, bukan error."""
    _seed_split(db, n_old=0, n_new=3)
    ok, why, _ = M.check_pair(db, LG, "Lama FC", "Baru", "league")
    assert not ok and "SKIP" in why


# ── Perilaku yang benar ──────────────────────────────────────────────────────

def test_dry_run_writes_nothing(db):
    old, new = _seed_split(db)
    before = _names(db)
    _run(db, [(LG, old, new, "league")], apply=False)
    assert _names(db) == before


def test_apply_unifies_history_under_new_name(db):
    old, new = _seed_split(db, n_old=6, n_new=2)
    _run(db, [(LG, old, new, "league")], apply=True)
    assert old not in _names(db)
    n = db.query(Match).filter((Match.home_team == new) | (Match.away_team == new)).count()
    assert n == 8, "seluruh riwayat harus berada di bawah SATU nama"


def test_apply_is_idempotent(db):
    old, new = _seed_split(db)
    _run(db, [(LG, old, new, "league")], apply=True)
    snapshot = _names(db)
    changed = _run(db, [(LG, old, new, "league")], apply=True)
    assert changed == 0 and _names(db) == snapshot


def test_direction_is_old_to_new_not_reverse(db):
    """Arah wajib LAMA→BARU: nama BARU yang dipakai scrape masuk, jadi arah
    sebaliknya akan dibatalkan sendiri oleh scrape berikutnya."""
    old, new = _seed_split(db)
    _run(db, [(LG, old, new, "league")], apply=True)
    assert new in _names(db) and old not in _names(db)


def test_league_scope_leaves_other_competitions_alone(db):
    _seed_split(db)
    _add(db, 80, "Lama FC", "LawanZ", 300, league="Liga Lain")
    db.commit()
    _run(db, [(LG, "Lama FC", "Baru", "league")], apply=True)
    other = db.query(Match).filter(Match.id == 80).first()
    assert other.home_team == "Lama FC", "scope liga tak boleh bocor ke kompetisi lain"


def test_global_scope_covers_all_competitions(db):
    """Timnas main di banyak kompetisi — rename per-liga justru MENAMBAH pecahan."""
    _seed_split(db)
    _add(db, 81, "Lama FC", "LawanZ", 300, league="FIFA Friendlies")
    db.commit()
    _run(db, [(LG, "Lama FC", "Baru", "global")], apply=True)
    other = db.query(Match).filter(Match.id == 81).first()
    assert other.home_team == "Baru"


def test_head_to_head_is_normalized_too(db):
    old, new = _seed_split(db)
    db.add(HeadToHead(home_team=old, away_team="LawanQ", match_date=BASE,
                      home_score=2, away_score=1))
    db.commit()
    _run(db, [(LG, old, new, "league")], apply=True)
    assert db.query(HeadToHead).filter(HeadToHead.home_team == new).count() == 1


def test_away_side_renamed_as_well(db):
    _add(db, 1, "LawanA", "Lama FC", 0)
    _add(db, 2, "LawanB", "Lama FC", 7)
    _add(db, 3, "LawanC", "Lama FC", 14)
    _add(db, 4, "Baru", "LawanD", 100)
    _add(db, 5, "Baru", "LawanE", 107)
    _add(db, 6, "Baru", "LawanF", 114)
    db.commit()
    _run(db, [(LG, "Lama FC", "Baru", "league")], apply=True)
    assert db.query(Match).filter(Match.away_team == "Baru").count() == 3


# ── Kontrak allow-list ───────────────────────────────────────────────────────

def test_shipped_pairs_are_wellformed():
    seen = set()
    for entry in M.VERIFIED_PAIRS:
        assert len(entry) == 4, "wajib (liga, lama, baru, scope)"
        league, old, new, scope = entry
        assert scope in ("league", "global")
        assert old != new
        assert (league, old) not in seen, "satu nama lama tak boleh dipetakan dua kali"
        seen.add((league, old))


def test_national_team_pairs_are_global_scope():
    """Regresi yang mudah terjadi: menambahkan pasangan timnas dengan scope
    'league' akan menyatukan satu kompetisi sambil MEMECAH sisanya."""
    from backend.scraper.espn import NT_COMPETITIONS
    for league, old, new, scope in M.VERIFIED_PAIRS:
        if league in NT_COMPETITIONS:
            assert scope == "global", f"{old}→{new} di {league} harus scope global"
