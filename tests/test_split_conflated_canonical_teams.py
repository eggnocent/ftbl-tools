"""Memecah identitas yang mencampur DUA klub — dan penjaga agar tak salah pecah.

Memecah lebih berbahaya daripada menggabung: menggabungkan yang salah masih
terlacak dari satu entitas, sedangkan memecah ke entitas yang keliru menyebar
data ke dua tempat. Karena itu kontrol yang menolak (drift cid, nama tak cocok,
entitas tujuan MERGED, liga tak dipin) lebih penting daripada jalur suksesnya.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models.database import (
    Base, Match, TeamCanonical, TeamProviderId, TeamStats,
)
from backend.services import team_identity_league_pins as P
from backend.tools import split_conflated_canonical_teams as S


SRC, DST = 739, 738


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


@pytest.fixture
def wired(monkeypatch, db):
    """Injeksi SPLITS + PINS uji dan arahkan tool ke session uji."""
    def _install(splits=(), pins=()):
        monkeypatch.setattr(S, "SessionLocal", lambda: db)
        monkeypatch.setattr(S, "init_db", lambda: None)
        monkeypatch.setattr(S, "SPLITS", tuple(splits))
        monkeypatch.setattr(S, "VERIFIED_PINS", tuple(pins))
        monkeypatch.setattr(P, "VERIFIED_PINS", tuple(pins))
    return _install


def _seed(db, *, dst_status="ACTIVE"):
    db.add(TeamCanonical(id=SRC, canonical_name="Fortaleza FC", country="Colombia"))
    db.add(TeamCanonical(id=DST, canonical_name="Fortaleza", country="Brazil",
                         status=dst_status))
    db.add(TeamProviderId(canonical_team_id=SRC, provider="espn",
                          provider_team_id="name:Fortaleza",
                          provider_team_name="Fortaleza", status="AUTO_VERIFIED"))
    db.add(TeamStats(id=1, team_name="Fortaleza", league="Brasileirão Série A",
                     season="2025", canonical_team_id=SRC, matches_played=38))
    db.add(TeamStats(id=2, team_name="Fortaleza FC", league="Colombian Primera A",
                     season="2025", canonical_team_id=SRC, matches_played=20))
    db.add(Match(id=1, sofascore_id="m1", home_team="Fortaleza", away_team="Bahia",
                 league="Brasileirão Série A", home_canonical_team_id=SRC))
    db.add(Match(id=2, sofascore_id="m2", home_team="Millonarios",
                 away_team="Fortaleza FC", league="Colombian Primera A",
                 away_canonical_team_id=SRC))
    db.commit()


_MOVE = S.ProviderMove("espn", "name:Fortaleza", SRC, DST, "Fortaleza", "uji")
_TS = S.TeamStatsMove("Brasileirão Série A", SRC, DST, "uji")
_PIN = P.TeamLeaguePin("Brasileirão Série A", "Fortaleza", DST, "uji")


def _split(**kw):
    return S.Split(label="uji", **kw)


# ── A. Jalur sukses ──────────────────────────────────────────────────────────

def test_provider_mapping_is_moved(db, wired):
    _seed(db)
    wired(splits=[_split(provider_moves=(_MOVE,))])

    stat = S.run(apply=True)

    assert stat["provider_moved"] == 1
    assert db.query(TeamProviderId).one().canonical_team_id == DST


def test_team_stats_move_is_scoped_to_the_named_league(db, wired):
    """KONTROL: baris liga LAIN milik entitas yang sama tak boleh ikut pindah."""
    _seed(db)
    wired(splits=[_split(team_stats_moves=(_TS,))])

    S.run(apply=True)

    assert db.get(TeamStats, 1).canonical_team_id == DST   # Brasil, pindah
    assert db.get(TeamStats, 2).canonical_team_id == SRC   # Kolombia, tetap


def test_matches_are_repointed_from_the_pins(db, wired):
    _seed(db)
    wired(pins=[_PIN])

    stat = S.run(apply=True)

    assert stat["match_sides_moved"] == 1
    assert db.get(Match, 1).home_canonical_team_id == DST
    assert db.get(Match, 2).away_canonical_team_id == SRC  # tak dipin → tetap


def test_league_key_lie_is_corrected(db, wired):
    _seed(db)
    db.query(TeamProviderId).update({"league_key": "slv.1"})
    db.commit()
    wired(splits=[_split(league_key_fixes=(
        S.ProviderLeagueKeyFix("espn", "name:Fortaleza", SRC, "col.1", "uji"),))])

    stat = S.run(apply=True)

    assert stat["league_key_fixed"] == 1
    assert db.query(TeamProviderId).one().league_key == "col.1"


# ── B. Kontrol yang MENOLAK ─────────────────────────────────────────────────

def test_stale_source_cid_is_skipped(db, wired):
    """Allow-list menyatakan asal tertentu; kalau sudah bergeser, jangan tulis."""
    _seed(db)
    db.query(TeamProviderId).update({"canonical_team_id": 12345})
    db.commit()
    wired(splits=[_split(provider_moves=(_MOVE,))])

    stat = S.run(apply=True)

    assert stat["provider_moved"] == 0 and stat["provider_skipped"] == 1
    assert db.query(TeamProviderId).one().canonical_team_id == 12345


def test_provider_name_mismatch_is_skipped(db, wired):
    """Nama provider berubah = pemetaannya mungkin sudah bukan klub yang sama."""
    _seed(db)
    db.query(TeamProviderId).update({"provider_team_name": "Klub Lain"})
    db.commit()
    wired(splits=[_split(provider_moves=(_MOVE,))])

    stat = S.run(apply=True)

    assert stat["provider_moved"] == 0 and stat["provider_skipped"] == 1
    assert db.query(TeamProviderId).one().canonical_team_id == SRC


def test_missing_target_entity_aborts_everything(db, wired):
    """Entitas tujuan tak ada → JANGAN pecah sebagian."""
    _seed(db)
    wired(splits=[_split(provider_moves=(
        S.ProviderMove("espn", "name:Fortaleza", SRC, 999999, "Fortaleza", "uji"),))])

    stat = S.run(apply=True)

    assert stat["guard_problems"] == 1
    assert stat["provider_moved"] == 0
    assert db.query(TeamProviderId).one().canonical_team_id == SRC


def test_merged_target_entity_aborts_everything(db, wired):
    """Memindahkan ke identitas yang sudah MERGED = data hilang dari resolusi."""
    _seed(db, dst_status="MERGED")
    wired(splits=[_split(provider_moves=(_MOVE,))], pins=[_PIN])

    stat = S.run(apply=True)

    assert stat["guard_problems"] == 1
    assert db.get(Match, 1).home_canonical_team_id == SRC


def test_dry_run_writes_nothing(db, wired):
    _seed(db)
    wired(splits=[_split(provider_moves=(_MOVE,), team_stats_moves=(_TS,))],
          pins=[_PIN])

    stat = S.run(apply=False)

    assert stat["provider_moved"] == 1 and stat["match_sides_moved"] == 1
    assert db.query(TeamProviderId).one().canonical_team_id == SRC
    assert db.get(TeamStats, 1).canonical_team_id == SRC
    assert db.get(Match, 1).home_canonical_team_id == SRC


def test_rerun_is_idempotent(db, wired):
    _seed(db)
    wired(splits=[_split(provider_moves=(_MOVE,), team_stats_moves=(_TS,))],
          pins=[_PIN])

    S.run(apply=True)
    second = S.run(apply=True)

    assert second["provider_moved"] == 0
    assert second["team_stats_moved"] == 0
    assert second["match_sides_moved"] == 0
