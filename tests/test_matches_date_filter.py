"""Window tanggal `GET /api/matches` — arahnya mengikuti status.

Bug yang ditutup (dilaporkan dari UI 2026-08-05): filter tanggal hanya dipasang
untuk `status == "scheduled"`, sehingga tab "Selesai" dan "Semua" MENGABAIKAN
`days_ahead`/`days_from` sepenuhnya dan mengembalikan seluruh isi tabel — memilih
"Hari ini" tetap memuat puluhan ribu pertandingan.

Semantik yang dijaga suite ini: `days_ahead` = "jendela N hari", arahnya
  scheduled → N hari KE DEPAN | finished → N hari KE BELAKANG | semua → gabungan
sehingga "3 Hari"+Akan Datang dan "3 Hari"+Selesai simetris.
"""
import sys
import os
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.api import routes
from backend.api.routes import get_matches, _now_wib


@pytest.fixture()
def db(monkeypatch):
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    s = sessionmaker(bind=eng)()
    today = _now_wib().replace(hour=12, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(routes, "_now_wib", lambda: today)
    rows = [
        # (offset hari, status, skor)
        (-10, "finished", (2, 1)),
        (-5,  "finished", (1, 1)),
        (-2,  "finished", (3, 0)),
        (0,   "finished", (1, 0)),     # hari ini, sudah main
        (0,   "scheduled", None),      # hari ini, belum main
        (1,   "scheduled", None),      # besok
        (2,   "scheduled", None),
        (6,   "scheduled", None),
        (20,  "scheduled", None),
    ]
    for i, (off, st, score) in enumerate(rows, start=1):
        match_time = today + timedelta(hours=1) if st == "scheduled" and off == 0 else today + timedelta(days=off)
        s.add(Match(
            id=i, sofascore_id=f"m{i}", home_team=f"H{i}", away_team=f"A{i}",
            match_date=match_time, league="Liga Uji",
            status=st,
            home_score=score[0] if score else None,
            away_score=score[1] if score else None,
        ))
    s.commit()
    return s


def _ids(db, **kw):
    kw.setdefault("league", "Liga Uji")
    return {m["id"] for m in get_matches(db=db, **kw)}


# ─── Bug utama: "Selesai" dulu mengabaikan filter tanggal ─────────────────────

def test_finished_today_returns_only_today(db):
    """Kasus persis yang dilaporkan: Hari ini + Selesai memuat SEMUA pertandingan."""
    got = _ids(db, status="finished", days_ahead=1, days_from=0)
    assert got == {4}, got


def test_finished_respects_window_size(db):
    """N hari KE BELAKANG, berakhir hari ini."""
    assert _ids(db, status="finished", days_ahead=3, days_from=0) == {3, 4}
    assert _ids(db, status="finished", days_ahead=7, days_from=0) == {2, 3, 4}
    assert _ids(db, status="finished", days_ahead=30, days_from=0) == {1, 2, 3, 4}


def test_finished_is_not_unbounded(db):
    """Kontrol diskriminatif: tanpa fix, ketiga window di atas mengembalikan
    himpunan yang SAMA (semua finished) sehingga test bisa lolos palsu."""
    kecil = _ids(db, status="finished", days_ahead=1, days_from=0)
    besar = _ids(db, status="finished", days_ahead=30, days_from=0)
    assert kecil < besar, "window kecil harus BENAR-BENAR lebih sempit"


# ─── Arah window per status ──────────────────────────────────────────────────

def test_scheduled_looks_forward(db):
    # "Hari ini" = HANYA hari ini; besok tidak ikut (window half-open [t, t+1)).
    assert _ids(db, status="scheduled", days_ahead=1, days_from=0) == {5}
    assert _ids(db, status="scheduled", days_ahead=3, days_from=0) == {5, 6, 7}
    assert 9 in _ids(db, status="scheduled", days_ahead=30, days_from=0)


def test_scheduled_excludes_kickoffs_already_past(db):
    db.add(Match(id=998, sofascore_id="stale", home_team="Hs", away_team="As",
                 match_date=routes._now_wib() - timedelta(minutes=1), league="Liga Uji",
                 status="scheduled"))
    db.commit()
    assert 998 not in _ids(db, status="scheduled", days_ahead=1, days_from=0)


def test_window_boundary_is_exclusive(db):
    """Laga tepat pukul 00:00 tidak boleh muncul di DUA filter sekaligus.
    Versi lama memakai `<=` sehingga tanggal batas terhitung dua kali."""
    from datetime import timedelta as _td
    midnight = (_now_wib().replace(hour=0, minute=0, second=0, microsecond=0) + _td(days=1))
    db.add(Match(id=999, sofascore_id="mid", home_team="Hx", away_team="Ax",
                 match_date=midnight, league="Liga Uji", status="scheduled"))
    db.commit()
    hari_ini = _ids(db, status="scheduled", days_ahead=1, days_from=0)
    besok    = _ids(db, status="scheduled", days_ahead=1, days_from=1)
    assert 999 not in hari_ini, "laga 00:00 besok bocor ke filter 'Hari ini'"
    assert 999 in besok
    assert not (hari_ini & besok), "dua filter tak boleh tumpang tindih"


def test_all_status_covers_both_directions(db):
    """"Semua" = gabungan: ada hasil lampau DAN jadwal mendatang."""
    got = _ids(db, status="", days_ahead=3, days_from=0)
    assert 3 in got and 4 in got, "sisi lampau hilang"
    assert 5 in got and 7 in got, "sisi mendatang hilang"
    assert 1 not in got, "10 hari lalu harusnya di luar window 3 hari"


def test_besok_finished_is_empty_and_that_is_correct(db):
    """"Besok"+Selesai menghasilkan window di masa depan → kosong. Itu jawaban
    yang BENAR (pertandingan besok belum bisa selesai), bukan bug."""
    assert _ids(db, status="finished", days_ahead=1, days_from=1) == set()


def test_kemarin_finished_targets_yesterday_only(db):
    yesterday = routes._now_wib() - timedelta(days=1)
    db.add(Match(
        id=100, sofascore_id="yesterday", home_team="Hy", away_team="Ay",
        match_date=yesterday, league="Liga Uji", status="finished",
        home_score=2, away_score=0,
    ))
    db.commit()
    assert _ids(db, status="finished", days_ahead=1, days_from=-1) == {100}


def test_days_from_shifts_window(db):
    """"Besok"+Akan Datang hanya besok, bukan hari ini."""
    got = _ids(db, status="scheduled", days_ahead=1, days_from=1)
    assert 6 in got and 5 not in got


# ─── Urutan & limit ──────────────────────────────────────────────────────────

def test_finished_sorted_newest_first(db):
    rows = get_matches(db=db, league="Liga Uji", status="finished", days_ahead=30)
    dates = [r["match_date"] for r in rows]
    assert dates == sorted(dates, reverse=True), "hasil terkini harus di atas"


def test_scheduled_sorted_soonest_first(db):
    rows = get_matches(db=db, league="Liga Uji", status="scheduled", days_ahead=30)
    dates = [r["match_date"] for r in rows]
    assert dates == sorted(dates), "jadwal terdekat harus di atas"


def test_limit_is_applied(db):
    """`limit` dikirim manual.vue & TourOverlay.vue tapi dulu TIDAK ada di
    signature — diam-diam diabaikan, jadi mereka menarik seluruh hasil untuk
    mengambil satu baris."""
    assert len(get_matches(db=db, league="Liga Uji", status="finished",
                           days_ahead=30, limit=2)) == 2


def test_limit_none_returns_all(db):
    assert len(get_matches(db=db, league="Liga Uji", status="finished",
                           days_ahead=30)) == 4
