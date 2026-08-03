"""Peringkat pemilihan baris TeamStats domestik (`_find_domestic_league_stats`).

Cacat yang dijaga: dulu peringkatnya HANYA `matches_played`. Itu benar selama
ada baris untuk musim yang di-resolve, tapi di jendela ROLLOVER (musim berjalan
belum di-scrape) filter `seasoned` kosong dan tie-break berubah diam-diam jadi
"paling banyak main sepanjang sejarah" → memilih musim lama / divisi lama.

Terukur di produksi 2026-08-02: Lazio memakai Serie A 24/25 (mp 38, xG sentinel
0.0) alih-alih 25/26 (mp 35, xG 1.22 riil); Burnley memakai Championship 24/25
(mp 46) alih-alih Premier League 25/26 (mp 35, xG 0.97). Selama proxy goals→xG
masih hidup cacat ini tak terlihat — λ tetap terisi dari `avg_goals_for`.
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
    _MIN_MATCHES_FOR_COMPETITION_STATS,
    _row_has_real_xg,
    _season_start_year,
)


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


def _row(db, team, league, season, mp, *, xg=None, gf=1.2):
    db.add(TeamStats(team_name=team, league=league, season=season,
                     matches_played=mp, avg_goals_for=gf, avg_goals_against=1.0,
                     xg_per_match=xg))


# ── helper murni ─────────────────────────────────────────────────────────────

def test_season_start_year_handles_both_canonical_formats():
    assert _season_start_year("2025-2026") == 2025      # liga Eropa
    assert _season_start_year("2025") == 2025           # liga kalender
    # Perbandingan STRING akan salah begitu dua format bercampur; int tidak.
    assert _season_start_year("2025-2026") > _season_start_year("2024-2025")


def test_season_start_year_rejects_non_numeric_sentinels():
    for sentinel in (None, "", "NT", "PIT", "NT_PIT"):
        assert _season_start_year(sentinel) == -1


def test_row_has_real_xg_follows_zero_sentinel_doctrine():
    assert _row_has_real_xg(TeamStats(team_name="A", xg_per_match=1.2))
    # 0.0 = "kolom kosong", BUKAN "tim tak menghasilkan xG"
    assert not _row_has_real_xg(TeamStats(team_name="A", xg_per_match=0.0))
    assert not _row_has_real_xg(TeamStats(team_name="A"))
    # kolom keluarga xG mana pun cukup (dipakai dari daftar sanitizer yang sama)
    assert _row_has_real_xg(TeamStats(team_name="A", ws_xg_per_match=0.9))
    assert _row_has_real_xg(TeamStats(team_name="A", xg_away_pm=0.7))


# ── perilaku seleksi ─────────────────────────────────────────────────────────

def test_newer_season_beats_older_row_with_more_matches(db):
    """Kasus Lazio: musim berjalan belum ada → jangan jatuh ke 'terbanyak main'."""
    _row(db, "Lazio", "Serie A", "2024-2025", 38, xg=None)   # lebih banyak main
    _row(db, "Lazio", "Serie A", "2025-2026", 35, xg=1.22)   # lebih baru + xG riil
    db.commit()

    picked = PredictionService(db, model="t")._find_domestic_league_stats("Lazio")
    assert picked.season == "2025-2026"
    assert picked.xg_per_match == pytest.approx(1.22)


def test_current_division_beats_stale_lower_division(db):
    """Kasus Burnley: tim Premier League tak boleh dinilai dari Championship musim lalu."""
    _row(db, "Burnley", "Championship", "2024-2025", 46, xg=None)
    _row(db, "Burnley", "Premier League", "2025-2026", 35, xg=0.97)
    db.commit()

    picked = PredictionService(db, model="t")._find_domestic_league_stats("Burnley")
    assert picked.league == "Premier League"
    assert picked.season == "2025-2026"


def test_thin_newest_row_does_not_beat_mature_older_row(db):
    """Guard kematangan: recency tidak boleh mengalahkan ukuran sampel yang layak.

    Tanpa tingkat MATANG di peringkat, satu baris musim baru ber-mp=1 akan
    menang atas musim penuh sebelumnya — menukar satu cacat dengan cacat lain.
    """
    _row(db, "Genoa", "Serie A", "2024-2025", 38, xg=1.1)
    _row(db, "Genoa", "Serie A", "2025-2026", 1, xg=1.9)
    db.commit()

    picked = PredictionService(db, model="t")._find_domestic_league_stats("Genoa")
    assert picked.season == "2024-2025"
    assert picked.matches_played >= _MIN_MATCHES_FOR_COMPETITION_STATS


def test_real_xg_breaks_tie_within_same_season(db):
    """Antar baris SEMUSIM (mis. artefak split-brain rollover), xG riil menang —
    walau `matches_played`-nya lebih kecil."""
    _row(db, "Palermo", "Serie B", "2025-2026", 30, xg=None)
    _row(db, "Palermo", "Serie A", "2025-2026", 26, xg=1.05)
    db.commit()

    picked = PredictionService(db, model="t")._find_domestic_league_stats("Palermo")
    assert picked.league == "Serie A"
    assert picked.xg_per_match == pytest.approx(1.05)


def test_matches_played_still_breaks_final_tie(db):
    """Maksud asli peringkat lama dipertahankan sebagai tie-break TERAKHIR."""
    _row(db, "Empoli", "Serie A", "2025-2026", 22, xg=1.10)
    _row(db, "Empoli", "Serie B", "2025-2026", 34, xg=1.10)
    db.commit()

    picked = PredictionService(db, model="t")._find_domestic_league_stats("Empoli")
    assert picked.matches_played == 34


def test_selection_is_discriminative_vs_old_rule(db):
    """Kontrol: aturan LAMA (max matches_played) memilih baris BERBEDA di kasus
    Lazio/Burnley. Tanpa kontrol ini, test di atas bisa lolos untuk aturan yang
    sebenarnya belum berubah."""
    _row(db, "Lazio", "Serie A", "2024-2025", 38, xg=None)
    _row(db, "Lazio", "Serie A", "2025-2026", 35, xg=1.22)
    db.commit()

    rows = db.query(TeamStats).filter(TeamStats.team_name == "Lazio").all()
    old_rule = max(rows, key=lambda r: r.matches_played or 0)
    new_rule = PredictionService(db, model="t")._find_domestic_league_stats("Lazio")

    assert old_rule.season == "2024-2025"      # aturan lama memang salah pilih
    assert new_rule.season == "2025-2026"
    assert old_rule.season != new_rule.season
