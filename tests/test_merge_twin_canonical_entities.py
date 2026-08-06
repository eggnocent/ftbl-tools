"""Penggabungan entitas kanonik KEMBAR — satu klub terdaftar dua kali.

Sistem identitas memuat pasangan seperti `Arsenal`(England, 3 provider, 99 laga)
dan `Arsenal`(Europe, 0 provider, 0 laga): klub SAMA, terdaftar ulang saat
kompetisi kontinental di-scrape. Ambiguitas itulah yang membuat resolusi berbasis
identitas tak bisa diandalkan (terukur: 587 baris `team_stats` ber-nama ambigu).

Kriterianya kolom `country`, BUKAN kemiripan nama — nama mirip sudah dua kali
menipu di repo ini (`Guinea`/`Guinea-Bissau`, `Barcelona SC`/`FC Barcelona`).

Kontrol diskriminatif yang WAJIB ada: `test_rejects_same_name_different_country`
dan `test_national_team_is_never_merged_with_a_club`. Tanpa keduanya,
implementasi "gabungkan semua yang namanya sama" juga lolos hijau — dan
menggabungkan `Nacional` Portugal dengan `Nacional` Uruguay secara permanen.
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (Base, Match, TeamStats, TeamCanonical,
                                     TeamAliasCanonical, TeamProviderId)
from backend.tools import merge_twin_canonical_entities as T


@pytest.fixture()
def db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng)()


def _ent(db, i, name, country=None, nt=False, providers=0, matches=0):
    db.add(TeamCanonical(id=i, canonical_name=name, country=country,
                         is_national_team=nt, status="ACTIVE"))
    for k in range(providers):
        db.add(TeamProviderId(canonical_team_id=i, provider="espn",
                              provider_team_id=f"{i}-{k}", provider_team_name=name))
    for k in range(matches):
        db.add(Match(id=i * 100 + k, sofascore_id=f"m{i}-{k}", home_team=name,
                     away_team="X", league="Liga Uji", status="finished",
                     home_score=1, away_score=0, home_canonical_team_id=i))
    db.commit()


def _run(db, apply=True):
    orig_s, orig_i = T.SessionLocal, T.init_db
    T.SessionLocal, T.init_db = (lambda: db), (lambda: None)
    try:
        return T.run(apply=apply)
    finally:
        T.SessionLocal, T.init_db = orig_s, orig_i


def _status(db, i):
    return db.query(TeamCanonical).filter(TeamCanonical.id == i).one().status


# ── KONTROL DISKRIMINATIF ────────────────────────────────────────────────────

def test_rejects_same_name_different_country(db):
    """`Nacional` Portugal vs Uruguay, `River Plate` Argentina vs Uruguay —
    klub BERBEDA. Tanpa penolakan ini keduanya tergabung permanen."""
    _ent(db, 1, "Nacional", "Portugal", providers=2)
    _ent(db, 2, "Nacional", "Uruguay", providers=1)
    stat = _run(db)
    assert stat["rejected"] == 1 and stat["merged"] == 0
    assert _status(db, 1) == "ACTIVE" and _status(db, 2) == "ACTIVE"


def test_national_team_is_never_merged_with_a_club(db):
    """Ada klub ber-nama negara di DB (mis. entitas ber-`country='Belgium'`
    bernama `Iran`). Timnas dan klub tak boleh berada di klaster yang sama."""
    _ent(db, 1, "Iran", "International", nt=True, providers=3)
    _ent(db, 2, "Iran", "Belgium", nt=False)
    stat = _run(db)
    assert stat["merged"] == 0
    assert _status(db, 1) == "ACTIVE" and _status(db, 2) == "ACTIVE"


def test_suffix_variants_are_not_treated_as_identical(db):
    """Normalizer AGRESIF (yang membuang `fc`/`sc`) pernah menyatukan `Andorra`
    timnas dengan `FC Andorra` klub. Tool ini memakai `normalize_team_name`
    yang TIDAK membuang suffiks."""
    _ent(db, 1, "Andorra", "Andorra", providers=2)
    _ent(db, 2, "FC Andorra", "Spain", providers=1)
    assert _run(db)["merged"] == 0


# ── Penggabungan ─────────────────────────────────────────────────────────────

def test_confederation_label_counts_as_compatible(db):
    """`Europe`/`International`/None bukan negara — pasangan seperti
    `Arsenal`(England) + `Arsenal`(Europe) memang satu klub."""
    _ent(db, 1, "Arsenal", "England", providers=3, matches=2)
    _ent(db, 2, "Arsenal", "Europe")
    stat = _run(db)
    assert stat["merged"] == 1
    assert _status(db, 2) == "MERGED" and _status(db, 1) == "ACTIVE"


def test_survivor_is_the_entity_with_most_provider_mappings(db):
    _ent(db, 1, "Molde", "Europe")
    _ent(db, 2, "Molde", "Norway", providers=4, matches=3)
    _run(db)
    assert _status(db, 1) == "MERGED" and _status(db, 2) == "ACTIVE"


def test_usage_breaks_the_tie_when_providers_are_equal(db):
    """Banyak kandidat sama-sama 0 provider; pemakaian yang memutuskan."""
    _ent(db, 1, "Ajax", "Europe")
    _ent(db, 2, "Ajax", "Netherlands", matches=5)
    _run(db)
    assert _status(db, 1) == "MERGED" and _status(db, 2) == "ACTIVE"


def test_references_and_aliases_follow_the_merge(db):
    _ent(db, 1, "Rosenborg", "Norway", providers=3)
    _ent(db, 2, "Rosenborg", "Europe", matches=2)
    db.add(TeamStats(id=1, team_name="Rosenborg BK", league="Eliteserien",
                     season="2026", matches_played=10, canonical_team_id=2))
    db.commit()
    _run(db)
    assert db.query(TeamStats).one().canonical_team_id == 1
    assert {m.home_canonical_team_id for m in db.query(Match).all()} == {1}
    al = {a.alias for a in db.query(TeamAliasCanonical).filter(
        TeamAliasCanonical.canonical_team_id == 1).all()}
    assert "Rosenborg" in al, "nama yang kalah harus tersalin sebagai alias"


def test_three_way_cluster_collapses_to_one(db):
    _ent(db, 1, "Iran", "International", nt=True, providers=4, matches=3)
    _ent(db, 2, "Iran", "Iran", nt=True)
    _ent(db, 3, "Iran", None, nt=True)
    stat = _run(db)
    assert stat["merged"] == 2
    assert _status(db, 1) == "ACTIVE"
    assert _status(db, 2) == "MERGED" and _status(db, 3) == "MERGED"


def test_dry_run_writes_nothing(db):
    _ent(db, 1, "Arsenal", "England", providers=3)
    _ent(db, 2, "Arsenal", "Europe")
    _run(db, apply=False)
    assert _status(db, 2) == "ACTIVE"


def test_is_idempotent(db):
    _ent(db, 1, "Arsenal", "England", providers=3)
    _ent(db, 2, "Arsenal", "Europe")
    _run(db)
    stat = _run(db)
    assert stat["clusters"] == 0 and stat["merged"] == 0


def test_placeholder_set_is_derived_not_invented():
    """Daftar label non-negara harus tetap kecil dan eksplisit; menambahnya
    berarti melonggarkan satu-satunya guard yang memisahkan klub senama."""
    assert T.PLACEHOLDER_COUNTRIES == {None, "", "International", "Europe"}
