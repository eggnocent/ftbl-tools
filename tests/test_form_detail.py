"""Form per-laga di prompt Turn 1 — `calculate_form_detail`.

Kenapa ini ada: `calculate_form` MENGAMBIL baris match lengkap dari DB lalu membuang
semuanya kecuali satu huruf W/D/L. Yang hilang — kualitas lawan, margin, venue, jarak
waktu — adalah informasi yang sudah dibayar query-nya tapi tak pernah sampai ke LLM.

Suite ini menjaga TIGA hal, dan yang pertama paling penting:
  1. Kontrak PIT: cutoff & season dihormati. Repo ini sudah dua kali digigit helper
     history tanpa cutoff (`get_team_btts_rate`, `get_team_ah_form`) — form detail
     memakai `_apply_pit_season_scope` yang SAMA, bukan jalur baca kedua.
  2. Doktrin zero-sentinel: xG 0 = "kolom kosong", bukan "nol xG".
  3. Bentuk output & urutan (lama→baru) konsisten dengan `calculate_form`.
"""
import sys
import os
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, MatchStatistics
from backend.services.form_calculator import calculate_form, calculate_form_detail


LEAGUE = "Allsvenskan"
TEAM = "Halmstads BK"


@pytest.fixture()
def db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    s = sessionmaker(bind=eng)()
    fixtures = [
        # (id, tanggal, home, away, hs, as_)
        (1, datetime(2026, 7, 4),  TEAM, "Västerås SK", 1, 3),
        (2, datetime(2026, 7, 14), "Djurgården", TEAM, 3, 0),
        (3, datetime(2026, 7, 19), TEAM, "BK Häcken", 0, 2),
        (4, datetime(2026, 7, 26), "GAIS", TEAM, 1, 1),
        # SESUDAH cutoff — tak boleh muncul (uji PIT)
        (5, datetime(2026, 8, 10), TEAM, "Malmö FF", 2, 0),
    ]
    for mid, dt, h, a, hs, as_ in fixtures:
        s.add(Match(id=mid, sofascore_id=f"x{mid}", home_team=h, away_team=a,
                    match_date=dt, league=LEAGUE, status="finished",
                    home_score=hs, away_score=as_))
    # xG hanya utk match 1 dan 3; match 3 pakai 0 = SENTINEL (kolom kosong)
    s.add(MatchStatistics(match_id=1, home_xg=0.92, away_xg=4.57))
    s.add(MatchStatistics(match_id=3, home_xg=0.0, away_xg=0.0))
    s.commit()
    return s


CUTOFF = datetime(2026, 8, 4)


# ─── 1. PIT ───────────────────────────────────────────────────────────────────

def test_cutoff_excludes_future_matches(db):
    """Laga SESUDAH kickoff tak boleh masuk. Ini yang membuat form detail aman
    dipakai backtest — tanpa cutoff, form 'terlihat' hasil yang belum terjadi."""
    rows = calculate_form_detail(TEAM, LEAGUE, db, cutoff_at=CUTOFF)
    assert all(r["date"] < CUTOFF for r in rows)
    assert "Malmö FF" not in [r["opponent"] for r in rows]


def test_without_cutoff_future_match_would_appear(db):
    """Kontrol diskriminatif: tanpa cutoff laga 10 Agustus MEMANG terambil — jadi
    test di atas benar-benar menguji cutoff, bukan kebetulan data."""
    rows = calculate_form_detail(TEAM, LEAGUE, db)
    assert "Malmö FF" in [r["opponent"] for r in rows]


def test_pit_scope_identical_to_calculate_form(db):
    """Satu sumber kebenaran: jumlah & urutan laga harus sama dengan `calculate_form`
    di scope yang sama. Kalau berbeda, ada jalur baca kedua yang bisa bocor sendiri."""
    ringkas = calculate_form(TEAM, LEAGUE, db, cutoff_at=CUTOFF).split()
    detail = [r["result"] for r in calculate_form_detail(TEAM, LEAGUE, db, cutoff_at=CUTOFF)]
    assert ringkas == detail


# ─── 2. Zero-sentinel xG ──────────────────────────────────────────────────────

def test_xg_included_when_present(db):
    rows = calculate_form_detail(TEAM, LEAGUE, db, cutoff_at=CUTOFF)
    m1 = next(r for r in rows if r["opponent"] == "Västerås SK")
    assert (m1["xg_for"], m1["xg_against"]) == (0.92, 4.57)


def test_zero_xg_treated_as_absent_not_as_zero(db):
    """Doktrin zero-sentinel repo: 0.0 = 'kolom sumber kosong', bukan nilai. Melaporkan
    '[xG 0.0-0.0]' ke LLM akan jadi klaim palsu bahwa kedua tim tak menciptakan peluang."""
    rows = calculate_form_detail(TEAM, LEAGUE, db, cutoff_at=CUTOFF)
    m3 = next(r for r in rows if r["opponent"] == "BK Häcken")
    assert m3["xg_for"] is None and m3["xg_against"] is None


def test_xg_orientation_follows_team_perspective(db):
    """Match 2 = Djurgården (H) vs TEAM (A). xG tim harus dari sisi TEAM, bukan home."""
    db.add(MatchStatistics(match_id=2, home_xg=2.66, away_xg=0.84))
    db.commit()
    rows = calculate_form_detail(TEAM, LEAGUE, db, cutoff_at=CUTOFF)
    m2 = next(r for r in rows if r["opponent"] == "Djurgården")
    assert m2["venue"] == "A"
    assert (m2["xg_for"], m2["xg_against"]) == (0.84, 2.66)


# ─── 3. Bentuk & orientasi ────────────────────────────────────────────────────

def test_ordering_is_oldest_to_newest(db):
    rows = calculate_form_detail(TEAM, LEAGUE, db, cutoff_at=CUTOFF)
    assert [r["date"] for r in rows] == sorted(r["date"] for r in rows)


def test_goals_and_result_follow_team_perspective(db):
    rows = calculate_form_detail(TEAM, LEAGUE, db, cutoff_at=CUTOFF)
    away_loss = next(r for r in rows if r["opponent"] == "Djurgården")
    assert (away_loss["venue"], away_loss["gf"], away_loss["ga"], away_loss["result"]) == ("A", 0, 3, "L")
    draw = next(r for r in rows if r["opponent"] == "GAIS")
    assert (draw["venue"], draw["result"]) == ("A", "D")


def test_last_n_respected(db):
    assert len(calculate_form_detail(TEAM, LEAGUE, db, last_n=2, cutoff_at=CUTOFF)) == 2


def test_empty_when_no_history(db):
    assert calculate_form_detail("Tim Antah Berantah", LEAGUE, db, cutoff_at=CUTOFF) == []


# ─── Formatter & toggle ───────────────────────────────────────────────────────

def test_formatter_renders_detail_and_omits_absent_xg():
    from backend.core.formatters.team import _format_team_section
    stats = {
        "form": "L L D", "matches_played": 14,
        "form_detail": [
            {"date": datetime(2026, 7, 4), "opponent": "Västerås SK", "venue": "H",
             "gf": 1, "ga": 3, "result": "L", "xg_for": 0.92, "xg_against": 4.57},
            {"date": datetime(2026, 7, 26), "opponent": "GAIS", "venue": "A",
             "gf": 1, "ga": 1, "result": "D", "xg_for": None, "xg_against": None},
        ],
    }
    out = _format_team_section("Halmstads BK", stats, None, None, "HOME")
    assert "Form per-laga" in out
    assert "vs Västerås SK 1-3 L [xG 0.92-4.57]" in out
    assert "vs GAIS 1-1 D" in out
    assert "[xG" not in out.split("vs GAIS")[1].split("\n")[0], "xG absen tak boleh dirender"


def test_formatter_silent_without_detail():
    """Pemanggil lama / toggle off → prompt bentuknya TIDAK berubah sama sekali."""
    from backend.core.formatters.team import _format_team_section
    out = _format_team_section("X", {"form": "W W W", "matches_played": 5}, None, None, "HOME")
    assert "Form per-laga" not in out


def test_toggle_expression_matches_production_source():
    """Guard anti-drift: A/B agreement-rate bergantung pada toggle ini; kalau namanya
    berubah, skrip A/B akan diam-diam mengukur dua arm yang identik."""
    import inspect
    from backend.services import domestic_cup_input_scope as input_scope
    src = inspect.getsource(input_scope.load_scoped_team_history)
    assert 'os.getenv("FORM_DETAIL_ENABLED", "true")' in src
    assert "calculate_form_detail(" in src
    assert "**history_kwargs)" in src, "harus memakai scope PIT yang sama"
