"""Dua doktrin xG legacy yang saling melengkapi.

**(1) Zero-sentinel** — 0.0 di TeamStats = "kolom kosong", bukan data. Sejak
λ-selection pindah ke `_first_not_none` (nol = nilai terobservasi), sentinel 0.0
dari baris TeamStats legacy (semuanya NT di korpus) bisa lolos menjadi λ_raw =
0.0. Sanitasi terjadi di boundary baca `_get_enriched_stats` — jalur snapshot
canonical (nol valid by design) tidak lewat sana.

**(2) No-fabrication** (commit 75c1ced, 2026-08-02) — *"never fabricate xG from
goals"*. `_apply_goals_fallback` DULU menyalin `avg_goals_for/against` ke
`xg_per_match/xga_per_match` dan `gf_*_pm` ke `xg_*_pm` untuk provider yang
kosong. Itu diretire karena **menyembunyikan coverage gap dan membuat proxy gol
tampak native**. Sekarang fungsi itu hanya men-spread estimasi OVERALL yang sudah
ter-resolve ke kunci venue; nilai yang hilang dibiarkan hilang.

Kedua doktrin menuju hal yang sama: kolom xG hanya boleh berisi xG. Yang satu
melarang sentinel 0.0 menyamar jadi nilai, yang lain melarang gol menyamar jadi
xG. Konsekuensi yang DISENGAJA dari (2): baris tanpa xG dari sumber mana pun kini
menghasilkan λ default alih-alih λ dari proxy gol — gap-nya jadi terlihat, dan
harus ditutup di sisi DATA (scraping), bukan disamarkan lagi.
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
    # xg_per_match 0.0 di-drop → boleh diisi ulang dari sumber xG RIIL (mis.
    # ms-xG dari MatchStatistics), tapi tak boleh tersisa 0.0 sentinel. Sejak
    # 75c1ced goals-proxy BUKAN lagi salah satu pengisi — lihat
    # `test_goals_are_never_fabricated_into_xg_after_drop`.
    assert d.get("xg_per_match") != 0.0
    assert d.get("xga_per_match") != 0.0


def test_goals_are_never_fabricated_into_xg_after_drop(db):
    """Doktrin (2): xG yang hilang tetap hilang — tak dikarang dari gol.

    Versi lama test ini mengassert `_apply_goals_fallback` MENGISI
    `xg_per_match` dengan `avg_goals_for` (1.8). Perilaku itu sengaja diretire
    (75c1ced): menyalin gol ke kolom xG menyembunyikan coverage gap. Jadi test
    ini di-TULIS ULANG ke doktrin baru, bukan dikembalikan ke perilaku lama.

    Setengah lain dari guard lama TETAP HIDUP dan justru yang paling penting:
    sentinel 0.0 tak boleh lolos jadi nilai (doktrin 1). Dua-duanya diuji di
    sini supaya keduanya tak bisa runtuh diam-diam sendiri-sendiri.
    """
    _nt_row_with_sentinels(db)
    svc = PredictionService(db, model="test-model")

    d = svc._apply_goals_fallback(
        svc._get_enriched_stats("Canada", "CONCACAF WC Qualifiers")
    )

    # (2) gol TIDAK dipromosikan jadi xG — gap dibiarkan terlihat.
    assert d.get("xg_per_match") is None
    assert d.get("xga_per_match") is None

    # (1) tak ada sentinel 0.0 yang tersisa di kolom keluarga xG mana pun.
    for key in _LEGACY_ZERO_SENTINEL_XG_KEYS:
        assert d.get(key) != 0.0, f"sentinel 0.0 lolos di kolom {key}"

    # Nilai venue RIIL tak boleh ikut terbuang bersama sentinel.
    assert d["xg_away_pm"] == pytest.approx(1.55)

    # Data gol tetap UTUH — ia bukan dihapus, hanya berhenti menyamar jadi xG,
    # supaya resolver ber-label (prior_xg_resolver) masih bisa memakainya.
    assert d["avg_goals_for"] == pytest.approx(1.8)
    assert d["avg_goals_against"] == pytest.approx(0.9)


def test_missing_xg_surfaces_as_default_lambda_not_a_goal_proxy(db):
    """Konsekuensi doktrin (2), dibuat EKSPLISIT sebagai guard.

    Baris tanpa xG dari sumber mana pun kini menghasilkan λ DEFAULT, bukan λ
    dari `avg_goals_for`. Ini bukan perilaku yang dirayakan — ini gap yang
    sengaja dibiarkan TERLIHAT; penutupnya ada di sisi data (scraping) dan
    penandaan `data_quality`, bukan di proxy gol.

    Test ini ada supaya pemulihan proxy secara diam-diam GAGAL dengan keras:
    kalau seseorang mengembalikannya, λ akan mengikuti gol lagi dan assertion
    di bawah langsung merah.
    """
    from backend.core.prediction.lambda_computer import compute_legacy_lambda

    for team, gf, ga in (("Hull City", 1.80, 0.90), ("Luton Town", 0.95, 1.70)):
        db.add(TeamStats(team_name=team, league="Championship", season="2025-2026",
                         matches_played=30, avg_goals_for=gf, avg_goals_against=ga))
    db.commit()
    svc = PredictionService(db, model="test-model")

    home = svc._apply_goals_fallback(svc._get_enriched_stats("Hull City", "Championship"))
    away = svc._apply_goals_fallback(svc._get_enriched_stats("Luton Town", "Championship"))
    lam_home, lam_away, _meta = compute_legacy_lambda(home, away, "Championship")

    # λ TIDAK mengikuti gol (1.80 / 0.95) — itu inti doktrinnya.
    assert lam_home != pytest.approx(1.80, abs=0.01)
    assert lam_away != pytest.approx(0.95, abs=0.01)
    # Keduanya jatuh ke default yang sama → model memang kehilangan daya beda di
    # liga tanpa xG. Itu gap yang harus ditutup dari sisi DATA.
    assert lam_home == pytest.approx(lam_away)


def test_goals_fallback_ignores_zero_venue_bucket(db):
    # Kasus Peru: gf_away_pm tersimpan 0.0 (artefak bobot/window NT) padahal
    # match log riil 10 away @0.5 gpg, sementara xg_per_match riil ada.
    # Spread venue harus dari overall xG, bukan raw gf (yang bisa menyalip xG
    # riil di λ chain karena kunci venue dibaca lebih dulu).
    # Pasangan diskriminatifnya: `test_positive_goals_venue_bucket_is_not_promoted_to_xg`
    # — di sana bucket gol POSITIF dan tetap tidak dipromosikan, jadi hasil di
    # sini bukan sekadar efek bucket yang kebetulan 0.0.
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


def test_positive_goals_venue_bucket_is_not_promoted_to_xg(db):
    """Doktrin (2) di level VENUE: bucket gol venue tak jadi xG venue.

    Versi lama mengassert `gf_away_pm=0.4` disalin ke `xg_away_pm`. Di doktrin
    baru venue xG hanya di-spread dari estimasi OVERALL yang sudah ter-resolve
    (0.922). Alasannya bukan kosmetik: di λ chain kunci VENUE dibaca LEBIH DULU
    daripada overall, jadi proxy gol di kunci venue bisa MENYALIP xG riil.

    Pasangan diskriminatifnya adalah `test_goals_fallback_ignores_zero_venue_bucket`
    (Peru, bucket 0.0). Dua-duanya kini berakhir di overall xG — bedanya, di sini
    bucket gol-nya POSITIF, jadi hanya test ini yang membuktikan bucket sah pun
    tetap tidak dipromosikan (bukan sekadar tersaring guard > 0 yang lama).
    """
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

    # venue xG = spread dari overall xG, BUKAN dari bucket gol
    assert d["xg_away_pm"] == pytest.approx(0.922)
    assert d["xga_away_pm"] == pytest.approx(1.33)
    assert d["xg_away_pm"] != pytest.approx(0.4)
    assert d["xga_away_pm"] != pytest.approx(1.5)

    # bucket gol mentah tetap ada di dict — tak dihapus, hanya tak dipromosikan
    assert d["gf_away_pm"] == pytest.approx(0.4)
    assert d["ga_away_pm"] == pytest.approx(1.5)
