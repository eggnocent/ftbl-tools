"""Batch match-stats: pakai id yang SUDAH tersimpan, dan jangan mengunci kegagalan.

Dua bug yang ditutup (2026-08-05, ketemu saat menguji Arabian Gulf League):

1. `batch_fetch_match_stats` MEMBUANG `Match.sofascore_id` lalu menemukan ulang
   event lewat pencocokan nama+tanggal. Untuk liga yang pencarian namanya
   meleset, hasilnya nol statistik — padahal id yang benar sudah ada di DB dan
   memang mengembalikan 121 item saat dipanggil langsung.

2. Endpoint menulis baris `MatchStatistics` KOSONG sebagai penanda "sudah
   dicoba" bahkan ketika resolusinya GAGAL. Karena `already_done` men-skip match
   yang punya baris, kegagalan sementara jadi penguncian PERMANEN.

Kontrol diskriminatif yang WAJIB ada: `test_verify_rejects_event_of_another_match`
dan `test_row_is_written_when_fetch_succeeded_without_xg`. Tanpa yang pertama,
implementasi "percaya saja id tersimpan" lolos hijau dan menempelkan statistik
pertandingan LAIN; tanpa yang kedua, "jangan pernah tulis baris" juga lolos dan
liga yang memang tanpa xG di-scrape ulang selamanya.
"""
import sys
import os
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, MatchStatistics
from backend.scraper import sofascore as S


def _event(home, away, eid=111):
    return {"id": eid, "homeTeam": {"name": home}, "awayTeam": {"name": away}}


@pytest.fixture()
def api(monkeypatch):
    """Rekam panggilan API dan balas dari peta yang dikendalikan test."""
    calls, responses = [], {}

    def fake_get(session, path, *a, **k):
        calls.append(path)
        return responses.get(path)

    monkeypatch.setattr(S, "api_get", fake_get)
    monkeypatch.setattr(S, "make_session", lambda *a, **k: _NullSession())
    return calls, responses


class _NullSession:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ── Verifikasi id tersimpan ──────────────────────────────────────────────────

def test_verify_accepts_matching_event(api):
    calls, resp = api
    resp["/event/16171176"] = {"event": _event("Shabab Al-Ahli Dubai", "Al Bataeh")}
    got = S._verify_event_id(None, 16171176, "Shabab Al-Ahli Dubai", "Al Bataeh")
    assert got is not None
    assert calls == ["/event/16171176"]


def test_verify_rejects_event_of_another_match(api):
    """KONTROL DISKRIMINATIF: id tersimpan tak boleh dipercaya begitu saja —
    kolomnya berisi campuran id ESPN & Sofascore. Menempelkan statistik
    pertandingan LAIN adalah gagal-senyap yang mencemari agregat venue-xG."""
    calls, resp = api
    resp["/event/999"] = {"event": _event("Klub Lain", "Klub Beda")}
    assert S._verify_event_id(None, 999, "AIK", "Hacken") is None


def test_verify_rejects_when_api_returns_nothing(api):
    """Kasus id ESPN: endpoint Sofascore mengembalikan NIHIL (terverifikasi live
    dengan id 401862754). Tak perlu menebak panjang digit."""
    assert S._verify_event_id(None, 401862754, "AIK", "Hacken") is None


def test_verify_skips_when_no_id(api):
    calls, _ = api
    assert S._verify_event_id(None, None, "AIK", "Hacken") is None
    assert calls == [], "tanpa id, jangan panggil API sama sekali"


# ── Resolusi ─────────────────────────────────────────────────────────────────

def test_resolve_uses_known_id_without_scheduled_events(api):
    calls, resp = api
    resp["/event/555"] = {"event": _event("AIK", "Hacken", 555)}
    eid, ev = S._resolve_event_id(None, "AIK", "Hacken", datetime(2026, 3, 14),
                                  known_event_id=555)
    assert eid == 555
    assert not any("scheduled-events" in c for c in calls), \
        "id eksak harus menghemat pencarian per-tanggal, bukan menambahnya"


def test_resolve_falls_back_to_name_search_when_id_wrong(api):
    calls, resp = api
    resp["/event/999"] = {"event": _event("Klub Lain", "Klub Beda")}
    resp["/sport/football/scheduled-events/2026-03-14"] = {
        "events": [_event("AIK", "Hacken", 777)]}
    eid, _ = S._resolve_event_id(None, "AIK", "Hacken", datetime(2026, 3, 14),
                                 known_event_id=999)
    assert eid == 777, "id yang tak terbukti tak boleh mematikan jalur pencarian nama"


# ── Batch: penanda hanya untuk fetch yang BENAR terjadi ──────────────────────

def _batch(matches):
    return S.batch_fetch_match_stats(matches, delay_between=0)


def test_batch_marks_unfetched_when_event_unresolved(api):
    calls, resp = api
    resp["/sport/football/scheduled-events/2026-03-14"] = {"events": []}
    out = _batch([{"match_id": 1, "home_team": "AIK", "away_team": "Hacken",
                   "match_date": datetime(2026, 3, 14)}])
    assert out[0]["fetched"] is False


def test_batch_marks_unfetched_when_statistics_empty(api):
    calls, resp = api
    resp["/event/555"] = {"event": _event("AIK", "Hacken", 555)}
    # /event/555/statistics sengaja TIDAK dijawab → None
    out = _batch([{"match_id": 1, "home_team": "AIK", "away_team": "Hacken",
                   "match_date": datetime(2026, 3, 14), "known_event_id": 555}])
    assert out[0]["fetched"] is False


def test_batch_marks_fetched_when_stats_arrive_without_xg(api):
    """Arabian Gulf: 121 item statistik TANPA `Expected goals`. Itu jawaban hulu,
    bukan kegagalan — boleh ditandai supaya tak di-scrape ulang selamanya."""
    calls, resp = api
    resp["/event/555"] = {"event": _event("AIK", "Hacken", 555)}
    resp["/event/555/statistics"] = {"statistics": [{"period": "ALL", "groups": [
        {"groupName": "Match overview", "statisticsItems": [
            {"name": "Ball possession", "home": "63%", "away": "37%"},
            {"name": "Total shots", "home": "15", "away": "12"}]}]}]}
    out = _batch([{"match_id": 1, "home_team": "AIK", "away_team": "Hacken",
                   "match_date": datetime(2026, 3, 14), "known_event_id": 555}])
    assert out[0]["fetched"] is True
    assert out[0]["home_xg"] is None
    assert out[0]["stats"]["home_possession"] == 63


def test_batch_stops_retrying_known_id_after_first_miss(api):
    """Liga ber-id ESPN: satu panggilan terbuang per RUN, bukan per match."""
    calls, resp = api
    resp["/sport/football/scheduled-events/2026-03-14"] = {"events": []}
    _batch([{"match_id": i, "home_team": "AIK", "away_team": "Hacken",
             "match_date": datetime(2026, 3, 14), "known_event_id": 401862754}
            for i in range(4)])
    assert sum(1 for c in calls if c == "/event/401862754") == 1


# ── Endpoint: baris penanda tak boleh mengunci kegagalan ────────────────────

@pytest.fixture()
def db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    s = sessionmaker(bind=eng)()
    s.add(Match(id=1, sofascore_id="16171176", home_team="AIK", away_team="Hacken",
                league="Liga Uji", match_date=datetime(2026, 3, 14), status="finished",
                home_score=1, away_score=0))
    s.commit()
    return s


def _run_endpoint(db, monkeypatch, results):
    from backend.api import routes
    monkeypatch.setattr(routes, "_compute_venue_xg_from_stats", lambda *a, **k: 0)
    monkeypatch.setattr("backend.scraper.sofascore.batch_fetch_match_stats",
                        lambda *a, **k: results)
    return routes.scrape_batch_match_stats("Liga Uji", db=db, skip_fotmob=True)


def test_no_row_written_when_fetch_failed(db, monkeypatch):
    """Inti bug 2: kegagalan resolusi/jaringan TIDAK boleh jadi penanda permanen."""
    _run_endpoint(db, monkeypatch, [{"match_id": 1, "event_id": None, "fetched": False,
                                     "home_xg": None, "away_xg": None}])
    assert db.query(MatchStatistics).count() == 0, "match harus tetap bisa dicoba lagi"


def test_row_is_written_when_fetch_succeeded_without_xg(db, monkeypatch):
    """KONTROL: "jangan pernah tulis baris" juga akan lolos test di atas — dan
    membuat liga tanpa xG di-scrape ulang tanpa henti."""
    _run_endpoint(db, monkeypatch, [{"match_id": 1, "event_id": 555, "fetched": True,
                                     "home_xg": None, "away_xg": None,
                                     "stats": {"home_possession": 63, "away_possession": 37,
                                               "home_shots": 15, "away_shots": 12}}])
    rows = db.query(MatchStatistics).all()
    assert len(rows) == 1 and rows[0].home_possession == 63
