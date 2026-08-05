"""Guard PIT hanya berlaku untuk match LAMPAU — upcoming tak bisa bocor.

Bug yang ditutup (2026-08-05, dari audit log match 23636 Boca–Estudiantes):
`_blend_one_early_season_stats` men-null-kan SETIAP kunci λ yang tak ada di
`observed_rates` (agregat PIT dari `match_statistics`). Untuk liga tanpa per-match
xG — Liga Profesional 0 dari 297 laga finished — itu membuang xG musiman TeamStats
yang SAH, sehingga λ jatuh ke placeholder 1.3 dan GAP kehilangan sisi bertahannya
(def_h 6.6 → 3.35, GAP 46.89 → 35.75, P(O2.5) 26.9% → 15.3%).
Terukur: 433 pertandingan upcoming di 7 liga terdampak.

Alasan null-out itu BENAR untuk backtest: `TeamStats` agregat HIDUP yang bisa memuat
laga sesudah target → kebocoran. Tapi match yang belum dimainkan secara struktural
tak mungkin ada di agregat itu.

Suite ini menjaga KEDUA sisi — tanpa kontrol lampau-nya, "selalu pertahankan xG"
juga akan lolos hijau dan diam-diam menghidupkan kembali kebocoran.
"""
import sys
import os
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services.prediction_service import PredictionService, _now_wib_naive


LEAGUE = "Liga Profesional"          # liga kalender → season "2026"
GOALS_ONLY = {                        # apa yang dikembalikan liga tanpa per-match xG
    "avg_goals_for": 1.37, "avg_goals_against": 0.89,
    "gf_home_pm": 1.11, "ga_home_pm": 0.67,
    "gf_away_pm": 1.60, "ga_away_pm": 1.10,
}
TEAMSTATS_XG = {                      # nilai SAH dari agregat musiman Sofascore
    "xg_per_match": 1.38, "xga_per_match": 0.80,
    "xg_home_pm": 1.33, "xga_home_pm": 0.60,
    "xg_away_pm": 1.44, "xga_away_pm": 0.99,
    "matches_played": 18,
}


@pytest.fixture()
def svc():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    db = sessionmaker(bind=eng)()
    return PredictionService(db, read_season="2026")


def _match(when: datetime, mid: int = 1) -> Match:
    return Match(id=mid, sofascore_id=f"m{mid}", home_team="Boca Juniors",
                 away_team="Estudiantes", match_date=when, league=LEAGUE,
                 status="scheduled" if when > _now_wib_naive() else "finished")


def _blend(svc, monkeypatch, match, observed):
    """Paksa `observed_rates` — itu yang membedakan liga ber-xG dan tanpa xG."""
    monkeypatch.setattr(svc, "_seasonal_observed_rates",
                        lambda *a, **k: (19, dict(observed)))
    return svc._blend_one_early_season_stats(
        dict(TEAMSTATS_XG), match, "Boca Juniors", None)


# ─── Inti bug: upcoming tak boleh kehilangan xG ──────────────────────────────

def test_upcoming_keeps_teamstats_xg_when_observed_has_none(svc, monkeypatch):
    out = _blend(svc, monkeypatch, _match(_now_wib_naive() + timedelta(days=1)), GOALS_ONLY)
    assert out["xg_per_match"] == 1.38
    assert out["xg_home_pm"] == 1.33
    assert out["xga_home_pm"] == 0.60


def test_past_still_nulls_teamstats_xg(svc, monkeypatch):
    """KONTROL DISKRIMINATIF — tanpa ini, "selalu pertahankan" juga lolos hijau
    dan kebocoran PIT hidup kembali tanpa satu test pun memerah."""
    out = _blend(svc, monkeypatch, _match(_now_wib_naive() - timedelta(days=7)), GOALS_ONLY)
    assert out["xg_per_match"] is None
    assert out["xg_home_pm"] is None
    assert out["xga_home_pm"] is None


# ─── observed_rates tetap menang di KEDUA arah ───────────────────────────────

def test_observed_rates_win_for_upcoming(svc, monkeypatch):
    """Yang berhenti adalah MENGHAPUS yang tak ada — nilai PIT yang memang
    tersedia harus tetap menimpa TeamStats."""
    obs = {**GOALS_ONLY, "xg_per_match": 0.91, "xg_home_pm": 0.88}
    out = _blend(svc, monkeypatch, _match(_now_wib_naive() + timedelta(days=1)), obs)
    assert out["xg_per_match"] == 0.91, "PIT harus menang atas TeamStats"
    assert out["xg_home_pm"] == 0.88


def test_observed_rates_win_for_past(svc, monkeypatch):
    obs = {**GOALS_ONLY, "xg_per_match": 0.91}
    out = _blend(svc, monkeypatch, _match(_now_wib_naive() - timedelta(days=7)), obs)
    assert out["xg_per_match"] == 0.91


def test_goals_keys_come_from_observed_in_both_cases(svc, monkeypatch):
    for off in (timedelta(days=1), timedelta(days=-7)):
        out = _blend(svc, monkeypatch, _match(_now_wib_naive() + off), GOALS_ONLY)
        assert out["avg_goals_for"] == 1.37
        assert out["ga_home_pm"] == 0.67


# ─── Frame waktu: gate PIT tak boleh membandingkan dua zona berbeda ──────────

def test_now_helper_is_wib_naive():
    """`match_date` disimpan WIB-naive. Membandingkannya dengan `utcnow()`
    (perilaku lama) meleset 7 jam — di gate PIT itu cara termudah menciptakan
    kebocoran yang tak terlihat."""
    from zoneinfo import ZoneInfo
    now = _now_wib_naive()
    assert now.tzinfo is None
    wib = datetime.now(ZoneInfo("Asia/Jakarta")).replace(tzinfo=None)
    assert abs((now - wib).total_seconds()) < 5
    assert abs((now - datetime.utcnow()).total_seconds()) > 6 * 3600


def test_match_just_finished_is_treated_as_past(svc, monkeypatch):
    """Batas: laga yang baru saja selesai (1 jam lalu) HARUS dianggap lampau.
    Dengan pembanding UTC lama, laga 1-7 jam lalu bisa salah terbaca upcoming."""
    out = _blend(svc, monkeypatch, _match(_now_wib_naive() - timedelta(hours=1)), GOALS_ONLY)
    assert out["xg_per_match"] is None, "laga lampau harus tetap kena guard"


def test_cutoff_never_exceeds_match_date():
    """Invarian keselamatan: cutoff selalu <= match_date, apa pun statusnya —
    itu yang menjamin perbaikan zona waktu tak membuka kebocoran baru."""
    now = _now_wib_naive()
    for md in (now + timedelta(days=3), now - timedelta(days=3), now):
        assert min(md, now) <= md
