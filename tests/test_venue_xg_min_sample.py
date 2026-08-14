"""Agregat xG venue tak boleh diterbitkan dari sampel yang terlalu tipis.

Ditemukan dari log produksi match 23904 (Rosenborg–Viking, Eliteserien): DB
menyimpan `xg_home_pm = 2.98` untuk Rosenborg, dan itu rata-rata dari **satu**
pertandingan — sementara tim itu sudah main 8 laga kandang dan xG musimnya 1.16.
Kolom tersebut adalah input PERTAMA rantai λ (`adj_lambda → xg_{venue}_pm →
xg_per_match → 1.3`), jadi satu observasi menyetir seluruh prediksi: λ mentah
2.77 untuk tim peringkat #10 melawan #2.

Petunjuk bahwa ini kelalaian, bukan desain: `_var()` di fungsi yang SAMA sudah
mensyaratkan ≥2 sampel, dan `_MIN_CURRENT_XG_MATCHES_FOR_L5 = 3` menjaga kunci
L5 — sinyal sekunder dijaga, input λ primer tidak.

Skala terukur 2026-08-15 (musim berjalan, lintas liga): 229 sisi-tim ber-venue
xG dari n=1, 262 dari n=2. Eliteserien: 12 dari 14 tim di n=1.

Kontrol yang WAJIB ada (tanpa masing-masing, implementasi salah tetap hijau):

  * `test_sufficient_sample_is_published` — tanpa ini, "selalu None" lolos dan
    seluruh venue split mati tanpa satu test pun memerah.
  * `test_variance_guard_is_untouched` — guard lama (≥2 sampel untuk varians)
    tak boleh ikut bergeser; NB bergantung padanya.
  * `test_killswitch_restores_legacy_behaviour` — memastikan knob-nya benar-benar
    mengubah hasil, bukan flag kosmetik.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models.database import Base, Match, MatchStatistics, TeamStats

LEAGUE = "Eliteserien"
SEASON = "2026"


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def _team(db, name: str) -> TeamStats:
    row = TeamStats(
        team_name=name, league=LEAGUE, season=SEASON, matches_played=14,
        xg_per_match=1.16, xga_per_match=1.51,
    )
    db.add(row)
    db.commit()
    return row


def _played(db, *, home: str, away: str, day: int, home_xg: float, away_xg: float):
    match = Match(
        home_team=home, away_team=away, league=LEAGUE,
        match_date=datetime(2026, 5, day, 18, 0), status="finished",
        home_score=1, away_score=1,
    )
    db.add(match)
    db.commit()
    db.add(MatchStatistics(match_id=match.id, home_xg=home_xg, away_xg=away_xg))
    db.commit()
    return match


def _compute(db, monkeypatch=None, min_matches: int | None = None):
    """Jalankan fungsi produksi, opsional dengan ambang berbeda."""
    import backend.api.routes as routes
    if min_matches is not None:
        monkeypatch.setattr(routes, "_MIN_VENUE_XG_MATCHES", min_matches)
    return routes._compute_venue_xg_from_stats(LEAGUE, db, season=SEASON)


# ── Inti ─────────────────────────────────────────────────────────────────────

def test_single_match_is_not_published_as_a_season_rate(db):
    """Kasus Rosenborg: 1 laga kandang → `xg_home_pm` harus None, bukan 2.98."""
    _team(db, "Rosenborg")
    _team(db, "Lawan")
    _played(db, home="Rosenborg", away="Lawan", day=3, home_xg=2.98, away_xg=0.72)

    _compute(db)

    row = db.query(TeamStats).filter_by(team_name="Rosenborg").one()
    assert row.xg_home_pm is None
    assert row.xga_home_pm is None
    # Fallback rantai λ tetap ada dan tak disentuh fungsi ini.
    assert row.xg_per_match == pytest.approx(1.16)


def test_two_matches_are_still_too_thin(db):
    _team(db, "Rosenborg")
    _team(db, "Lawan")
    for day, xg in ((3, 2.98), (10, 2.10)):
        _played(db, home="Rosenborg", away="Lawan", day=day, home_xg=xg, away_xg=0.7)

    _compute(db)

    assert db.query(TeamStats).filter_by(team_name="Rosenborg").one().xg_home_pm is None


def test_sufficient_sample_is_published(db):
    """KONTROL: pada ambang, nilainya HARUS terbit — dan benar rata-ratanya."""
    _team(db, "Rosenborg")
    _team(db, "Lawan")
    for day, xg in ((3, 3.0), (10, 2.0), (17, 1.0)):
        _played(db, home="Rosenborg", away="Lawan", day=day, home_xg=xg, away_xg=1.0)

    _compute(db)

    row = db.query(TeamStats).filter_by(team_name="Rosenborg").one()
    assert row.xg_home_pm == pytest.approx(2.0)
    assert row.xga_home_pm == pytest.approx(1.0)


def test_home_and_away_are_judged_independently(db):
    """Sampel kandang cukup tak boleh menyelamatkan sampel tandang yang tipis."""
    _team(db, "Rosenborg")
    _team(db, "Lawan")
    for day, xg in ((3, 3.0), (10, 2.0), (17, 1.0)):
        _played(db, home="Rosenborg", away="Lawan", day=day, home_xg=xg, away_xg=1.0)
    _played(db, home="Lawan", away="Rosenborg", day=24, home_xg=1.5, away_xg=2.5)

    _compute(db)

    row = db.query(TeamStats).filter_by(team_name="Rosenborg").one()
    assert row.xg_home_pm == pytest.approx(2.0)   # 3 laga → terbit
    assert row.xg_away_pm is None                 # 1 laga → ditahan


def test_overall_aggregate_uses_the_same_threshold(db):
    """`sc_xg_per_match` menempuh aturan yang sama; dua venue boleh menggabung."""
    _team(db, "Rosenborg")
    _team(db, "Lawan")
    _played(db, home="Rosenborg", away="Lawan", day=3, home_xg=3.0, away_xg=1.0)
    _played(db, home="Lawan", away="Rosenborg", day=10, home_xg=1.0, away_xg=2.0)
    _played(db, home="Lawan", away="Rosenborg", day=17, home_xg=1.0, away_xg=1.0)

    _compute(db)

    row = db.query(TeamStats).filter_by(team_name="Rosenborg").one()
    assert row.xg_home_pm is None                      # 1 laga kandang
    assert row.xg_away_pm is None                      # 2 laga tandang
    assert row.sc_xg_per_match == pytest.approx(2.0)   # 3 laga gabungan → terbit


# ── Guard lama tak boleh bergeser ────────────────────────────────────────────

def test_variance_guard_is_untouched(db):
    """Varians tetap butuh ≥2 sampel — dan tetap ditulis walau xG ditahan.

    `var_goals_*` datang dari SKOR, bukan xG; menyeretnya ikut ambang xG akan
    mematikan NegBinomial tanpa alasan.
    """
    _team(db, "Rosenborg")
    _team(db, "Lawan")
    _played(db, home="Rosenborg", away="Lawan", day=3, home_xg=2.98, away_xg=0.72)
    _played(db, home="Rosenborg", away="Lawan", day=10, home_xg=1.10, away_xg=0.90)

    _compute(db)

    row = db.query(TeamStats).filter_by(team_name="Rosenborg").one()
    assert row.xg_home_pm is None          # xG ditahan (n=2 < 3)
    assert row.var_goals_home is not None  # varians tetap terisi (n=2 ≥ 2)


# ── Killswitch ───────────────────────────────────────────────────────────────

def test_killswitch_restores_legacy_behaviour(db, monkeypatch):
    """`VENUE_XG_MIN_MATCHES=1` → perilaku lama persis (n=1 diterbitkan)."""
    _team(db, "Rosenborg")
    _team(db, "Lawan")
    _played(db, home="Rosenborg", away="Lawan", day=3, home_xg=2.98, away_xg=0.72)

    _compute(db, monkeypatch, min_matches=1)

    assert db.query(TeamStats).filter_by(
        team_name="Rosenborg").one().xg_home_pm == pytest.approx(2.98)


def test_threshold_is_tunable_upward(db, monkeypatch):
    _team(db, "Rosenborg")
    _team(db, "Lawan")
    for day, xg in ((3, 3.0), (10, 2.0), (17, 1.0)):
        _played(db, home="Rosenborg", away="Lawan", day=day, home_xg=xg, away_xg=1.0)

    _compute(db, monkeypatch, min_matches=5)

    assert db.query(TeamStats).filter_by(team_name="Rosenborg").one().xg_home_pm is None


def test_source_default_is_three():
    """Default produksi dikunci di SUMBER, bukan lewat reload modul.

    `importlib.reload(backend.api.routes)` akan membangun ulang executor +
    seluruh state modul di tengah suite — mencemari test lain demi memeriksa
    satu konstanta. Membaca literalnya dari sumber menjawab pertanyaan yang
    sama tanpa efek samping, dan tetap memerah kalau default-nya digeser
    diam-diam.
    """
    source = (Path(__file__).resolve().parents[1] / "backend/api/routes.py").read_text()
    assert 'os.getenv("VENUE_XG_MIN_MATCHES", "3")' in source

    # Konstanta runtime harus konsisten dengan env yang sedang berlaku.
    import backend.api.routes as routes
    assert routes._MIN_VENUE_XG_MATCHES == max(
        1, int(os.getenv("VENUE_XG_MIN_MATCHES", "3"))
    )
