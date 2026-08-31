"""Dedupe `team_stats` ganda — dan penjaga agar tak menggabungkan DUA SUMBER.

Konteks (2026-08-31): `_save_sofascore_team_stats` menolak menulis dengan
`duplicate TeamStats write target …` saat dua baris se-(liga, musim) menunjuk
klub yang sama. Menghapus salah satunya mudah; yang sulit adalah TIDAK merusak
apa pun sambil melakukannya.

Yang paling penting di suite ini bukan "duplikat hilang" melainkan KONTROL
DISKRIMINATIF-nya. Tanpa `test_rejects_when_loser_has_more_matches` dan
`test_rejects_when_loser_is_not_older`, implementasi "gabungkan apa saja yang
provider ID-nya sama" juga lolos hijau — dan baris Europa League mp=8 akan
diisi rate per-laga dari sampel mp=10, membuat barisnya bohong tentang ukuran
sampelnya sendiri (`matches_played` adalah input gate thin-sample dan NB).
Tanpa `test_rejects_canonical_mismatch_without_provider_anchor`, dua klub
berbeda bisa lebur permanen.
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models.database import (
    Base, TeamCanonical, TeamProviderId, TeamStats, TeamXgEstimate,
)
from backend.tools import dedupe_duplicate_team_stats as D


LG = "Liga Uji"
SEASON = "2026"
OLD = datetime(2026, 7, 29, 3, 0)
NEW = datetime(2026, 8, 24, 4, 0)


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _row(db, rid, name, *, mp, updated, canonical=None, sofa=None, **fields):
    row = TeamStats(
        id=rid, team_name=name, league=LG, season=SEASON,
        matches_played=mp, updated_at=updated,
        canonical_team_id=canonical, sofascore_team_id=sofa, **fields,
    )
    db.add(row)
    return row


def _run(db, apply, league=None):
    """Jalankan tool terhadap session uji (SessionLocal + init_db di-stub)."""
    original_session, original_init = D.SessionLocal, D.init_db
    D.SessionLocal = lambda: db
    D.init_db = lambda: None
    try:
        return D.run(apply=apply, league=league)
    finally:
        D.SessionLocal, D.init_db = original_session, original_init


# ── A. Klaster yang MEMANG duplikat ──────────────────────────────────────────

def test_shared_provider_id_is_merged_into_the_newest_richer_row(db):
    _row(db, 1, "Club Atlético Belgrano", mp=21, updated=OLD, sofa=3203,
         xg_per_match=1.03, xg_home_pm=1.11)
    _row(db, 2, "Belgrano (Córdoba)", mp=26, updated=NEW, sofa=3203,
         canonical=10, sc_xg_per_match=1.2)
    db.commit()

    stat = _run(db, apply=True)

    assert stat["deleted"] == 1
    rows = db.query(TeamStats).all()
    assert [r.id for r in rows] == [2]
    # Kolom yang hanya dimiliki baris lama IKUT terselamatkan.
    assert rows[0].xg_per_match == 1.03
    assert rows[0].xg_home_pm == 1.11


def test_shared_canonical_id_without_provider_id_is_merged(db):
    _row(db, 1, "Bucaramanga", mp=20, updated=OLD, canonical=7, xg_per_match=1.03)
    _row(db, 2, "Atlético Bucaramanga", mp=24, updated=NEW, canonical=7,
         sc_xg_per_match=1.1)
    db.commit()

    assert _run(db, apply=True)["deleted"] == 1
    assert db.query(TeamStats).one().id == 2


def test_merge_never_overwrites_a_value_the_survivor_already_has(db):
    _row(db, 1, "Lama", mp=20, updated=OLD, sofa=99, avg_goals_for=0.5)
    _row(db, 2, "Baru", mp=24, updated=NEW, sofa=99, avg_goals_for=1.7,
         sc_xg_per_match=1.1)
    db.commit()

    _run(db, apply=True)

    assert db.query(TeamStats).one().avg_goals_for == 1.7


def test_updated_at_never_moves_backwards(db):
    """`updated_at` = batas atas PIT; memundurkannya membuka kebocoran.

    ORM menstempelnya ulang ke waktu penggabungan (`onupdate`) — maju, bukan
    mundur. Yang diuji di sini adalah ARAH-nya, bukan nilai persisnya.
    """
    _row(db, 1, "Lama", mp=20, updated=OLD, sofa=99, xg_per_match=1.0)
    _row(db, 2, "Baru", mp=24, updated=NEW, sofa=99, sc_xg_per_match=1.1)
    db.commit()

    _run(db, apply=True)

    assert db.query(TeamStats).one().updated_at >= NEW


def test_loser_xg_estimates_are_deleted_not_repointed(db):
    _row(db, 1, "Lama", mp=20, updated=OLD, sofa=99, xg_per_match=1.0)
    _row(db, 2, "Baru", mp=24, updated=NEW, sofa=99, sc_xg_per_match=1.1)
    db.add(TeamXgEstimate(
        team_stats_id=1, league=LG, season=SEASON, team_name="Lama",
        xg_per_match=1.0, xga_per_match=1.0, source="s", confidence_haircut=0.1,
        model_version="v1", training_cutoff_season="2025", training_rows=10,
        provenance_json={}, created_at=OLD, updated_at=OLD,
    ))
    db.commit()

    _run(db, apply=True)

    assert db.query(TeamXgEstimate).count() == 0


# ── B. Kontrol diskriminatif — yang TIDAK boleh disentuh ─────────────────────

def test_distinct_clubs_in_the_same_season_are_untouched(db):
    _row(db, 1, "Klub A", mp=20, updated=OLD, sofa=11, canonical=1)
    _row(db, 2, "Klub B", mp=24, updated=NEW, sofa=22, canonical=2)
    db.commit()

    stat = _run(db, apply=True)

    assert stat["clusters"] == 0 and stat["deleted"] == 0
    assert db.query(TeamStats).count() == 2


def test_rejects_when_loser_has_more_matches(db):
    """Kelas Europa League: mp=8 (fase liga) vs mp=10 — dua CAKUPAN berbeda."""
    _row(db, 1, "FC Viktoria Plzeň", mp=10, updated=OLD, sofa=44, avg_shots=12.0)
    _row(db, 2, "Viktoria Plzen", mp=8, updated=NEW, sofa=44, xg_per_match=1.4)
    db.commit()

    stat = _run(db, apply=True)

    assert stat["rejected"] == 1 and stat["deleted"] == 0
    assert db.query(TeamStats).count() == 2
    assert db.get(TeamStats, 2).avg_shots is None


def test_rejects_when_loser_is_not_older(db):
    """`updated_at` sama = ditulis dua SUMBER, bukan dua titik waktu."""
    _row(db, 1, "Diosgyori VTK", mp=25, updated=NEW, canonical=5)
    _row(db, 2, "Diósgyőri VTK", mp=31, updated=NEW, canonical=5)
    db.commit()

    stat = _run(db, apply=True)

    assert stat["rejected"] == 1 and stat["deleted"] == 0
    assert db.query(TeamStats).count() == 2


def test_rejects_canonical_mismatch_without_provider_anchor(db):
    _row(db, 1, "Klub Satu", mp=20, updated=OLD, canonical=1, sofa=None)
    _row(db, 2, "Klub Dua", mp=24, updated=NEW, canonical=2, sofa=None)
    # Dipaksa satu klaster lewat provider id bersama yang TIDAK terverifikasi.
    db.query(TeamStats).filter(TeamStats.id == 1).update({"sofascore_team_id": 77})
    db.query(TeamStats).filter(TeamStats.id == 2).update({"sofascore_team_id": 77})
    db.commit()

    stat = _run(db, apply=True)

    assert stat["rejected"] == 1 and stat["deleted"] == 0
    assert db.query(TeamStats).count() == 2


def test_verified_provider_anchor_decides_the_survivor(db):
    """Provider ID terverifikasi = pernyataan provider bahwa ini SATU klub.

    Baris yang bertahan harus yang canonical-nya disepakati provider; kalau
    tidak, statistiknya akan mengaku sebagai identitas yang provider bantah.
    """
    db.add(TeamCanonical(id=340, canonical_name="Alianza FC"))
    db.add(TeamCanonical(id=2305, canonical_name="Alianza Valledupar FC"))
    db.add(TeamProviderId(
        canonical_team_id=340, provider="sofascore", provider_team_id="504899",
        provider_team_name="Alianza FC", status="AUTO_VERIFIED",
    ))
    _row(db, 1, "Alianza Valledupar FC", mp=20, updated=OLD, canonical=2305,
         sofa=504899, xg_per_match=0.75)
    _row(db, 2, "Alianza FC", mp=23, updated=NEW, canonical=340, sofa=504899,
         sc_xg_per_match=1.0)
    db.commit()

    assert _run(db, apply=True)["deleted"] == 1
    survivor = db.query(TeamStats).one()
    assert survivor.id == 2 and survivor.canonical_team_id == 340
    assert survivor.xg_per_match == 0.75


def test_pit_sentinel_seasons_are_never_touched(db):
    _row(db, 1, "Klub", mp=20, updated=OLD, sofa=99)
    _row(db, 2, "Klub", mp=24, updated=NEW, sofa=99)
    for rid in (1, 2):
        db.query(TeamStats).filter(TeamStats.id == rid).update({"season": "PIT"})
    db.commit()

    assert _run(db, apply=True)["clusters"] == 0
    assert db.query(TeamStats).count() == 2


def test_dry_run_writes_nothing(db):
    _row(db, 1, "Lama", mp=20, updated=OLD, sofa=99, xg_per_match=1.0)
    _row(db, 2, "Baru", mp=24, updated=NEW, sofa=99, sc_xg_per_match=1.1)
    db.commit()

    stat = _run(db, apply=False)

    assert stat["deleted"] == 1              # dilaporkan
    assert db.query(TeamStats).count() == 2  # tapi tak ditulis
    assert db.get(TeamStats, 2).xg_per_match is None


def test_league_filter_limits_the_blast_radius(db):
    _row(db, 1, "Lama", mp=20, updated=OLD, sofa=99, xg_per_match=1.0)
    _row(db, 2, "Baru", mp=24, updated=NEW, sofa=99)
    other = TeamStats(id=3, team_name="X", league="Liga Lain", season=SEASON,
                      matches_played=20, updated_at=OLD, sofascore_team_id=55)
    other2 = TeamStats(id=4, team_name="Y", league="Liga Lain", season=SEASON,
                       matches_played=24, updated_at=NEW, sofascore_team_id=55)
    db.add_all([other, other2])
    db.commit()

    _run(db, apply=True, league="Liga Lain")

    assert {r.id for r in db.query(TeamStats).all()} == {1, 2, 4}
