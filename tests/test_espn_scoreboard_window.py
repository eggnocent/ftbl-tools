"""Kontrak window scoreboard ESPN — rentang `?dates=YYYYMMDD-YYYYMMDD` sudah MATI.

Bug yang ditutup (2026-09-20): `scrape_fixtures` / `scrape_past_results` /
`scrape_nt_team_stats` mengirim satu rentang tanggal ke `/scoreboard`. ESPN
menghentikan bentuk itu dan membalas
`400 {"code":400,"message":"Failed to get events endpoint."}` di SETIAP slug —
termasuk liga yang jelas hidup (eng.1, eng.2, esp.1, ita.1) — sementara
`/standings` (tanpa param) tetap 200. Karena `_get` menandai 4xx sebagai permanen
dan tak me-retry, tiap refresh hanya mencetak error lalu mengembalikan `[]`:
`/scrape/espn/all` berjalan "sukses" tanpa satu pun fixture atau hasil.

Yang MASIH dilayani ESPN: `dates=YYYYMMDD` (satu hari) dan `dates=YYYY` (seluruh
tahun kalender sekaligus). Test di bawah mengunci terjemahan rentang → tahun plus
penyaringan lokal, sebab kalau salah satu sisi hilang (mis. kembali ke rentang,
atau lupa menyaring), kerusakannya senyap: fixtures masuk/keluar window tanpa error.

Catatan yang TIDAK bisa dikunci dari sini: `?dates=YYYY` persisten di sisi ESPN.
Kalau ESPN mencabutnya, test tetap hijau — karena itu probe live tetap perlu.
"""
import os
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.scraper import espn


def _event(eid, iso_utc, *, state="pre", name="STATUS_SCHEDULED", completed=False, hs=None, as_=None):
    return {
        "id": eid,
        "date": iso_utc,
        "competitions": [{
            "status": {"type": {"state": state, "name": name, "completed": completed}},
            "competitors": [
                {"homeAway": "home", "score": hs, "team": {"id": "1", "displayName": "Home FC"}},
                {"homeAway": "away", "score": as_, "team": {"id": "2", "displayName": "Away FC"}},
            ],
        }],
    }


class _FakeGet:
    """Balas events per nilai `dates` yang diminta sambil merekam tiap panggilan."""

    def __init__(self, by_bucket):
        self.by_bucket = by_bucket
        self.calls = []

    def __call__(self, url, params=None):
        params = dict(params or {})
        self.calls.append((url, params))
        return {"events": self.by_bucket.get(str(params.get("dates")), [])}


@pytest.fixture
def fake_get(monkeypatch):
    def install(by_bucket):
        fake = _FakeGet(by_bucket)
        monkeypatch.setattr(espn, "_get", fake)
        return fake
    return install


# ─── Bentuk request: tahun, BUKAN rentang ────────────────────────────────────

def test_sends_year_bucket_never_a_date_range(fake_get):
    """Rentang = 400 di ESPN. Satu-satunya bentuk yang boleh dikirim adalah tahun."""
    fake = fake_get({"2026": [_event("1", "2026-09-25T11:00Z")]})

    espn._scoreboard_events("eng.1", date(2026, 9, 20), date(2026, 11, 4))

    assert [p["dates"] for _, p in fake.calls] == ["2026"]
    assert all("-" not in p["dates"] for _, p in fake.calls)


def test_limit_clears_the_busiest_measured_year(fake_get):
    """`limit` dipotong ESPN dari awal tahun (bukan disaring), dan tak ada paginasi
    (`page` diabaikan) — jadi limit harus di atas tahun tersibuk, terukur
    eng.2/2026 = 559. Regresi ke nilai lama (500) akan membuang fixture Desember."""
    fake = fake_get({"2026": []})

    espn._scoreboard_events("eng.2", date(2026, 9, 20), date(2026, 11, 4))

    assert fake.calls[0][1]["limit"] == espn._SCOREBOARD_LIMIT
    assert espn._SCOREBOARD_LIMIT > 559


def test_window_crossing_year_boundary_requests_both_years(fake_get):
    fake = fake_get({
        "2026": [_event("a", "2026-12-30T11:00Z")],
        "2027": [_event("b", "2027-01-05T11:00Z")],
    })

    events = espn._scoreboard_events("eng.1", date(2026, 12, 20), date(2027, 1, 20))

    assert [p["dates"] for _, p in fake.calls] == ["2026", "2027"]
    assert [e["id"] for e in events] == ["a", "b"]


def test_january_window_also_reads_the_previous_year_bucket(fake_get):
    """WIB = UTC+7, jadi kickoff 1 Jan 03:00 WIB ber-`date` UTC 31 Des dan
    di-bucket ESPN ke tahun SEBELUMNYA. Tanpa melebarkan set tahun, fixture
    tahun baru itu hilang senyap dari window yang dimulai 1 Januari."""
    fake = fake_get({
        "2026": [_event("malam_tahun_baru", "2026-12-31T20:00Z")],
        "2027": [],
    })

    events = espn._scoreboard_events("eng.1", date(2027, 1, 1), date(2027, 1, 31))

    assert [p["dates"] for _, p in fake.calls] == ["2026", "2027"]
    assert [e["id"] for e in events] == ["malam_tahun_baru"]


def test_a_failed_year_does_not_drop_the_other(monkeypatch):
    def fake_get(url, params=None):
        if params["dates"] == "2026":
            return None
        return {"events": [_event("b", "2027-01-05T11:00Z")]}

    monkeypatch.setattr(espn, "_get", fake_get)

    events = espn._scoreboard_events("eng.1", date(2026, 12, 20), date(2027, 1, 20))

    assert [e["id"] for e in events] == ["b"]


# ─── Penyaringan lokal: setahun penuh masuk, window tetap dihormati ──────────

def test_events_outside_the_window_are_filtered_locally(fake_get):
    """ESPN mengembalikan SELURUH tahun, jadi window harus disaring di sini —
    tanpa ini, fixtures 11 bulan di luar window ikut tertulis ke DB."""
    fake_get({"2026": [
        _event("before", "2026-01-05T11:00Z"),
        _event("inside", "2026-09-25T11:00Z"),
        _event("after", "2026-12-28T11:00Z"),
    ]})

    events = espn._scoreboard_events("eng.1", date(2026, 9, 20), date(2026, 11, 4))

    assert [e["id"] for e in events] == ["inside"]


def test_window_filter_uses_wib_match_date_not_utc(fake_get):
    """`match_date` disimpan WIB-naive dan itu yang dibaca konsumen, jadi window
    pun harus memakai jam yang sama. Filter berbasis tanggal UTC akan membuang
    kickoff WIB dini hari (UTC masih hari sebelumnya) — dan hasilnya senyap."""
    fake_get({"2026": [
        _event("dini_hari", "2026-09-19T20:00Z"),   # 2026-09-20 03:00 WIB — di dalam
        _event("malam", "2026-09-20T16:00Z"),       # 2026-09-20 23:00 WIB — di dalam
    ]})

    events = espn._scoreboard_events("eng.1", date(2026, 9, 20), date(2026, 9, 20))

    assert sorted(e["id"] for e in events) == ["dini_hari", "malam"]


def test_year_bucket_at_limit_warns(monkeypatch, caplog):
    """Memotong tanpa suara = fixture hilang tanpa jejak; harus ada warning."""
    monkeypatch.setattr(espn, "_SCOREBOARD_LIMIT", 2)
    fake = _FakeGet({"2026": [
        _event("1", "2026-03-01T11:00Z"),
        _event("2", "2026-03-02T11:00Z"),
    ]})
    monkeypatch.setattr(espn, "_get", fake)

    with caplog.at_level("WARNING", logger="backend.scraper.espn"):
        espn._scoreboard_events("eng.1", date(2026, 3, 1), date(2026, 3, 31))

    assert any("terpotong" in record.getMessage() for record in caplog.records)


# ─── Pemanggil: window yang dikirim harus yang diminta ──────────────────────

def test_scrape_fixtures_requests_the_configured_window(monkeypatch):
    seen = {}

    def fake_window(slug, start, end):
        seen.update(slug=slug, start=start, end=end)
        return []

    monkeypatch.setattr(espn, "_scoreboard_events", fake_window)

    espn.scrape_fixtures("Premier League", days_ahead=45)

    assert seen["slug"] == "eng.1"
    assert seen["start"] == date.today()
    assert seen["end"] - seen["start"] == timedelta(days=45)


def test_scrape_past_results_keeps_only_finished(monkeypatch):
    """Jalur hasil harus tetap menyaring `finished`, dan tetap lewat window tahun."""
    events = [
        _event("done", "2026-09-19T11:00Z", state="post", name="STATUS_FULL_TIME",
               completed=True, hs="2", as_="1"),
        _event("soon", "2026-09-22T11:00Z"),
    ]
    monkeypatch.setattr(espn, "_scoreboard_events", lambda slug, start, end: events)

    rows = espn.scrape_past_results("Premier League", days_back=60)

    assert [r["espn_id"] for r in rows] == ["done"]
