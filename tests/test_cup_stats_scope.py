"""Laga CUP: agregat PIT & baseline harus mengikuti kompetisi ASAL statistik.

Bug yang ditutup (2026-08-05, dilaporkan dari UI untuk match 48715
Fortaleza–Palmeiras, Copa do Brasil): `_get_enriched_stats` SUDAH benar jatuh ke
liga domestik tim (`Stats fallback: … [Copa do Brasil] (0 games) →
[Brasileirão Série B] (20 games)`), tapi `_blend_one_early_season_stats`
kemudian meng-agregasi PIT **di dalam CUP** — sampelnya 1 laga, tanpa xG, dan
tanpa baris TeamStats musim lalu. Guard PIT lalu menghapus setiap kunci λ yang
tak ada di agregat itu, sehingga stats domestik yang sudah benar ditemukan IKUT
TERBUANG: `xG/M 0.79 → None`, `avg_goals_for 1.15 → 0.0`, λ jatuh ke default 1.3
dan `data_quality` turun ke LOW. Terukur: 139 dari 143 laga cup upcoming
terdampak (234 sisi-tim, 224 di antaranya punya xG).

Kontrol diskriminatif yang WAJIB ada: `test_league_match_scope_is_unchanged`
(fix tak boleh menggeser laga liga biasa) dan `test_pit_cutoff_still_holds`
(memperluas cakupan KOMPETISI tak boleh memperluas cakupan WAKTU).

Tanggal dibuat RELATIF terhadap sekarang: `cutoff_at = min(kickoff, sekarang)`,
jadi fixture bertanggal tetap akan lapuk seiring waktu.
"""
import sys
import os
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, TeamStats, MatchStatistics
from backend.services.prediction_service import PredictionService
from backend.scraper.espn import canonical_season

CUP = "Copa Uji"
LIGA = "Liga Domestik Uji"
TEAM = "Klub Uji"

NOW = datetime.utcnow()
SEASON = canonical_season(LIGA)
PAST = [NOW - timedelta(days=d) for d in (25, 20, 15, 10, 5)]   # 5 laga domestik
FUTURE_KICKOFF = NOW + timedelta(days=10)
PAST_KICKOFF = NOW - timedelta(days=12)                          # untuk uji clamp kickoff


@pytest.fixture()
def svc():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    db = sessionmaker(bind=eng)()
    db.add(TeamStats(team_name=TEAM, league=LIGA, season=SEASON, matches_played=12,
                     xg_per_match=1.62, xga_per_match=1.05,
                     avg_goals_for=1.5, avg_goals_against=1.0))
    for i, when in enumerate(PAST):
        db.add(Match(id=100 + i, sofascore_id=f"d{i}", home_team=TEAM,
                     away_team=f"Lawan{i}", league=LIGA, match_date=when,
                     status="finished", home_score=2, away_score=1))
        db.add(MatchStatistics(id=100 + i, match_id=100 + i,
                               home_xg=1.7, away_xg=0.9))
    # Satu laga CUP — sampel yang dulu dipakai (dan merusak).
    db.add(Match(id=200, sofascore_id="c0", home_team=TEAM, away_team="LawanCup",
                 league=CUP, match_date=NOW - timedelta(days=8),
                 status="finished", home_score=0, away_score=0))
    db.commit()
    return PredictionService(db)


def _cup_match(when=None, mid=999):
    return Match(id=mid, sofascore_id=f"t{mid}", home_team=TEAM, away_team="Lawan Final",
                 league=CUP, match_date=when or FUTURE_KICKOFF, status="scheduled")


def _stats(source=LIGA):
    return {"stats_source": source, "league": source, "matches_played": 12,
            "xg_per_match": 1.62, "xga_per_match": 1.05,
            "avg_goals_for": 1.5, "avg_goals_against": 1.0}


# ── Inti bug ─────────────────────────────────────────────────────────────────

def test_cup_match_keeps_xg_instead_of_falling_to_default(svc):
    """Sebelum fix nilainya jadi None → λ default 1.3 → data_quality LOW."""
    out = svc._blend_one_early_season_stats(_stats(), _cup_match(), TEAM, None)
    assert out["xg_per_match"] is not None and out["xg_per_match"] > 0


def test_cup_match_aggregates_domestic_not_cup(svc):
    out = svc._blend_one_early_season_stats(_stats(), _cup_match(), TEAM, None)
    assert out["seasonal_blend"]["current_completed_matches"] == len(PAST)


def test_single_cup_game_does_not_replace_goal_rates(svc):
    """Bukti kerusakan lama: satu laga cup 0-0 menyeret `avg_goals_for` ke 0.0."""
    out = svc._blend_one_early_season_stats(_stats(), _cup_match(), TEAM, None)
    assert out["avg_goals_for"] == pytest.approx(2.0), "rata-rata 5 laga liga, bukan 1 laga cup"


def test_scope_argument_selects_the_competition(svc):
    n_liga, rates = svc._seasonal_observed_rates(_cup_match(), TEAM, SEASON, league=LIGA)
    assert n_liga == len(PAST)
    assert rates["avg_goals_for"] == pytest.approx(2.0)
    assert rates["xg_per_match"] == pytest.approx(1.7)


# ── KONTROL DISKRIMINATIF ────────────────────────────────────────────────────

def test_league_match_scope_is_unchanged(svc):
    """Laga liga biasa (stats_source == kompetisi match) tak boleh bergeser."""
    lm = Match(id=888, sofascore_id="lm", home_team=TEAM, away_team="Lawan",
               league=LIGA, match_date=FUTURE_KICKOFF, status="scheduled")
    out = svc._blend_one_early_season_stats(_stats(), lm, TEAM, None)
    assert out["seasonal_blend"]["current_completed_matches"] == len(PAST)


def test_cup_scoped_aggregate_would_have_been_one_match(svc):
    """Mengunci PREMIS bug: di dalam cup memang cuma 1 laga."""
    n, _ = svc._seasonal_observed_rates(_cup_match(), TEAM, SEASON, league=CUP)
    assert n == 1


def test_default_scope_is_the_match_competition(svc):
    """Tanpa argumen `league`, perilakunya persis seperti sebelum fix."""
    n, _ = svc._seasonal_observed_rates(_cup_match(), TEAM, SEASON)
    assert n == 1


def test_pit_cutoff_still_holds(svc):
    """Memperluas cakupan KOMPETISI tak boleh memperluas cakupan WAKTU:
    laga domestik SESUDAH kickoff cup tak boleh ikut terhitung."""
    n, _ = svc._seasonal_observed_rates(_cup_match(when=PAST_KICKOFF, mid=777),
                                        TEAM, SEASON, league=LIGA)
    expected = sum(1 for d in PAST if d < PAST_KICKOFF)
    assert n == expected < len(PAST), "cutoff kickoff harus tetap memotong"


def test_cache_key_separates_scopes(svc):
    """Dua cakupan untuk match yang sama tak boleh saling menimpa cache."""
    m = _cup_match()
    assert svc._seasonal_observed_rates(m, TEAM, SEASON, league=CUP)[0] == 1
    assert svc._seasonal_observed_rates(m, TEAM, SEASON, league=LIGA)[0] == len(PAST)
    assert svc._seasonal_observed_rates(m, TEAM, SEASON, league=CUP)[0] == 1
