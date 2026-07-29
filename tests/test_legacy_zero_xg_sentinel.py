"""Zero-sentinel xG legacy: 0.0 di TeamStats = "kolom kosong", bukan data.

Sejak λ-selection pindah ke `_first_not_none` (nol = nilai terobservasi),
sentinel 0.0 dari baris TeamStats legacy (semuanya NT di korpus) bisa lolos
menjadi λ_raw = 0.0. Sanitasi terjadi di boundary baca `_get_enriched_stats`
— jalur snapshot canonical (nol valid by design) tidak lewat sana.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.models.database import Base, TeamStats
from backend.services.prediction_service import (
    PredictionService,
    _LEGACY_ZERO_SENTINEL_XG_KEYS,
    _drop_zero_xg_sentinels,
    _xg_or_none,
)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


# ── Pure helpers ─────────────────────────────────────────────────────────────

def test_drop_zero_xg_sentinels_nulls_zero_and_keeps_positive():
    d = {
        "xg_per_match": 0.0,
        "xga_per_match": 1.42,
        "xg_home_pm": 0,
        "xg_last5": None,
        "avg_goals_for": 0.0,      # bukan keluarga xG — tak boleh disentuh
        "matches_played": 0,       # bukan keluarga xG — tak boleh disentuh
    }
    dropped = _drop_zero_xg_sentinels(d)

    assert set(dropped) == {"xg_per_match", "xg_home_pm"}
    assert d["xg_per_match"] is None
    assert d["xg_home_pm"] is None
    assert d["xga_per_match"] == 1.42
    assert d["avg_goals_for"] == 0.0
    assert d["matches_played"] == 0


def test_xg_or_none_treats_zero_as_missing():
    assert _xg_or_none(0.0) is None
    assert _xg_or_none(0) is None
    assert _xg_or_none(None) is None
    assert _xg_or_none(1.3) == 1.3


def test_sentinel_key_list_covers_lambda_selection_chain():
    # Kunci yang dibaca _first_not_none di llm_service/lambda_computer wajib
    # tercakup — kalau chain λ berubah, daftar ini harus ikut direview.
    for key in ("xg_per_match", "xg_home_pm", "xg_away_pm",
                "xg_last5", "xg_home_last5", "xg_away_last5"):
        assert key in _LEGACY_ZERO_SENTINEL_XG_KEYS


# ── Boundary integration: _get_enriched_stats ────────────────────────────────

def _nt_row_with_sentinels(db, team_name="Canada"):
    db.add(TeamStats(
        team_name=team_name,
        league="CONCACAF WC Qualifiers",
        season=None,
        matches_played=12,
        avg_goals_for=1.8,
        avg_goals_against=0.9,
        xg_per_match=0.0,       # sentinel: synthetic xG tak terisi
        xga_per_match=0.0,
        xg_home_pm=0.0,
        xg_last5=0.0,
        xg_away_pm=1.55,        # nilai riil — wajib selamat
    ))
    db.commit()


def test_enriched_stats_drops_legacy_zero_xg(db):
    _nt_row_with_sentinels(db)
    svc = PredictionService(db, model="test-model")

    d = svc._get_enriched_stats("Canada", "CONCACAF WC Qualifiers")

    assert d["xg_away_pm"] == 1.55
    assert d["xg_home_pm"] is None
    assert d["xg_last5"] is None
    # xg_per_match 0.0 di-drop → fallback boleh mengisi ulang dari sumber RIIL
    # (ms-xG / goals-proxy), tapi tak boleh tersisa 0.0 sentinel.
    assert d.get("xg_per_match") != 0.0
    assert d.get("xga_per_match") != 0.0


def test_enriched_stats_goals_fallback_reactivates_after_drop(db):
    # Pra-fix: xg_per_match=0.0 memblokir goals-fallback (cek `is None`) DAN
    # di-treat sebagai λ oleh _first_not_none → dua-duanya salah. Pasca-drop,
    # _apply_goals_fallback mengisi proxy dari avg_goals sesuai desainnya.
    _nt_row_with_sentinels(db)
    svc = PredictionService(db, model="test-model")

    d = svc._apply_goals_fallback(
        svc._get_enriched_stats("Canada", "CONCACAF WC Qualifiers")
    )

    assert d["xg_per_match"] == pytest.approx(1.8)   # proxy avg_goals_for
    assert d["xga_per_match"] == pytest.approx(0.9)  # proxy avg_goals_against


def test_goals_fallback_ignores_zero_venue_bucket(db):
    # Kasus Peru: gf_away_pm tersimpan 0.0 (artefak bobot/window NT) padahal
    # match log riil 10 away @0.5 gpg, sementara xg_per_match riil ada.
    # Venue-proxy 0.0 tak boleh dipakai; spread venue harus dari overall xG,
    # bukan raw gf (yang bisa menyalip xG riil di λ chain).
    db.add(TeamStats(
        team_name="Peru",
        league="National Team",
        season="NT",
        matches_played=21,
        avg_goals_for=0.29,
        avg_goals_against=1.14,
        xg_per_match=0.689,
        xga_per_match=1.14,
        gf_away_pm=0.0,          # bucket artefak
        ga_away_pm=0.0,
        xg_away_pm=0.0,          # sentinel
        xga_away_pm=0.0,
    ))
    db.commit()
    svc = PredictionService(db, model="test-model")

    d = svc._apply_goals_fallback(svc._get_enriched_stats("Peru", "FIFA Friendlies"))

    # λ chain (away): xg_away_last5 → xg_away_pm → ... harus dapat overall xG
    assert d["xg_away_pm"] == pytest.approx(0.689)
    assert d["xga_away_pm"] == pytest.approx(1.14)


def test_goals_fallback_keeps_positive_venue_bucket(db):
    db.add(TeamStats(
        team_name="Chile",
        league="National Team",
        season="NT",
        matches_played=21,
        avg_goals_for=0.43,
        avg_goals_against=1.33,
        xg_per_match=0.922,
        xga_per_match=1.33,
        gf_away_pm=0.4,
        ga_away_pm=1.5,
    ))
    db.commit()
    svc = PredictionService(db, model="test-model")

    d = svc._apply_goals_fallback(svc._get_enriched_stats("Chile", "FIFA Friendlies"))

    assert d["xg_away_pm"] == pytest.approx(0.4)     # venue bucket riil dipakai
    assert d["xga_away_pm"] == pytest.approx(1.5)
