"""Baris `matches` ganda untuk satu pertandingan — penggabungan & pencegahannya.

Temuan 2026-08-05: 672 klaster, 605 di antaranya berselisih tepat 7,0 jam (satu
sumber menulis UTC, satu WIB). Dedup ingest membandingkan `match_date` EKSAK
sehingga selisih itu meleset dan baris kedua disisipkan. Akibatnya
`form_calculator` dan `dc_ratings` menghitung satu pertandingan DUA KALI.

Kontrol diskriminatif yang WAJIB ada: `test_rejects_cluster_with_conflicting_scores`
dan `test_does_not_merge_distinct_fixtures`. Tanpa keduanya, implementasi
"gabungkan apa pun yang tim & tanggalnya sama" juga lolos hijau — dan menghapus
hasil pertandingan yang sah.
"""
import sys
import os
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, MatchProviderId, Prediction, MatchStatistics
from backend.tools import dedupe_duplicate_matches as D

LG = "Liga Uji"
BASE = datetime(2026, 3, 14, 15, 30)


@pytest.fixture()
def db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng)()


def _pair(db, *, hs=1, as_=0, hs2=1, as2=0, offset_h=7, ids=(1, 2)):
    """Pola nyata: pertandingan sama, dua baris, selisih 7 jam (UTC vs WIB)."""
    db.add(Match(id=ids[0], sofascore_id="A", home_team="AIK", away_team="Hacken",
                 league=LG, match_date=BASE, status="finished",
                 home_score=hs, away_score=as_))
    db.add(Match(id=ids[1], sofascore_id="B", home_team="AIK", away_team="Hacken",
                 league=LG, match_date=BASE + timedelta(hours=offset_h),
                 status="finished", home_score=hs2, away_score=as2))
    db.commit()


def _run(db, apply):
    orig = D.SessionLocal
    D.SessionLocal, orig_init = (lambda: db), D.init_db
    D.init_db = lambda: None
    try:
        return D.run(apply=apply)
    finally:
        D.SessionLocal, D.init_db = orig, orig_init


# ── Kontrol diskriminatif ────────────────────────────────────────────────────

def test_rejects_cluster_with_conflicting_scores(db):
    """Skor berbeda = bukan pertandingan yang sama (atau salah satunya rusak).
    Menggabungkannya akan MENGHAPUS hasil yang sah."""
    _pair(db, hs=0, as_=0, hs2=0, as2=3)
    stat = _run(db, apply=True)
    assert stat["rejected"] == 1 and stat["deleted"] == 0
    assert db.query(Match).count() == 2


def test_does_not_merge_distinct_fixtures(db):
    """Tim sama, TANGGAL berbeda = dua pertandingan (kandang-tandang, replay)."""
    db.add(Match(id=1, sofascore_id="A", home_team="AIK", away_team="Hacken",
                 league=LG, match_date=BASE, status="finished", home_score=1, away_score=0))
    db.add(Match(id=2, sofascore_id="B", home_team="AIK", away_team="Hacken",
                 league=LG, match_date=BASE + timedelta(days=90), status="finished",
                 home_score=2, away_score=2))
    db.commit()
    _run(db, apply=True)
    assert db.query(Match).count() == 2


def test_null_score_side_does_not_block_merge(db):
    """Satu sisi `scheduled` tanpa skor = baris hantu, bukan konflik."""
    _pair(db, hs=1, as_=0)
    db.query(Match).filter(Match.id == 2).update(
        {Match.home_score: None, Match.away_score: None, Match.status: "scheduled"})
    db.commit()
    _run(db, apply=True)
    assert db.query(Match).count() == 1


# ── Penggabungan ─────────────────────────────────────────────────────────────

def test_merges_seven_hour_offset_pair(db):
    _pair(db)
    stat = _run(db, apply=True)
    assert stat["deleted"] == 1
    assert db.query(Match).count() == 1


def test_dry_run_writes_nothing(db):
    _pair(db)
    _run(db, apply=False)
    assert db.query(Match).count() == 2


def test_survivor_is_the_row_with_more_references(db):
    _pair(db)
    for i in range(3):
        db.add(Prediction(id=i + 1, match_id=2, prediction_type="1x2",
                          prediction_value="Home", confidence=0.6))
    db.commit()
    _run(db, apply=True)
    assert [m.id for m in db.query(Match).all()] == [2]


def test_references_are_repointed_not_lost(db):
    _pair(db)
    db.add(Prediction(id=1, match_id=1, prediction_type="1x2", prediction_value="Home", confidence=0.6))
    db.add(Prediction(id=2, match_id=2, prediction_type="btts", prediction_value="Yes", confidence=0.6))
    db.commit()
    _run(db, apply=True)
    survivor = db.query(Match).one().id
    assert db.query(Prediction).count() == 2, "tak boleh ada prediksi yang hilang"
    assert {p.match_id for p in db.query(Prediction).all()} == {survivor}


def test_match_provider_id_is_repointed_to_survivor(db):
    _pair(db)
    db.add(MatchProviderId(
        match_id="1",
        provider="fotmob",
        provider_match_id="fm-1",
        status="AUTO_VERIFIED",
        source="test",
    ))
    db.commit()

    _run(db, apply=True)

    survivor = db.query(Match).one().id
    row = db.query(MatchProviderId).one()
    assert row.match_id == str(survivor)
    assert row.provider_match_id == "fm-1"


def test_match_provider_id_collision_keeps_survivor_mapping(db):
    _pair(db)
    db.add(Prediction(id=1, match_id=2, prediction_type="1x2",
                      prediction_value="Home", confidence=0.6))
    db.add_all([
        MatchProviderId(
            match_id="1",
            provider="fotmob",
            provider_match_id="loser-fm",
            status="AUTO_VERIFIED",
            source="test",
        ),
        MatchProviderId(
            match_id="2",
            provider="fotmob",
            provider_match_id="survivor-fm",
            status="AUTO_VERIFIED",
            source="test",
        ),
    ])
    db.commit()

    _run(db, apply=True)

    survivor = db.query(Match).one().id
    rows = db.query(MatchProviderId).all()
    assert survivor == 2
    assert len(rows) == 1
    assert rows[0].match_id == "2"
    assert rows[0].provider_match_id == "survivor-fm"


def test_unique_constraint_collision_keeps_survivor_row(db):
    """`match_statistics` UNIQUE(match_id): saat KEDUA baris punya statistik,
    milik survivor menang dan milik loser dibuang — bukan menimpa."""
    _pair(db)
    db.add(MatchStatistics(id=1, match_id=1, home_possession=60.0))
    db.add(MatchStatistics(id=2, match_id=2, home_possession=40.0))
    db.commit()
    _run(db, apply=True)
    rows = db.query(MatchStatistics).all()
    assert len(rows) == 1
    assert rows[0].match_id == db.query(Match).one().id


def test_is_idempotent(db):
    _pair(db)
    _run(db, apply=True)
    stat = _run(db, apply=True)
    assert stat["clusters"] == 0 and stat["deleted"] == 0
    assert db.query(Match).count() == 1


# ── Pencegahan di ingest ─────────────────────────────────────────────────────

def _fixture(espn_id, when):
    return {"espn_id": espn_id, "home_team": "AIK", "away_team": "Hacken",
            "league": LG, "match_date": when, "status": "finished",
            "home_score": 1, "away_score": 0,
            "home_team_espn_id": None, "away_team_espn_id": None}


def test_ingest_window_absorbs_timezone_offset(db):
    """Inti pencegahan: baris ber-offset 7 jam harus KENA, bukan jadi baris kedua."""
    from backend.api.routes import _upsert_espn_match
    db.add(Match(id=1, sofascore_id=None, home_team="AIK", away_team="Hacken",
                 league=LG, match_date=BASE, status="finished", home_score=1, away_score=0))
    db.commit()
    _upsert_espn_match(db, _fixture("E1", BASE + timedelta(hours=7)), {})
    db.commit()
    assert db.query(Match).count() == 1, "offset zona waktu tak boleh melahirkan duplikat"


def test_ingest_window_still_separates_real_fixtures(db):
    """KONTROL: window tak boleh menelan pertandingan yang genuinely berbeda."""
    from backend.api.routes import _upsert_espn_match
    db.add(Match(id=1, sofascore_id="X", home_team="AIK", away_team="Hacken",
                 league=LG, match_date=BASE, status="finished", home_score=1, away_score=0))
    db.commit()
    _upsert_espn_match(db, _fixture("E2", BASE + timedelta(days=90)), {})
    db.commit()
    assert db.query(Match).count() == 2
