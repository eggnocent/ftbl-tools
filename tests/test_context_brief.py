"""Context brief berita (Opsi A): PIT-guard, mode, sanitasi, snapshot append-only.

`fetch` dan `llm` di-inject — nol jaringan, nol OpenAI.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.models.database import Base, Match, MatchContextBriefSnapshot as Snap
from backend.scraper import news as news_mod
from backend.services import context_brief_service as cb


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


_KO_WIB = datetime(2026, 8, 2, 19, 0, 0)          # match_date tersimpan WIB-naive


def _match(db, mid=1):
    m = Match(id=mid, league="Brasileirão Série A", home_team="Palmeiras",
              away_team="Flamengo", match_date=_KO_WIB, status="scheduled")
    db.add(m)
    db.commit()
    return m


def _art(title, hours_before_ko_utc, source="g"):
    ko_utc = _KO_WIB - timedelta(hours=7)
    return {"title": title, "source": source,
            "published": ko_utc - timedelta(hours=hours_before_ko_utc), "url": ""}


def _fetch_of(home_arts, away_arts):
    calls = []

    def _fetch(home, away, league, kickoff):
        calls.append((home, away, league, kickoff))
        return {"home": home_arts, "away": away_arts,
                "kickoff_utc": "x", "days_back": 7}

    _fetch.calls = calls
    return _fetch


_GOOD_BRIEF = {
    "coverage": "adequate",
    "home_absences": [{"name": "Weverton", "status": "out", "detail": "cedera [0]"}],
    "away_absences": [],
    "home_context": ["jadwal padat: main Libertadores 3 hari lalu [1]"],
    "away_context": [],
}


# ── Scraper: parsing & PIT ───────────────────────────────────────────────────

def test_parse_pub_handles_rfc822_and_iso():
    a = news_mod._parse_pub("Thu, 30 Jul 2026 16:04:01 GMT")
    b = news_mod._parse_pub("2026-07-30T16:04:01Z")
    assert a == b == datetime(2026, 7, 30, 16, 4, 1)
    assert news_mod._parse_pub(None) is None
    assert news_mod._parse_pub("bukan tanggal") is None


def test_kickoff_wib_converted_to_utc():
    """match_date WIB-naive; berita UTC → wajib −7 jam sebelum dibandingkan."""
    assert news_mod._kickoff_utc(_KO_WIB) == _KO_WIB - timedelta(hours=7)


def test_pit_filter_drops_post_kickoff_and_undated():
    ko_utc = _KO_WIB - timedelta(hours=7)
    arts = [
        {"title": "pra", "published": ko_utc - timedelta(hours=2)},
        {"title": "PASCA-KO (tahu hasil)", "published": ko_utc + timedelta(hours=2)},
        {"title": "tanpa tanggal", "published": None},
        {"title": "terlalu tua", "published": ko_utc - timedelta(days=30)},
    ]
    out = news_mod._pit_filter(arts, ko_utc, days_back=7)
    assert [a["title"] for a in out] == ["pra"]


# ── Service: mode & biaya ────────────────────────────────────────────────────

def test_mode_off_generates_nothing(db):
    m = _match(db)
    fetch = _fetch_of([_art("x", 2)], [])
    out = cb.generate_context_brief(db, m, mode="off", fetch=fetch, llm=lambda p: _GOOD_BRIEF)
    assert out is None
    assert fetch.calls == []
    assert db.query(Snap).count() == 0


def test_zero_articles_skips_llm_entirely(db):
    """Nol artikel → nol panggilan LLM (biaya 0), coverage none, snapshot tetap ditulis."""
    m = _match(db)
    llm_calls = []
    out = cb.generate_context_brief(
        db, m, mode="shadow", fetch=_fetch_of([], []),
        llm=lambda p: llm_calls.append(1) or _GOOD_BRIEF)
    assert llm_calls == []
    assert out["brief"]["coverage"] == "none"
    row = db.query(Snap).one()
    assert (row.coverage, row.used_in_prompt) == ("none", False)


def test_shadow_persists_and_marks_not_in_prompt(db):
    m = _match(db)
    out = cb.generate_context_brief(db, m, mode="shadow",
                                    fetch=_fetch_of([_art("Weverton cedera jelang laga", 2)], []),
                                    llm=lambda p: _GOOD_BRIEF)
    assert out["brief"]["coverage"] == "adequate"
    row = db.query(Snap).one()
    assert row.used_in_prompt is False
    assert row.kickoff_at == _KO_WIB                 # kickoff disalin (guard PIT)
    assert json.loads(row.brief_json)["home_absences"][0]["name"] == "Weverton"


def test_on_mode_marks_used_in_prompt(db):
    m = _match(db)
    cb.generate_context_brief(db, m, mode="on", fetch=_fetch_of([_art("Weverton cedera jelang laga", 2)], []),
                              llm=lambda p: _GOOD_BRIEF)
    assert db.query(Snap).one().used_in_prompt is True


def test_snapshot_is_append_only(db):
    m = _match(db)
    for _ in range(2):
        cb.generate_context_brief(db, m, mode="shadow",
                                  fetch=_fetch_of([_art("Weverton cedera jelang laga", 2)], []),
                                  llm=lambda p: _GOOD_BRIEF)
    assert db.query(Snap).filter(Snap.match_id == 1).count() == 2


def test_llm_failure_recorded_not_raised(db):
    m = _match(db)

    def _boom(prompt):
        raise RuntimeError("api down")

    out = cb.generate_context_brief(db, m, mode="shadow",
                                    fetch=_fetch_of([_art("Weverton cedera jelang laga", 2)], []), llm=_boom)
    assert out["error"] and "api down" in out["error"]
    assert out["brief"]["coverage"] == "none"
    assert "api down" in db.query(Snap).one().error


# ── Sanitasi server-side (LLM tak dipercaya polos) ───────────────────────────

def test_sanitize_forces_enums_and_caps():
    dirty = {
        "coverage": "ULTRA",                                   # enum liar → none
        # Nama dibuat BERBEDA: yang diuji di sini cap `_MAX_ITEMS`, bukan dedup
        # (nama identik akan di-dedup jadi 1 dan capnya tak pernah teruji).
        "home_absences": [{"name": f"X{i}", "status": "vibes", "detail": "d"}
                          for i in range(20)],
        "away_absences": [{"no_name": True}],                  # tanpa nama → buang
        "home_context": ["c"] * 20,
        "away_context": [],
    }
    out = cb._sanitize(dirty, enforce_citation=False)
    assert len(out["home_absences"]) == cb._MAX_ITEMS
    assert out["home_absences"][0]["status"] == "doubtful"     # status liar → doubtful
    assert out["away_absences"] == []
    assert len(out["home_context"]) == cb._MAX_ITEMS
    assert out["coverage"] == "thin"      # "none" liar + ada isi → dinaikkan jujur ke thin


def test_sanitize_downgrades_empty_high_coverage():
    out = cb._sanitize({"coverage": "rich", "home_absences": [], "away_absences": [],
                        "home_context": [], "away_context": []}, enforce_citation=False)
    assert out["coverage"] == "none"


# ── Format prompt ────────────────────────────────────────────────────────────

def test_format_none_coverage_returns_none():
    assert cb.format_brief_for_prompt(None) is None
    assert cb.format_brief_for_prompt(
        {"brief": cb._sanitize({"coverage": "none"}, enforce_citation=False)}) is None


def test_format_contains_absence_and_no_prediction_words():
    text = cb.format_brief_for_prompt({"brief": cb._sanitize(_GOOD_BRIEF, n_articles=4)})
    assert "Weverton" in text and "out" in text
    assert "TEAM NEWS" in text
    assert "prob" not in text.lower().replace("bukan prediksi", "")


# ── Enforcement sitasi (item A3) ─────────────────────────────────────────────

def test_citation_required_drops_uncited_items():
    """Butir tanpa sitasi indeks DIBUANG — tak bisa diaudit balik ke sumbernya."""
    brief = {
        "coverage": "adequate",
        "home_absences": [
            {"name": "A", "status": "out", "detail": "cedera [1]"},        # sah
            {"name": "B", "status": "out", "detail": "cedera (tanpa sumber)"},  # dibuang
        ],
        "away_absences": [],
        "home_context": ["main Libertadores 3 hari lalu [2]", "berusaha bangkit"],
        "away_context": [],
    }
    out = cb._sanitize(brief, n_articles=5)
    assert [a["name"] for a in out["home_absences"]] == ["A"]
    assert out["home_context"] == ["main Libertadores 3 hari lalu [2]"]
    assert out["_dropped_uncited"] == 2


def test_citation_out_of_range_is_rejected():
    """Indeks di luar rentang = LLM mengarang rujukan → butir dibuang."""
    out = cb._sanitize(
        {"coverage": "rich", "home_absences": [], "away_absences": [],
         "home_context": ["klaim dgn sumber palsu [9]"], "away_context": []},
        n_articles=3)
    assert out["home_context"] == []
    assert out["coverage"] == "none"       # semua isi hilang → coverage jujur turun


def test_all_items_uncited_collapses_to_none():
    out = cb._sanitize(
        {"coverage": "rich",
         "home_absences": [{"name": "X", "status": "out", "detail": "tanpa sitasi"}],
         "away_absences": [], "home_context": [], "away_context": []},
        n_articles=5)
    assert out["coverage"] == "none" and out["home_absences"] == []


def test_structured_src_field_is_the_production_form():
    """Sitasi datang sebagai field `src` (dipaksa schema), bukan penanda di prosa.

    Diukur: gpt-4o-mini menghasilkan absensi benar tapi nyaris tak pernah menulis
    "[3]" di dalam teks, sehingga enforcement berbasis regex membuang sinyal valid.
    """
    out = cb._sanitize({
        "coverage": "adequate",
        "home_absences": [{"name": "Insigne", "status": "out",
                           "detail": "cedera hamstring lawan DC United", "src": 2}],
        "away_absences": [],
        "home_context": [{"text": "main Libertadores 3 hari lalu", "src": 0}],
        "away_context": [],
    }, n_articles=5)
    assert out["home_absences"][0]["name"] == "Insigne"
    assert out["home_absences"][0]["src"] == 2
    # Rujukan ikut ke dalam teks — hilir memperlakukan konteks sebagai string.
    assert out["home_context"] == ["main Libertadores 3 hari lalu [0]"]
    assert out["_dropped_uncited"] == 0


def test_structured_src_out_of_range_rejected():
    out = cb._sanitize({
        "coverage": "rich",
        "home_absences": [{"name": "X", "status": "out", "detail": "d", "src": 9}],
        "away_absences": [], "home_context": [{"text": "c", "src": -1}],
        "away_context": [],
    }, n_articles=3)
    assert out["home_absences"] == [] and out["home_context"] == []
    assert out["coverage"] == "none" and out["_dropped_uncited"] == 2


def test_src_bool_not_accepted_as_index():
    """bool subclass int — `src: true` tak boleh lolos jadi indeks 1."""
    out = cb._sanitize({
        "coverage": "thin",
        "home_absences": [{"name": "X", "status": "out", "detail": "d", "src": True}],
        "away_absences": [], "home_context": [], "away_context": [],
    }, n_articles=5)
    assert out["home_absences"] == []


def test_legacy_inline_citation_still_accepted():
    """Snapshot & fixture pra-2026-07-31 tak ber-`src` — jangan dipatahkan."""
    out = cb._sanitize({
        "coverage": "adequate",
        "home_absences": [{"name": "Weverton", "status": "out", "detail": "cedera [0]"}],
        "away_absences": [], "home_context": ["jadwal padat [1]"], "away_context": [],
    }, n_articles=4)
    assert out["home_absences"][0]["src"] == 0
    assert out["home_context"] == ["jadwal padat [1]"]      # tak diduplikasi jadi "[1] [1]"


def test_dropped_counter_persisted_to_snapshot(db):
    """Kepatuhan sitasi LLM harus TERUKUR dari korpus, bukan ditebak."""
    m = _match(db)
    bad = {"coverage": "adequate", "home_absences": [], "away_absences": [],
           "home_context": ["fakta A [0]", "filler tanpa sumber"], "away_context": []}
    out = cb.generate_context_brief(db, m, mode="shadow",
                                    fetch=_fetch_of([_art("a", 2)], [_art("b", 3)]),
                                    llm=lambda p: bad)
    assert out["dropped_uncited"] == 1
    assert json.loads(db.query(Snap).one().brief_json)["_dropped_uncited"] == 1


# ── Filter SEO tipster (input, bukan output) ─────────────────────────────────

def test_tipster_seo_articles_dropped_before_llm():
    """Prediksi tipster tak boleh masuk prompt: itu menganchor model kita ke
    tebakan pihak lain, sekaligus jadi bahan halusinasi (judul tanpa fakta)."""
    arts = [
        {"title": "New York City vs Toronto FC Prediction, Betting Tips & Odds"},
        {"title": "New York City FC v Toronto Bet Builder Tip"},
        {"title": "Pronósticos Universidad de Concepción vs Audax Italiano"},
        {"title": "NYCFC vs Toronto: how to watch, live stream"},
        {"title": "Ian Murray shares Morton squad injury update"},   # sinyal NYATA
        {"title": "Dundee United v Rangers: Team news"},             # sinyal NYATA
    ]
    kept = [a["title"] for a in news_mod._drop_tipster(arts)]
    assert kept == ["Ian Murray shares Morton squad injury update",
                    "Dundee United v Rangers: Team news"]


def test_tipster_filter_keeps_plain_match_report():
    """Jangan kelewat rakus — laporan/berita biasa harus lolos."""
    arts = [{"title": "Match Report: DC United 2 - 1 Toronto FC"},
            {"title": "Baribo's stoppage-time PK helps DC United beat Toronto 2-1"}]
    assert len(news_mod._drop_tipster(arts)) == 2


# ── Grounding: nama pemain wajib ada di judul yang dirujuk ───────────────────

def test_absence_name_must_appear_in_cited_title():
    """`src` valid hanya membuktikan indeksnya ada, BUKAN bahwa artikelnya
    mendukung klaimnya. Kasus nyata dari korpus: "Insigne cedera" merujuk judul
    *Match Preview* yang nol menyebut dia."""
    titles = ["Match Preview: New York City FC vs. Toronto FC",
              "Big blow: Alan Bonansea injured, out against Acassuso"]
    out = cb._sanitize({
        "coverage": "adequate",
        "home_absences": [
            {"name": "Lorenzo Insigne", "status": "out", "detail": "hamstring", "src": 0},
            {"name": "Alan Bonansea", "status": "out", "detail": "esguince", "src": 1},
        ],
        "away_absences": [], "home_context": [], "away_context": [],
    }, n_articles=2, titles=titles)
    assert [a["name"] for a in out["home_absences"]] == ["Alan Bonansea"]
    assert out["_dropped_uncited"] == 1


def test_placeholder_player_names_rejected():
    """Judul "kehilangan tiga pemain" tanpa nama → LLM mengarang "Pemain 1/2/3"."""
    titles = ["Estudiantes pierde a tres piezas importantes para recibir a Banfield"]
    out = cb._sanitize({
        "coverage": "thin",
        "home_absences": [{"name": f"Pemain {i}", "status": "out", "detail": "d", "src": 0}
                          for i in (1, 2, 3)],
        "away_absences": [], "home_context": [], "away_context": [],
    }, n_articles=1, titles=titles)
    assert out["home_absences"] == [] and out["coverage"] == "none"


def test_grounding_is_accent_insensitive():
    out = cb._sanitize({
        "coverage": "thin",
        "home_absences": [{"name": "Damián Pizarro", "status": "doubtful",
                           "detail": "d", "src": 0}],
        "away_absences": [], "home_context": [], "away_context": [],
    }, n_articles=1, titles=["Damian Pizarro ya entreno con A. Italiano"])
    assert len(out["home_absences"]) == 1


def test_grounding_skipped_when_titles_absent():
    """Tanpa `titles` (bentuk lama / test sanitasi murni) grounding tak dicek."""
    out = cb._sanitize({
        "coverage": "thin",
        "home_absences": [{"name": "Siapa Pun", "status": "out", "detail": "d", "src": 0}],
        "away_absences": [], "home_context": [], "away_context": [],
    }, n_articles=1)
    assert len(out["home_absences"]) == 1


# ── Dedup absensi per nama ───────────────────────────────────────────────────

def test_same_player_reported_by_many_outlets_is_one_item():
    """Absensi lazim diliput ulang banyak outlet — korpus: Bonansea 3× dari tiga
    artikel yang isinya sama. Tanpa dedup, prompt membaca "tiga pemain absen"
    dan metrik absences_total ikut menggelembung."""
    titles = ["Big blow: Alan Bonansea injured, out against Acassuso",
              "Dura baja en Colon: Bonansea sufrio un esguince y estara tres semanas",
              "Setback: Alan Bonansea injured, out against Acassuso"]
    out = cb._sanitize({
        "coverage": "rich", "home_absences": [], "home_context": [], "away_context": [],
        "away_absences": [
            {"name": "Alan Bonansea", "status": "out", "detail": "injured", "src": 0},
            {"name": "Alan Bonansea", "status": "out",
             "detail": "sprain, out for at least three weeks", "src": 1},
            {"name": "Alan Bonansea", "status": "out", "detail": "injured", "src": 2},
        ],
    }, n_articles=3, titles=titles)
    assert len(out["away_absences"]) == 1
    # Detail TERPANJANG dipertahankan — urutan artikel bukan urutan kualitas.
    assert out["away_absences"][0]["detail"] == "sprain, out for at least three weeks"
    assert out["_dropped_duplicate"] == 2
    assert out["_dropped_uncited"] == 0        # duplikat != gagal sitasi


def test_dedup_is_per_side_not_global():
    """Nama sama di dua tim adalah dua orang berbeda."""
    out = cb._sanitize({
        "coverage": "thin",
        "home_absences": [{"name": "Silva", "status": "out", "detail": "d", "src": 0}],
        "away_absences": [{"name": "Silva", "status": "out", "detail": "d", "src": 0}],
        "home_context": [], "away_context": [],
    }, n_articles=1, titles=["Silva out injured"])
    assert len(out["home_absences"]) == 1 and len(out["away_absences"]) == 1
    assert out["_dropped_duplicate"] == 0


def test_duplicate_counter_persisted(db):
    m = _match(db)
    brief = {"coverage": "thin", "away_absences": [], "home_context": [], "away_context": [],
             "home_absences": [
                 {"name": "Weverton", "status": "out", "detail": "cedera", "src": 0},
                 {"name": "weverton", "status": "out", "detail": "cedera lagi", "src": 0}]}
    out = cb.generate_context_brief(db, m, mode="shadow",
                                    fetch=_fetch_of([_art("Weverton cedera jelang laga", 2)], []),
                                    llm=lambda p: brief)
    assert out["dropped_duplicate"] == 1
    assert json.loads(db.query(Snap).one().brief_json)["_dropped_duplicate"] == 1


# ── Default mode ─────────────────────────────────────────────────────────────

def test_default_mode_is_off(db, monkeypatch):
    """Default `off` sejak 2026-08-01. Guard regresi: bila default balik ke
    `shadow`, SETIAP predict match upcoming diam-diam bayar median 9,6s (p90
    33,1s) + 1 panggilan LLM untuk hasil yang di shadow langsung dibuang."""
    monkeypatch.delenv("CONTEXT_BRIEF_MODE", raising=False)
    m = _match(db)
    fetch = _fetch_of([_art("Weverton cedera jelang laga", 2)], [])
    out = cb.generate_context_brief(db, m, fetch=fetch, llm=lambda p: _GOOD_BRIEF)
    assert out is None
    assert fetch.calls == []                 # nol jaringan
    assert db.query(Snap).count() == 0       # nol snapshot


def test_shadow_still_reachable_when_asked(db, monkeypatch):
    """Dimatikan != dihapus — fondasinya dipakai lagi saat retrieval ambil BODY."""
    monkeypatch.setenv("CONTEXT_BRIEF_MODE", "shadow")
    m = _match(db)
    out = cb.generate_context_brief(db, m,
                                    fetch=_fetch_of([_art("Weverton cedera jelang laga", 2)], []),
                                    llm=lambda p: _GOOD_BRIEF)
    assert out is not None and out["mode"] == "shadow"
    assert db.query(Snap).count() == 1
