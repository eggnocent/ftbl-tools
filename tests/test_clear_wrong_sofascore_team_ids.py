"""`team_stats.sofascore_team_id` yang menunjuk KLUB LAIN dikosongkan.

Ditemukan 2026-08-06: baris Carabao Cup membawa id milik klub lain — `Burnley`→23
(Barnsley), `Hull City`→92 (Lincoln City), `Stoke City`→58 (Bristol City).
Diverifikasi langsung ke API. Eksposurnya `prior_season_sofascore_backfill.py`
yang mencocokkan baris lewat id itu.

Otoritasnya API, bukan tabel internal: versi pertama tool ini membandingkan
antar-baris ber-nama sama dan gagal dua kali — menandai KEDUA sisi setiap
ketidaksepakatan, dan salah menuduh nama yang memang dipakai klub berbeda
(`Liverpool` Inggris vs Montevideo, `Al Ittihad` Saudi vs Mesir).

Kontrol diskriminatif yang WAJIB ada: `test_name_variant_is_kept` — tanpa itu,
implementasi "kosongkan setiap id yang namanya tak persis sama" juga lolos hijau
dan membuang id yang BENAR (`Bournemouth` vs `AFC Bournemouth`).
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, TeamStats, TeamCanonical, TeamAliasCanonical
from backend.tools import clear_wrong_sofascore_team_ids as C


@pytest.fixture()
def db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng)()


def _seed(db, cid, name, rows):
    """rows = [(league, sofascore_team_id)] untuk satu identitas."""
    db.add(TeamCanonical(id=cid, canonical_name=name, status="ACTIVE"))
    for i, (lg, sid) in enumerate(rows):
        db.add(TeamStats(id=cid * 100 + i, team_name=name, league=lg, season="2025-2026",
                         matches_played=3, canonical_team_id=cid, sofascore_team_id=sid))
    db.commit()


def _run(db, api: dict, apply=True):
    orig_s, orig_i = C.SessionLocal, C.init_db
    C.SessionLocal, C.init_db = (lambda: db), (lambda: None)
    try:
        return C.run(apply=apply, fetch=lambda tid: api.get(tid))
    finally:
        C.SessionLocal, C.init_db = orig_s, orig_i


def _ids(db):
    return {r.league: r.sofascore_team_id for r in db.query(TeamStats).all()}


# ── Inti bug ─────────────────────────────────────────────────────────────────

def test_id_of_another_club_is_cleared(db):
    _seed(db, 487, "Burnley", [("Premier League", 6), ("Carabao Cup", 23)])
    stat = _run(db, {6: "Burnley", 23: "Barnsley"})
    assert stat["cleared"] == 1
    assert _ids(db) == {"Premier League": 6, "Carabao Cup": None}


def test_correct_id_is_never_touched(db):
    _seed(db, 487, "Burnley", [("Premier League", 6), ("Championship", 6)])
    _run(db, {6: "Burnley"})
    assert set(_ids(db).values()) == {6}


# ── KONTROL DISKRIMINATIF ────────────────────────────────────────────────────

def test_name_variant_is_kept(db):
    """`Bournemouth` (API) vs `AFC Bournemouth` (baris) = klub yang SAMA.
    Tanpa test ini, "kosongkan yang namanya tak persis" membuang id benar."""
    _seed(db, 1396, "AFC Bournemouth", [("Premier League", 60), ("Carabao Cup", 2)])
    stat = _run(db, {60: "Bournemouth", 2: "Portsmouth"})
    assert stat["cleared"] == 1
    assert _ids(db) == {"Premier League": 60, "Carabao Cup": None}


def test_suffix_variant_in_the_other_direction_is_kept(db):
    """`Liverpool UY` (API) memuat `Liverpool` (baris) — id-nya BENAR untuk baris
    itu; yang salah `canonical_team_id`-nya, dan itu masalah lain."""
    _seed(db, 920, "Liverpool", [("Premier League", 44), ("Uruguayan Primera", 6879)])
    stat = _run(db, {44: "Liverpool", 6879: "Liverpool UY"})
    assert stat["cleared"] == 0
    assert _ids(db)["Uruguayan Primera"] == 6879


@pytest.mark.parametrize("api_name,row_name", [
    ("Barnsley", "Burnley"),
    ("Wolverhampton", "Southampton"),
    ("Manchester City", "Exeter City"),
    ("Newport County", "Stockport County"),
])
def test_similar_but_different_clubs_are_not_treated_as_agreeing(api_name, row_name):
    """Containment, BUKAN rasio fuzzy — rasio itu yang menyesatkan di repo ini."""
    from backend.services.team_identity_service import normalize_team_name as N
    assert not C._name_agrees(N(api_name), N(row_name), set())


def test_identity_alias_counts_as_agreement(db):
    _seed(db, 500, "Tim Uji", [("Liga A", 11), ("Liga B", 12)])
    db.add(TeamAliasCanonical(id=1, canonical_team_id=500, alias="Nama Provider Lain"))
    db.commit()
    stat = _run(db, {11: "Tim Uji", 12: "Nama Provider Lain"})
    assert stat["cleared"] == 0


# ── Cakupan & keamanan ───────────────────────────────────────────────────────

def test_consistent_identities_are_never_queried(db):
    """Hanya identitas ber-KONFLIK yang ditanyakan — 1.218 dari 1.243 identitas
    di produksi tak perlu satu pun panggilan API."""
    _seed(db, 1, "Konsisten", [("Liga A", 5), ("Liga B", 5)])
    assert _run(db, {})["ids_checked"] == 0


def test_unverifiable_id_is_left_alone(db):
    """API tak menjawab ≠ id salah. Arah gagalnya aman."""
    _seed(db, 487, "Burnley", [("Premier League", 6), ("Carabao Cup", 23)])
    stat = _run(db, {6: "Burnley"})          # 23 tak dijawab
    assert stat["unverifiable"] == 1 and stat["cleared"] == 0
    assert _ids(db)["Carabao Cup"] == 23


def test_dry_run_writes_nothing(db):
    _seed(db, 487, "Burnley", [("Premier League", 6), ("Carabao Cup", 23)])
    _run(db, {6: "Burnley", 23: "Barnsley"}, apply=False)
    assert _ids(db)["Carabao Cup"] == 23


def test_is_idempotent(db):
    _seed(db, 487, "Burnley", [("Premier League", 6), ("Carabao Cup", 23)])
    _run(db, {6: "Burnley", 23: "Barnsley"})
    stat = _run(db, {6: "Burnley", 23: "Barnsley"})
    assert stat["cleared"] == 0 and stat["identities"] == 0


def test_value_is_cleared_not_patched(db):
    """SENGAJA dikosongkan, bukan ditambal ke nilai "benar": menulis 6 ke baris
    itu MENYATAKAN statistiknya milik Burnley — klaim yang tak bisa dibuktikan
    bila payload yang tersimpan sebenarnya milik Barnsley."""
    _seed(db, 487, "Burnley", [("Premier League", 6), ("Carabao Cup", 23)])
    _run(db, {6: "Burnley", 23: "Barnsley"})
    assert _ids(db)["Carabao Cup"] is None, "jangan ditambal jadi 6"
