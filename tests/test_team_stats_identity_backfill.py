"""`team_stats.canonical_team_id` — pengisian TAHAP SATU.

`team_stats` adalah satu-satunya tabel stats yang masih dikunci NAMA
(`matches`, `player_stats`, `team_stat_snapshots`, `fifa_team_rankings` sudah
terikat identitas). Sepanjang 2026-08-05/06 kita menambal gejalanya berulang
kali — alias, tie-break sadar-xG, preferensi nama-persis di UI, param
`canonical_team_id` di `GET /stats` — semuanya menambal ketiadaan satu kolom.

KONTRAK YANG DIJAGA SUITE INI: tahap satu mengisi kolom SAJA. Tak ada pembaca
yang dialihkan, jadi menjalankan tool ini tak boleh mengubah output prediksi.
Kontrol diskriminatif yang WAJIB ada: `test_read_path_is_unaffected` —
tanpa itu, perubahan yang diam-diam mengalihkan pembaca juga lolos hijau.
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (Base, TeamStats, Match, TeamCanonical,
                                     TeamAliasCanonical, TeamProviderId)
from backend.tools import backfill_team_stats_identity as B
from backend.services.team_identity_service import resolve_team_stats_row, VERIFIED_STATUSES

LIGA = "Liga Uji"


@pytest.fixture()
def db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    s = sessionmaker(bind=eng)()
    s.add(TeamCanonical(id=100, canonical_name="Klub Satu"))
    s.add(TeamProviderId(canonical_team_id=100, provider="espn", provider_team_id="1",
                         provider_team_name="Klub Satu", status=sorted(VERIFIED_STATUSES)[0]))
    s.add(TeamStats(id=1, team_name="Klub Satu", league=LIGA, season="2026", matches_played=10))
    s.add(Match(id=1, sofascore_id="m1", home_team="Klub Satu", away_team="Lawan",
                league=LIGA, status="finished", home_score=1, away_score=0))
    s.commit()
    return s


def _run(db, **kw):
    orig_s, orig_i = B.SessionLocal, B.init_db
    B.SessionLocal, B.init_db = (lambda: db), (lambda: None)
    try:
        return B.run(**kw)
    finally:
        B.SessionLocal, B.init_db = orig_s, orig_i


# ── Inti ─────────────────────────────────────────────────────────────────────

def test_dry_run_writes_nothing(db):
    stat = _run(db, apply=False)
    assert stat["filled"] == 1
    assert db.query(TeamStats).one().canonical_team_id is None


def test_apply_fills_the_column(db):
    _run(db, apply=True)
    assert db.query(TeamStats).one().canonical_team_id == 100


def test_is_idempotent(db):
    _run(db, apply=True)
    stat = _run(db, apply=True)
    assert stat["filled"] == 0 and stat["already"] == 1


def test_unresolvable_name_is_left_null_not_guessed(db):
    db.add(TeamStats(id=2, team_name="Klub Antah Berantah", league=LIGA,
                     season="2026", matches_played=3))
    db.commit()
    stat = _run(db, apply=True)
    assert stat["unresolved"] == 1
    assert db.query(TeamStats).filter(TeamStats.id == 2).one().canonical_team_id is None


def test_league_filter_scopes_the_run(db):
    db.add(TeamStats(id=3, team_name="Klub Satu", league="Liga Lain",
                     season="2026", matches_played=5))
    db.commit()
    _run(db, apply=True, league="Liga Lain")
    assert db.query(TeamStats).filter(TeamStats.id == 1).one().canonical_team_id is None
    assert db.query(TeamStats).filter(TeamStats.id == 3).one().canonical_team_id == 100


# ── Uji silang liga: melaporkan, dan `--strict` memblokir ────────────────────

def test_row_without_league_confirmation_is_reported_but_still_filled(db):
    """Keempat kelompok yang gagal uji ini sudah diperiksa dan semuanya sah
    (Carabao Cup tanpa fixture, liga yang nama match-nya baru dinormalisasi,
    entitas kembar). Memblokirnya menyisakan baris kosong tanpa manfaat."""
    db.add(TeamStats(id=4, team_name="Klub Satu", league="Liga Tanpa Dia",
                     season="2026", matches_played=7))
    db.add(Match(id=2, sofascore_id="m2", home_team="Tim Lain", away_team="Tim Lain 2",
                 league="Liga Tanpa Dia", status="finished", home_score=0, away_score=0))
    db.commit()
    stat = _run(db, apply=True)
    assert stat["unverified"] == 1
    assert db.query(TeamStats).filter(TeamStats.id == 4).one().canonical_team_id == 100


def test_strict_mode_blocks_the_same_row(db):
    """KONTROL: `--strict` harus benar-benar mengubah hasil, kalau tidak flag-nya
    kosmetik."""
    db.add(TeamStats(id=4, team_name="Klub Satu", league="Liga Tanpa Dia",
                     season="2026", matches_played=7))
    db.add(Match(id=2, sofascore_id="m2", home_team="Tim Lain", away_team="Tim Lain 2",
                 league="Liga Tanpa Dia", status="finished", home_score=0, away_score=0))
    db.commit()
    _run(db, apply=True, strict=True)
    assert db.query(TeamStats).filter(TeamStats.id == 4).one().canonical_team_id is None
    assert db.query(TeamStats).filter(TeamStats.id == 1).one().canonical_team_id == 100


def test_alias_name_counts_as_league_confirmation(db):
    """Nama di `matches` boleh berbeda dari nama `team_stats` selama keduanya
    milik identitas yang sama — persis situasi pasca-normalisasi nama."""
    db.add(TeamAliasCanonical(id=1, canonical_team_id=100, alias="Klub 1"))
    db.add(TeamStats(id=5, team_name="Klub Satu", league="Liga Alias",
                     season="2026", matches_played=9))
    db.add(Match(id=3, sofascore_id="m3", home_team="Klub 1", away_team="X",
                 league="Liga Alias", status="finished", home_score=1, away_score=1))
    db.commit()
    stat = _run(db, apply=True)
    assert stat["unverified"] == 0


# ── KONTRAK TAHAP SATU ───────────────────────────────────────────────────────

def test_read_path_is_unaffected(db):
    """Kolom terisi TIDAK boleh mengubah resolusi — pembacanya belum dialihkan.
    Tanpa test ini, perubahan yang diam-diam mengalihkan pembaca lolos hijau."""
    # Nilai diambil di MUKA: tool menutup session-nya sendiri di `finally`,
    # sehingga objek ORM yang ditangkap sebelum run jadi detached.
    row = resolve_team_stats_row(db, "Klub Satu", LIGA, canonical_team_id=100)
    assert row is not None
    before_id = row.id
    _run(db, apply=True)
    after = resolve_team_stats_row(db, "Klub Satu", LIGA, canonical_team_id=100)
    assert after is not None and after.id == before_id


def test_column_exists_on_the_model():
    assert "canonical_team_id" in TeamStats.__table__.columns
