"""Coverage Sofascore memisahkan "tim memang tak punya statistik" dari "data hilang".

LATAR (audit 2026-08-18). Gerbang coverage di `routes.py` menandai satu liga
GAGAL bila `fetched < expected`, dengan `expected` = jumlah tim di daftar roster
turnamen Sofascore. Roster itu rutin memuat tim yang tak benar-benar berkompetisi
di musim tsb — peserta playoff, tim yang sudah turun kasta. Terukur di tiga run
berbeda (job 737/1050/1084), tiga liga gagal dengan angka IDENTIK setiap kali:

    Liga BetPlay        20/21
    Fortuna Liga        16/17
    Qatar Stars League  12/13

Pembilang DAN penyebut yang tak bergerak lintas hari = struktural, bukan flaky.
Untuk Qatar tim itu `Al Kharaitiyat SC`: 1 laga saja di seluruh tabel `matches`
(2026-05-08, laga playoff), sementara 12 tim lain 21-23 laga.

Sementara di run yang sama, La Liga 2 tercatat 2/22 lalu 18/22, dan Arabian Gulf
4/14 — ITU kegagalan transport sungguhan. Gerbang lama tak bisa membedakan
keduanya, sehingga alarm yang dibangun untuk kelas kedua tenggelam oleh tiga
false positive permanen yang berbunyi setiap run.

DISKRIMINATORNYA EKSAK DAN ADA DI SUMBER, bukan heuristik (diverifikasi live):

    GET /team/39733/.../statistics/overall  -> HTTP 200  (Al-Sadd, ada stats)
    GET /team/44442/.../statistics/overall  -> HTTP 404  (Al Kharaitiyat SC)

`api_get` dulu meratakan 404, 5xx, gagal-parse, dan error jaringan menjadi satu
nilai `None` — kategori terlalu kasar, kelas bug yang sama dengan whitelist
`_XGA_LEAGUES` dan tag biner ws-vs-proxy.

404 hanya membuktikan endpoint statistik tidak memiliki row. Agar tim boleh
keluar dari penyebut coverage, feed event `last` dan `next` untuk season tepat
harus selesai dienumerasi dan provider ID tim tidak boleh muncul di sana.

Yang dijaga di sini, dan kenapa masing-masing WAJIB:

  * 404 -> ABSENT, sisanya -> UNAVAILABLE; ABSENT belum berarti nonpartisipan.
  * 200 yang tak bisa di-parse TIDAK boleh jadi ABSENT — kita tak punya
    pernyataan apa pun dari provider, jadi arah gagalnya harus ke alarm.
  * `api_get` lama TIDAK berubah perilaku (satu implementasi transport; dua
    salinan pasti drift).
  * liga ber-UNAVAILABLE HARUS tetap gagal  <- kontrol paling penting. Tanpa
    ini, implementasi "kurangi saja semua tim yang di-skip dari penyebut" juga
    lolos hijau, dan alarm yang menangkap La Liga 2 2/22 mati total.
  * `saved < fetched` tetap gagal (masalah pemetaan nama, bukan coverage).
  * summary TANPA kunci baru berperilaku PERSIS seperti sebelumnya — produsen
    lain (`prior_season_sofascore_backfill`) tak mengirim kunci itu.
"""

from __future__ import annotations

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api import routes
from backend.models.database import Base, ScrapeJob
from backend.scraper import sofascore_bridge
from backend.scraper import sofascore_http as http
from backend.scraper import sofascore_team_stats as sts
from backend.services.scrape_job_service import scrape_job_to_dict


# ─── Fake transport ──────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status: int, payload=None, unparseable: bool = False):
        self.status_code = status
        self._payload = payload
        self._unparseable = unparseable
        self.text = "" if payload is None else str(payload)

    def json(self):
        if self._unparseable:
            raise ValueError("bukan JSON")
        return self._payload


class _Sess:
    """Membalas menurut potongan URL. Nilai boleh callable/list (per-attempt)."""

    def __init__(self, routes_map: dict):
        self._routes = routes_map
        self.calls: list[str] = []

    def get(self, url, **_kw):
        self.calls.append(url)
        for frag, resp in self._routes.items():
            if frag in url:
                if callable(resp):
                    return resp()
                return resp
        raise AssertionError(f"URL tak terduga di test: {url}")


@pytest.fixture(autouse=True)
def _no_throttle(monkeypatch):
    """Throttle global 1,5 s/panggilan — tak relevan untuk logika yang diuji."""
    monkeypatch.setattr(http, "_throttle", lambda: None)
    monkeypatch.setattr(http.time, "sleep", lambda *_a: None)


# ─── A. Lapisan transport ────────────────────────────────────────────────────

def test_ok_payload_is_tagged_ok():
    sess = _Sess({"/x": _Resp(200, {"statistics": {"matches": 30}})})
    payload, outcome = http.api_get_detailed(sess, "/x")
    assert outcome == http.OUTCOME_OK
    assert payload == {"statistics": {"matches": 30}}


def test_404_is_tagged_absent():
    """Provider MENJAWAB: tim ini tak punya statistik musim tsb."""
    payload, outcome = http.api_get_detailed(_Sess({"/x": _Resp(404, {"error": {}})}), "/x")
    assert outcome == http.OUTCOME_ABSENT
    assert payload is None


def test_500_is_tagged_unavailable():
    payload, outcome = http.api_get_detailed(_Sess({"/x": _Resp(500)}), "/x")
    assert outcome == http.OUTCOME_UNAVAILABLE
    assert payload is None


def test_unparseable_200_is_unavailable_not_absent():
    """KONTROL arah-gagal: 200 yang tak terbaca bukan bukti ketiadaan.

    Melabelinya ABSENT akan diam-diam mengeluarkan tim dari penyebut kelayakan
    justru saat kita TIDAK tahu apa-apa tentangnya.
    """
    _, outcome = http.api_get_detailed(_Sess({"/x": _Resp(200, {}, unparseable=True)}), "/x")
    assert outcome == http.OUTCOME_UNAVAILABLE


def test_network_failure_is_unavailable():
    def _boom():
        raise ConnectionError("SYN drop")

    _, outcome = http.api_get_detailed(_Sess({"/x": _boom}), "/x", retries=1)
    assert outcome == http.OUTCOME_UNAVAILABLE


def test_403_challenge_uses_browser_bridge(monkeypatch):
    monkeypatch.setattr(http, "_fetch_via_browser_bridge", lambda path: {"via": path})
    sess = _Sess({"/x": _Resp(403, {"error": {"reason": "challenge"}})})
    payload, outcome = http.api_get_detailed(sess, "/x")
    assert payload == {"via": "/x"}
    assert outcome == http.OUTCOME_OK


def test_403_challenge_still_raises_when_browser_bridge_is_unavailable(monkeypatch):
    monkeypatch.setattr(http, "_fetch_via_browser_bridge", lambda _path: None)
    sess = _Sess({"/x": _Resp(403, {"error": {"reason": "challenge"}})})
    with pytest.raises(http.SofascoreChallengeError):
        http.api_get_detailed(sess, "/x")


def test_bridge_dir_missing_raises_clear_error(tmp_path):
    """Bila direktori bridge tidak ada, pesan error harus jelas, bukan ModuleNotFoundError."""
    with pytest.raises(sofascore_bridge.BridgeNotInstalledError) as exc:
        sofascore_bridge._load_bridge_module_from_dir(tmp_path / "missing_bridge")

    message = str(exc.value)
    assert "Browser bridge tidak ditemukan" in message
    assert "SOFASCORE_BRIDGE_DIR" in message


def test_bridge_checkout_without_package_raises_clear_error(tmp_path):
    """Bila direktori ada tapi tidak berisi package, pesan error harus jelas."""
    empty = tmp_path / "not_a_bridge"
    empty.mkdir()
    with pytest.raises(sofascore_bridge.BridgeNotInstalledError) as exc:
        sofascore_bridge._load_bridge_module_from_dir(empty)

    assert "tidak berisi package sofascore_scraper" in str(exc.value)


def test_403_challenge_propagates_bridge_install_error(monkeypatch):
    """Setup bridge yang belum lengkap harus terlihat saat challenge, bukan tenggelam."""
    monkeypatch.setattr(
        sofascore_bridge,
        "fetch_api_via_browser",
        lambda _path, timeout=120.0: (_ for _ in ()).throw(
            sofascore_bridge.BridgeNotInstalledError("bridge belum di-clone")
        ),
    )
    sess = _Sess({"/x": _Resp(403, {"error": {"reason": "challenge"}})})
    with pytest.raises(sofascore_bridge.BridgeNotInstalledError):
        http.api_get_detailed(sess, "/x")


@pytest.mark.parametrize(
    "resp",
    [_Resp(200, {"a": 1}), _Resp(404, {"error": {}}), _Resp(500)],
    ids=["200", "404", "500"],
)
def test_api_get_behaviour_is_unchanged(resp):
    """KONTROL anti-drift: pembungkus lama mengembalikan persis payload lama.

    Kalau `api_get` dibuat implementasi TERPISAH, test ini tetap hijau hari ini
    tapi keduanya akan menyimpang kelak — karena itu delegasinya juga dikunci
    di test sumber di bawah.
    """
    expected = resp.json() if resp.status_code == 200 else None
    assert http.api_get(_Sess({"/x": resp}), "/x") == expected


def test_api_get_delegates_to_the_detailed_variant():
    import inspect

    src = inspect.getsource(http.api_get)
    assert "api_get_detailed(session, path, retries=retries)[0]" in src, (
        "dua implementasi transport terpisah — pasti drift"
    )


# ─── B. Klasifikasi di scraper ───────────────────────────────────────────────

def _scrape_with(team_responses: dict[int, _Resp]) -> list[dict]:
    """Jalankan `_scrape` dengan roster tetap + balasan stats per team id."""
    roster = {"teams": [{"id": tid, "name": f"Tim {tid}"} for tid in team_responses]}
    routes_map = {"/season/99/teams": _Resp(200, roster)}
    for tid, resp in team_responses.items():
        routes_map[f"/team/{tid}/"] = resp
    return sts._scrape(1, _Sess(routes_map), season_id=99)


def _scrape_with_events(
    team_responses: dict[int, _Resp],
    *,
    last: _Resp,
    next_: _Resp | None = None,
) -> list[dict]:
    roster = {"teams": [{"id": tid, "name": f"Tim {tid}"} for tid in team_responses]}
    routes_map = {
        "/season/99/teams": _Resp(200, roster),
        "/events/last/0": last,
        "/events/next/0": next_ or _Resp(200, {"events": [], "hasNextPage": False}),
    }
    for tid, resp in team_responses.items():
        routes_map[f"/team/{tid}/"] = resp
    return sts._scrape(1, _Sess(routes_map), season_id=99)


def _stats(matches: int = 20) -> _Resp:
    return _Resp(200, {"statistics": {"matches": matches, "goalsScored": 30}})


def test_absent_team_is_classified_absent():
    rows = _scrape_with({1: _stats(), 2: _Resp(404, {"error": {}})})
    assert len(rows) == 1
    assert rows[0]["_expected_team_count"] == 2
    assert rows[0]["_absent_team_count"] == 1
    assert rows[0]["_unavailable_team_count"] == 0
    assert rows[0]["_absent_team_names"] == ["Tim 2"]


def test_unavailable_team_is_classified_unavailable():
    rows = _scrape_with({1: _stats(), 2: _Resp(503)})
    assert rows[0]["_absent_team_count"] == 0
    assert rows[0]["_unavailable_team_count"] == 1
    assert rows[0]["_unavailable_team_names"] == ["Tim 2"]


def test_absent_and_unavailable_are_counted_separately():
    rows = _scrape_with({1: _stats(), 2: _Resp(404, {"error": {}}), 3: _Resp(500)})
    assert (rows[0]["_absent_team_count"], rows[0]["_unavailable_team_count"]) == (1, 1)


def test_classification_is_attached_to_every_row():
    """Pembaca hilir mengambil `max(...)` lintas baris — semua harus konsisten."""
    rows = _scrape_with({1: _stats(), 2: _stats(), 3: _Resp(404, {"error": {}})})
    assert len(rows) == 2
    assert {r["_absent_team_count"] for r in rows} == {1}
    assert {r["_expected_team_count"] for r in rows} == {3}


def test_404_is_verified_nonparticipant_only_after_complete_event_enumeration():
    rows = _scrape_with_events(
        {1: _stats(), 2: _Resp(404, {"error": {}})},
        last=_Resp(200, {
            "events": [{"homeTeam": {"id": 1}, "awayTeam": {"id": 3}}],
            "hasNextPage": False,
        }),
    )
    assert rows[0]["_participation_evidence_complete"] is True
    assert rows[0]["_verified_nonparticipant_count"] == 1
    assert rows[0]["_verified_nonparticipant_team_names"] == ["Tim 2"]
    assert rows[0]["_unresolved_absent_count"] == 0


def _played(home: int, away: int) -> dict:
    """Event yang SUDAH menghasilkan angka — skor numerik, seperti API asli."""
    return {
        "homeTeam": {"id": home},
        "awayTeam": {"id": away},
        "homeScore": {"current": 1},
        "awayScore": {"current": 0},
    }


def _unplayed(home: int, away: int) -> dict:
    """Event tanpa hasil (notstarted/postponed) — API mengirim skor `{}`."""
    return {
        "homeTeam": {"id": home},
        "awayTeam": {"id": away},
        "homeScore": {},
        "awayScore": {},
    }


def test_404_for_team_with_played_events_remains_unresolved():
    rows = _scrape_with_events(
        {1: _stats(), 2: _Resp(404, {"error": {}})},
        last=_Resp(200, {"events": [_played(1, 2)], "hasNextPage": False}),
    )
    assert rows[0]["_verified_nonparticipant_count"] == 0
    assert rows[0]["_verified_zero_played_count"] == 0
    assert rows[0]["_unresolved_absent_count"] == 1
    assert rows[0]["_unresolved_absent_team_names"] == ["Tim 2"]


def test_participant_without_a_single_result_is_zero_sample_not_a_gap():
    """Pembuka ditunda → peserta belum punya statistik musim yang BISA diambil.

    Kasus riil (Super League 26/27): Panathinaikos peserta sah, satu-satunya
    laganya DITUNDA, endpoint statistik 404 — dan seluruh liga dilaporkan gagal.
    """
    rows = _scrape_with_events(
        {1: _stats(), 2: _Resp(404, {"error": {}})},
        last=_Resp(200, {"events": [_unplayed(2, 3)], "hasNextPage": False}),
        next_=_Resp(200, {"events": [_unplayed(1, 2)], "hasNextPage": False}),
    )
    assert rows[0]["_verified_zero_played_count"] == 1
    assert rows[0]["_verified_zero_played_team_names"] == ["Tim 2"]
    assert rows[0]["_unresolved_absent_count"] == 0
    # Tetap jujur: klub ini PESERTA, bukan non-peserta.
    assert rows[0]["_verified_nonparticipant_count"] == 0


def test_zero_played_needs_complete_evidence_too():
    """Enumerasi yang gagal tak boleh dipakai membuktikan "belum main"."""
    rows = _scrape_with_events(
        {1: _stats(), 2: _Resp(404, {"error": {}})},
        last=_Resp(503),
    )
    assert rows[0]["_verified_zero_played_count"] == 0
    assert rows[0]["_unresolved_absent_count"] == 1


def test_one_played_event_is_enough_to_stay_accountable():
    """Kontrol diskriminatif: satu hasil saja mengembalikannya jadi lubang.

    Tanpa kontrol ini, implementasi "peserta yang 404 selalu sampel nol" juga
    lolos hijau — dan setiap klub yang statistiknya benar-benar hilang akan
    diam-diam dikeluarkan dari penyebut coverage.
    """
    rows = _scrape_with_events(
        {1: _stats(), 2: _Resp(404, {"error": {}})},
        last=_Resp(200, {
            "events": [_unplayed(2, 3), _played(1, 2)],
            "hasNextPage": False,
        }),
    )
    assert rows[0]["_verified_zero_played_count"] == 0
    assert rows[0]["_unresolved_absent_count"] == 1


def test_incomplete_event_evidence_fails_closed():
    rows = _scrape_with_events(
        {1: _stats(), 2: _Resp(404, {"error": {}})},
        last=_Resp(503),
    )
    assert rows[0]["_participation_evidence_complete"] is False
    assert rows[0]["_verified_nonparticipant_count"] == 0
    assert rows[0]["_unresolved_absent_count"] == 1


def test_missing_event_feed_is_not_treated_as_empty_proof():
    rows = _scrape_with_events(
        {1: _stats(), 2: _Resp(404, {"error": {}})},
        last=_Resp(404, {"error": {}}),
    )
    assert rows[0]["_participation_evidence_complete"] is False
    assert rows[0]["_verified_nonparticipant_count"] == 0
    assert rows[0]["_unresolved_absent_count"] == 1


# ─── C. Gerbang coverage ─────────────────────────────────────────────────────

def _run_gate(monkeypatch, summary: dict) -> dict:
    """Jalankan job bulk satu liga dengan `save_summary` yang dibuat-buat."""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(
        routes, "_tier_league_list",
        lambda tier: ["League One"] if tier.upper() == "B" else [],
    )
    monkeypatch.setattr(
        routes, "_save_sofascore_team_stats",
        lambda league, _session, scrape_job_id=None: dict(summary),
    )
    monkeypatch.setattr(
        routes, "scrape_batch_match_stats",
        lambda *_a, **_k: {"pending": 0, "processed": 0, "saved": 0, "teams_updated": 0},
    )
    monkeypatch.setattr(
        "backend.scraper.sofascore_http.make_session",
        lambda: type("S", (), {"close": lambda self: None})(),
    )

    tasks = BackgroundTasks()
    queued = routes.trigger_sofascore_stats_all_tier("B", tasks, request_db)
    tasks.tasks[0].func()
    request_db.expire_all()
    payload = scrape_job_to_dict(
        request_db.query(ScrapeJob).filter_by(id=queued["job_id"]).one()
    )
    request_db.close()
    engine.dispose()
    return payload


# Qatar Stars League apa adanya: roster 13, satu tim ber-404, 12 tersimpan.
_QATAR = {
    "league": "League One", "expected_teams": 13, "fetched_teams": 12,
    "saved_teams": 12, "absent_teams": 1,
    "absent_team_names": ["Al Kharaitiyat SC"], "unavailable_teams": 0,
    "verified_nonparticipant_teams": 1,
    "verified_nonparticipant_team_names": ["Al Kharaitiyat SC"],
    "unresolved_absent_teams": 0,
    "unresolved_absent_team_names": [],
    "participation_evidence_complete": True,
    "accountable_teams": 12, "unmapped": [],
}


def test_absent_only_league_is_not_a_failure(monkeypatch):
    """404 boleh keluar dari penyebut hanya setelah bukti nonpartisipasi lengkap."""
    payload = _run_gate(monkeypatch, _QATAR)
    assert payload["failed_count"] == 0
    assert payload["success_count"] == 1      # team_stats only; xG is a separate job
    assert payload["status"] == "SUCCESS"
    assert not (payload["result_json"] or {}).get("partial_team_stats")


def test_zero_played_participant_does_not_fail_the_league(monkeypatch):
    """Kelas Super League 26/27: peserta yang laganya ditunda, belum main.

    `fetched=13/roster=14` dulu dilaporkan gagal padahal tak ada satu pun
    statistik yang bisa diambil untuk klub ke-14.
    """
    payload = _run_gate(monkeypatch, {
        **_QATAR,
        "expected_teams": 14, "fetched_teams": 13, "saved_teams": 13,
        "absent_teams": 1, "absent_team_names": ["Panathinaikos FC"],
        "verified_nonparticipant_teams": 0,
        "verified_nonparticipant_team_names": [],
        "verified_zero_played_teams": 1,
        "verified_zero_played_team_names": ["Panathinaikos FC"],
        "unresolved_absent_teams": 0,
        "unresolved_absent_team_names": [],
        "accountable_teams": 13,
    })
    assert payload["failed_count"] == 0
    assert payload["status"] == "SUCCESS"
    assert not (payload["result_json"] or {}).get("partial_team_stats")


def test_zero_played_does_not_excuse_a_genuinely_missing_club(monkeypatch):
    """KONTROL: satu klub belum main TIDAK menutupi klub lain yang datanya hilang.

    Tanpa test ini, implementasi yang mengurangi seluruh sisa roster dari
    penyebut juga lolos hijau dan alarm coverage mati.
    """
    payload = _run_gate(monkeypatch, {
        **_QATAR,
        "expected_teams": 14, "fetched_teams": 12, "saved_teams": 12,
        "absent_teams": 2,
        "absent_team_names": ["Panathinaikos FC", "PAOK"],
        "verified_nonparticipant_teams": 0,
        "verified_nonparticipant_team_names": [],
        "verified_zero_played_teams": 1,
        "verified_zero_played_team_names": ["Panathinaikos FC"],
        "unresolved_absent_teams": 1,
        "unresolved_absent_team_names": ["PAOK"],
        "accountable_teams": 13,
    })
    assert payload["failed_count"] == 1
    partial = (payload["result_json"] or {})["partial_team_stats"]["League One"]
    assert "verified_zero_played=1" in partial["error"]
    assert "unresolved_absent=1" in partial["error"]


def test_unresolved_absent_team_fails_the_league(monkeypatch):
    """404 tanpa event-season evidence tidak boleh lagi dianggap nonpartisipan."""
    payload = _run_gate(monkeypatch, {
        **_QATAR,
        "verified_nonparticipant_teams": 0,
        "verified_nonparticipant_team_names": [],
        "unresolved_absent_teams": 1,
        "unresolved_absent_team_names": ["Al Kharaitiyat SC"],
        "participation_evidence_complete": False,
        "accountable_teams": 13,
    })
    assert payload["failed_count"] == 1
    result = payload["result_json"] or {}
    partial = result["partial_team_stats"]["League One"]
    assert "unresolved_absent=1" in partial["error"]
    assert result["unresolved_absent_leagues"]["League One"] == [
        "Al Kharaitiyat SC"
    ]


def test_unavailable_team_still_fails_the_league(monkeypatch):
    """KONTROL PALING PENTING — kelas La Liga 2 (2/22) harus tetap berbunyi.

    Tanpa test ini, implementasi yang mengurangi SEMUA tim ter-skip dari
    penyebut juga lolos hijau dan alarm ini mati sepenuhnya.
    """
    payload = _run_gate(monkeypatch, {
        **_QATAR, "expected_teams": 22, "fetched_teams": 2, "saved_teams": 2,
        "absent_teams": 0, "absent_team_names": [], "unavailable_teams": 20,
        "verified_nonparticipant_teams": 0, "unresolved_absent_teams": 0,
        "accountable_teams": 22,
    })
    assert payload["failed_count"] == 1
    partial = (payload["result_json"] or {})["partial_team_stats"]["League One"]
    assert "accountable=22" in partial["error"]
    # Jumlah saja tak cukup: operator perlu tahu SEBABNYA, karena "provider tak
    # punya data" (aksi: tak ada) dan "transport gagal" (aksi: cek IP/jaringan)
    # menuntut respons berbeda. Tanpa assertion ini, klasifikasi yang sudah
    # dihitung berhenti di dalam kode dan tak pernah sampai ke pembacanya.
    assert "unavailable=20" in partial["error"]


def test_failure_cause_is_reported_for_legacy_summaries(monkeypatch):
    """Produsen lama tak mengirim `unavailable_teams` → diturunkan, bukan hilang."""
    payload = _run_gate(monkeypatch, {
        "league": "League One", "expected_teams": 20, "fetched_teams": 15,
        "saved_teams": 15, "unmapped": [],
    })
    partial = (payload["result_json"] or {})["partial_team_stats"]["League One"]
    assert "unavailable=5" in partial["error"]


def test_mixed_absent_and_unavailable_still_fails(monkeypatch):
    """Satu tim sah-absen TIDAK boleh menutupi satu tim yang datanya hilang."""
    payload = _run_gate(monkeypatch, {
        **_QATAR, "expected_teams": 13, "fetched_teams": 11, "saved_teams": 11,
        "absent_teams": 1, "unavailable_teams": 1, "accountable_teams": 12,
    })
    assert payload["failed_count"] == 1


def test_partial_save_still_fails_the_league(monkeypatch):
    """`saved < fetched` itu masalah PEMETAAN nama, jalur alarm terpisah."""
    payload = _run_gate(monkeypatch, {**_QATAR, "saved_teams": 9})
    assert payload["failed_count"] == 1


def test_zero_snapshots_cannot_be_hidden_by_a_successful_legacy_save(monkeypatch):
    payload = _run_gate(monkeypatch, {
        **_QATAR,
        "snapshot_count": 0,
    })
    assert payload["failed_count"] == 1
    partial = (payload["result_json"] or {})["partial_team_stats"]["League One"]
    assert "snapshots=0" in partial["error"]


def test_summary_without_new_keys_behaves_as_before(monkeypatch):
    """Kompatibilitas: produsen lain tak mengirim `absent_teams`.

    Tanpa kunci itu `absent` = 0, jadi penyebutnya kembali ke roster mentah —
    persis perilaku sebelum perubahan ini.
    """
    legacy = {"league": "League One", "expected_teams": 13, "fetched_teams": 12,
              "saved_teams": 12, "unmapped": []}
    payload = _run_gate(monkeypatch, legacy)
    assert payload["failed_count"] == 1


def test_complete_league_is_still_a_success(monkeypatch):
    """KONTROL: liga sehat tak ikut terseret jadi gagal."""
    payload = _run_gate(monkeypatch, {
        **_QATAR, "expected_teams": 20, "fetched_teams": 20, "saved_teams": 20,
        "absent_teams": 0, "absent_team_names": [], "accountable_teams": 20,
        "verified_nonparticipant_teams": 0, "unresolved_absent_teams": 0,
    })
    assert payload["failed_count"] == 0
    assert payload["status"] == "SUCCESS"


# ── D. Akhir paginasi vs feed yang hilang ────────────────────────────────────

def _scrape_paged(team_responses: dict[int, _Resp], pages: dict[str, _Resp]) -> list[dict]:
    roster = {"teams": [{"id": tid, "name": f"Tim {tid}"} for tid in team_responses]}
    routes_map = {"/season/99/teams": _Resp(200, roster), **pages}
    for tid, resp in team_responses.items():
        routes_map[f"/team/{tid}/"] = resp
    return sts._scrape(1, _Sess(routes_map), season_id=99)


def test_404_on_a_later_page_is_end_of_feed_not_missing_evidence():
    """Sofascore menandai ujung paginasi dengan 404 walau `hasNextPage` true.

    Terukur di Liga DIMAYOR 2026: `next/0..3` semuanya `hasNextPage: true`,
    `next/4` → 404. Sebelum perbaikan ini, setiap liga dengan pola itu selalu
    `participation_evidence_complete=False` sehingga 404 statistik tim TAK
    PERNAH bisa dijelaskan.
    """
    rows = _scrape_paged(
        {1: _stats(), 2: _Resp(404, {"error": {}})},
        {
            "/events/last/0": _Resp(200, {
                "events": [_played(1, 3)], "hasNextPage": True,
            }),
            "/events/last/1": _Resp(404, {"error": {}}),
            "/events/next/0": _Resp(200, {"events": [], "hasNextPage": False}),
        },
    )
    assert rows[0]["_participation_evidence_complete"] is True
    assert rows[0]["_verified_nonparticipant_count"] == 1
    assert rows[0]["_unresolved_absent_count"] == 0


def test_404_on_the_first_page_still_fails_closed():
    """KONTROL: tanpa ini, "404 = akhir feed" akan memaafkan feed yang HILANG."""
    rows = _scrape_paged(
        {1: _stats(), 2: _Resp(404, {"error": {}})},
        {
            "/events/last/0": _Resp(404, {"error": {}}),
            "/events/next/0": _Resp(200, {"events": [], "hasNextPage": False}),
        },
    )
    assert rows[0]["_participation_evidence_complete"] is False
    assert rows[0]["_unresolved_absent_count"] == 1


def test_transport_failure_on_a_later_page_still_fails_closed():
    """KONTROL: 404 itu jawaban provider; 5xx/timeout bukan — jangan disamakan."""
    rows = _scrape_paged(
        {1: _stats(), 2: _Resp(404, {"error": {}})},
        {
            "/events/last/0": _Resp(200, {
                "events": [_played(1, 3)], "hasNextPage": True,
            }),
            "/events/last/1": _Resp(503),
            "/events/next/0": _Resp(200, {"events": [], "hasNextPage": False}),
        },
    )
    assert rows[0]["_participation_evidence_complete"] is False
    assert rows[0]["_unresolved_absent_count"] == 1
