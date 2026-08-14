"""Batch scrape per WINDOW (satu hari WIB + opsional satu band jam).

Use case yang melahirkan ini: jam 23 WIB, user mau menyiapkan laga dini hari
BESOK jam 00-03 tanpa ikut menarik seluruh fixture besok.

Yang dijaga di sini, berurutan dari yang paling mudah rusak diam-diam:

1.  `GET /matches` dan endpoint scrape memakai penyaring jam yang SAMA — tanpa
    itu tombol bisa mengerjakan himpunan berbeda dari yang terlihat di layar,
    dan tak ada satu pun output yang memperlihatkannya.
2.  Batas atas jam `24` = akhir hari.  Versi lama memakai `end_hour = 23` lalu
    `< end_hour`, jadi pilihan "21 - 24" MEMBUANG seluruh match jam 23 (146
    baris scheduled saat ditemukan).
3.  Window jam punya scope_key sendiri → batch 00-03 tak ke-dedup ke batch
    sehari-penuh yang kebetulan masih jalan.
4.  Endpoint tetap SATU HARI: `day_offset` di luar 0-7 ditolak, dan tak ada
    parameter `days_ahead` sama sekali.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import backend.api.routes as routes
from backend.api.routes import router
from backend.models.database import Base, Match, ScrapeJob, get_db

NOW = datetime(2026, 8, 14, 23, 0)  # 23:00 WIB — persis skenario user


@pytest.fixture
def client(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    def override_db():
        yield db

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(routes, "_now_wib", lambda: NOW)
    monkeypatch.setattr(routes, "_run_match_batch_all_data", lambda *_: None)
    try:
        yield TestClient(app), db
    finally:
        db.close()


def _match(db, match_id: int, when: datetime, status: str = "scheduled") -> Match:
    row = Match(
        id=match_id,
        home_team=f"Home {match_id}",
        away_team=f"Away {match_id}",
        league="Test League",
        match_date=when,
        status=status,
    )
    db.add(row)
    db.commit()
    return row


def _seed_window_fixtures(db) -> dict[str, int]:
    """Satu match per kelas keputusan, supaya tiap assertion diskriminatif."""
    ids = {
        "today_01": 9001,      # hari ini jam 01 — jam cocok, HARI salah
        "today_23": 9002,      # hari ini jam 23 — uji batas atas 24
        "tomorrow_00": 9003,   # besok 00:30 — target
        "tomorrow_02": 9004,   # besok 02:00 — target
        "tomorrow_03": 9005,   # besok 03:00 — batas atas EKSKLUSIF, harus keluar
        "tomorrow_20": 9006,   # besok 20:00 — hari cocok, JAM salah
        "tomorrow_finished": 9007,  # besok 01:00 tapi sudah finished
    }
    _match(db, ids["today_01"], datetime(2026, 8, 14, 1, 0))
    _match(db, ids["today_23"], datetime(2026, 8, 14, 23, 30))
    _match(db, ids["tomorrow_00"], datetime(2026, 8, 15, 0, 30))
    _match(db, ids["tomorrow_02"], datetime(2026, 8, 15, 2, 0))
    _match(db, ids["tomorrow_03"], datetime(2026, 8, 15, 3, 0))
    _match(db, ids["tomorrow_20"], datetime(2026, 8, 15, 20, 0))
    _match(db, ids["tomorrow_finished"], datetime(2026, 8, 15, 1, 0), status="finished")
    return ids


def _queued_ids(db) -> list[int]:
    job = (
        db.query(ScrapeJob)
        .filter_by(job_type="MATCH_ALL_DATA_BATCH")
        .order_by(ScrapeJob.id.desc())
        .first()
    )
    return job.payload_json["match_ids"]


# ── Window selection ─────────────────────────────────────────────────────────

def test_tomorrow_early_hours_queues_only_that_window(client):
    api, db = client
    ids = _seed_window_fixtures(db)

    res = api.post("/api/scrape/matches/window/all?day_offset=1&hour_from=0&hour_to=3")

    assert res.status_code == 200
    assert res.json()["status"] == "QUEUED"
    assert res.json()["date"] == "2026-08-15"
    assert _queued_ids(db) == [ids["tomorrow_00"], ids["tomorrow_02"]]


def test_hour_upper_bound_is_exclusive(client):
    """03:00 tepat bukan bagian dari 00-03 — sama dengan window daftar match."""
    api, db = client
    ids = _seed_window_fixtures(db)

    api.post("/api/scrape/matches/window/all?day_offset=1&hour_from=0&hour_to=3")

    assert ids["tomorrow_03"] not in _queued_ids(db)


def test_same_hours_on_the_wrong_day_are_not_queued(client):
    """Kontrol: tanpa ini, implementasi yang mengabaikan day_offset juga hijau."""
    api, db = client
    ids = _seed_window_fixtures(db)

    api.post("/api/scrape/matches/window/all?day_offset=1&hour_from=0&hour_to=3")

    assert ids["today_01"] not in _queued_ids(db)


def test_finished_match_inside_window_is_not_queued(client):
    api, db = client
    ids = _seed_window_fixtures(db)

    api.post("/api/scrape/matches/window/all?day_offset=1&hour_from=0&hour_to=3")

    assert ids["tomorrow_finished"] not in _queued_ids(db)


def test_whole_day_without_hour_filter_is_unchanged(client):
    """Kontrol: tanpa ini, filter jam yang selalu menyala juga lolos."""
    api, db = client
    ids = _seed_window_fixtures(db)

    api.post("/api/scrape/matches/window/all?day_offset=1")

    assert _queued_ids(db) == [
        ids["tomorrow_00"],
        ids["tomorrow_02"],
        ids["tomorrow_03"],
        ids["tomorrow_20"],
    ]


def test_default_still_means_today_all_hours(client):
    """Kontrak lama: tanpa parameter apa pun = hari ini, semua jam."""
    api, db = client
    ids = _seed_window_fixtures(db)

    res = api.post("/api/scrape/matches/window/all")

    assert res.json()["date"] == "2026-08-14"
    assert _queued_ids(db) == [ids["today_01"], ids["today_23"]]


def test_legacy_today_path_still_works(client):
    """Path lama dipertahankan sebagai alias — pemanggil lama tak boleh patah."""
    api, db = client
    ids = _seed_window_fixtures(db)

    res = api.post("/api/scrape/matches/today/all")

    assert res.status_code == 200
    assert _queued_ids(db) == [ids["today_01"], ids["today_23"]]


def test_empty_window_reports_no_matches(client):
    api, db = client
    _seed_window_fixtures(db)

    res = api.post("/api/scrape/matches/window/all?day_offset=1&hour_from=9&hour_to=12")

    assert res.json()["status"] == "NO_MATCHES"
    assert res.json()["total_items"] == 0
    assert db.query(ScrapeJob).count() == 0


# ── Dedup scope ──────────────────────────────────────────────────────────────

def test_hour_window_is_not_deduped_against_whole_day_job(client):
    """Batch 00-03 adalah pekerjaan BERBEDA dari batch sehari penuh.

    Kalau scope_key-nya sama, klik kedua akan mengembalikan job pertama dan user
    mengira window sempitnya sudah jalan padahal tidak.
    """
    api, db = client
    _seed_window_fixtures(db)

    whole_day = api.post("/api/scrape/matches/window/all?day_offset=1").json()
    narrow = api.post(
        "/api/scrape/matches/window/all?day_offset=1&hour_from=0&hour_to=3"
    ).json()

    assert not narrow.get("reused")
    assert narrow["job_id"] != whole_day["job_id"]


def test_identical_window_is_deduped(client):
    """Kontrol pasangan test di atas: window yang SAMA tetap ke-dedup."""
    api, db = client
    _seed_window_fixtures(db)

    first = api.post("/api/scrape/matches/window/all?day_offset=1&hour_from=0&hour_to=3").json()
    second = api.post("/api/scrape/matches/window/all?day_offset=1&hour_from=0&hour_to=3").json()

    assert second.get("reused") is True
    assert second["job_id"] == first["job_id"]


# ── Guard rentang ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("query", ["day_offset=8", "day_offset=-1"])
def test_day_offset_outside_single_week_is_rejected(client, query):
    api, _ = client
    assert api.post(f"/api/scrape/matches/window/all?{query}").status_code == 400


@pytest.mark.parametrize(
    "query",
    ["hour_from=25", "hour_to=99", "hour_from=5&hour_to=5", "hour_from=6&hour_to=3"],
)
def test_invalid_hour_band_is_rejected(client, query):
    api, _ = client
    assert api.post(f"/api/scrape/matches/window/all?{query}").status_code == 400


def test_endpoint_has_no_multi_day_parameter(client):
    """Kontrak asli: satu klik tak boleh menyeret filter multi-hari dashboard.

    `days_ahead` tak dikenal FastAPI → diabaikan, jadi tetap satu hari.
    """
    api, db = client
    ids = _seed_window_fixtures(db)

    api.post("/api/scrape/matches/window/all?day_offset=1&days_ahead=7")

    assert ids["today_01"] not in _queued_ids(db)


# ── Konsistensi dengan daftar match ──────────────────────────────────────────

def test_scrape_window_matches_what_the_list_shows(client):
    """Invarian inti: yang di-scrape = yang terlihat di dashboard.

    Dua jalur ini dulu punya salinan penyaring jam masing-masing; test ini yang
    memerah kalau salah satunya bergeser.
    """
    api, db = client
    _seed_window_fixtures(db)

    listed = api.get(
        "/api/matches",
        params={
            "status": "scheduled",
            "days_from": 1,
            "days_ahead": 1,
            "hour_from": 0,
            "hour_to": 3,
        },
    ).json()
    api.post("/api/scrape/matches/window/all?day_offset=1&hour_from=0&hour_to=3")

    assert sorted(m["id"] for m in listed) == sorted(_queued_ids(db))


def test_hour_band_ending_at_24_includes_the_23rd_hour(client):
    """Regresi: "21 - 24" dulu diam-diam membuang seluruh match jam 23."""
    api, db = client
    ids = _seed_window_fixtures(db)

    listed = api.get(
        "/api/matches",
        params={
            "status": "scheduled",
            "days_from": 0,
            "days_ahead": 1,
            "hour_from": 21,
            "hour_to": 24,
        },
    ).json()

    assert [m["id"] for m in listed] == [ids["today_23"]]


def test_hour_band_ending_at_24_also_reaches_the_scrape_batch(client):
    api, db = client
    ids = _seed_window_fixtures(db)

    api.post("/api/scrape/matches/window/all?hour_from=21&hour_to=24")

    assert _queued_ids(db) == [ids["today_23"]]
