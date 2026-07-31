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
                                    fetch=_fetch_of([_art("a", 2)], []),
                                    llm=lambda p: _GOOD_BRIEF)
    assert out["brief"]["coverage"] == "adequate"
    row = db.query(Snap).one()
    assert row.used_in_prompt is False
    assert row.kickoff_at == _KO_WIB                 # kickoff disalin (guard PIT)
    assert json.loads(row.brief_json)["home_absences"][0]["name"] == "Weverton"


def test_on_mode_marks_used_in_prompt(db):
    m = _match(db)
    cb.generate_context_brief(db, m, mode="on", fetch=_fetch_of([_art("a", 2)], []),
                              llm=lambda p: _GOOD_BRIEF)
    assert db.query(Snap).one().used_in_prompt is True


def test_snapshot_is_append_only(db):
    m = _match(db)
    for _ in range(2):
        cb.generate_context_brief(db, m, mode="shadow",
                                  fetch=_fetch_of([_art("a", 2)], []),
                                  llm=lambda p: _GOOD_BRIEF)
    assert db.query(Snap).filter(Snap.match_id == 1).count() == 2


def test_llm_failure_recorded_not_raised(db):
    m = _match(db)

    def _boom(prompt):
        raise RuntimeError("api down")

    out = cb.generate_context_brief(db, m, mode="shadow",
                                    fetch=_fetch_of([_art("a", 2)], []), llm=_boom)
    assert out["error"] and "api down" in out["error"]
    assert out["brief"]["coverage"] == "none"
    assert "api down" in db.query(Snap).one().error


# ── Sanitasi server-side (LLM tak dipercaya polos) ───────────────────────────

def test_sanitize_forces_enums_and_caps():
    dirty = {
        "coverage": "ULTRA",                                   # enum liar → none
        "home_absences": [{"name": "X", "status": "vibes", "detail": "d"}] * 20,
        "away_absences": [{"no_name": True}],                  # tanpa nama → buang
        "home_context": ["c"] * 20,
        "away_context": [],
    }
    out = cb._sanitize(dirty)
    assert len(out["home_absences"]) == cb._MAX_ITEMS
    assert out["home_absences"][0]["status"] == "doubtful"     # status liar → doubtful
    assert out["away_absences"] == []
    assert len(out["home_context"]) == cb._MAX_ITEMS
    assert out["coverage"] == "thin"      # "none" liar + ada isi → dinaikkan jujur ke thin


def test_sanitize_downgrades_empty_high_coverage():
    out = cb._sanitize({"coverage": "rich", "home_absences": [], "away_absences": [],
                        "home_context": [], "away_context": []})
    assert out["coverage"] == "none"


# ── Format prompt ────────────────────────────────────────────────────────────

def test_format_none_coverage_returns_none():
    assert cb.format_brief_for_prompt(None) is None
    assert cb.format_brief_for_prompt({"brief": cb._sanitize({"coverage": "none"})}) is None


def test_format_contains_absence_and_no_prediction_words():
    text = cb.format_brief_for_prompt({"brief": cb._sanitize(_GOOD_BRIEF)})
    assert "Weverton" in text and "out" in text
    assert "TEAM NEWS" in text
    assert "prob" not in text.lower().replace("bukan prediksi", "")
