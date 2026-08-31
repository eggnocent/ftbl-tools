"""Merge kembar ber-nama berbeda — dan alias asing yang bisa MENCURI identitas.

Kenapa suite ini ada: `merge_canonical_entities` MENYALIN alias milik yang kalah
ke pemenang. Itu benar untuk kembar sungguhan. Tapi bila pemenang (atau yang
kalah) menyimpan alias yang sebenarnya milik KLUB LAIN, merge menambah pemetaan
provider ke pemenang — dan `backfill_team_identity_from_espn_matches`
memindahkan kunci sintetis `name:<nama>` ke entitas dengan pemetaan
TERVERIFIKASI TERBANYAK (`can_reassign_synthetic`). Hasilnya: merge yang benar
secara identitas bisa MEMBATALKAN pemisahan klub yang baru saja dikerjakan.

Kasus nyata (2026-08-31): cid 1878 `Fortaleza CEIF` menyimpan alias `Fortaleza`
yang lahir dari pemetaan FotMob 8287 — dan FotMob 8287 ternyata klub BRASIL.
Menggabungkan cid 739 ke 1878 tanpa membuang alias itu memindahkan
`espn:name:Fortaleza` dari entitas Brasil (738) ke entitas Kolombia.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models.database import (
    Base, Match, TeamAliasCanonical, TeamCanonical, TeamProviderId,
)
from backend.services import team_identity_league_pins as P
from backend.services.team_identity_merge import merge_canonical_entities
from backend.tools import merge_twin_canonical_entities as M
from backend.tools.backfill_team_identity_from_espn_matches import backfill as backfill_espn

BRA, COL_OLD, COL = 738, 739, 1878


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    # `autoflush=False` MENIRU `SessionLocal` produksi. Dengan default
    # (autoflush=True) baris yang baru di-`add` terlihat oleh query berikutnya,
    # sehingga bug "alias salinan tak terbuang" LOLOS di test tapi terjadi di
    # produksi — persis yang terjadi 2026-08-31.
    return sessionmaker(bind=engine, autoflush=False)()


def _alias(db, cid, alias, provider=None):
    db.add(TeamAliasCanonical(canonical_team_id=cid, alias=alias, provider=provider,
                              source="uji"))


def _map(db, cid, provider, pid, name):
    db.add(TeamProviderId(canonical_team_id=cid, provider=provider,
                          provider_team_id=pid, provider_team_name=name,
                          status="AUTO_VERIFIED"))


def _seed(db):
    """Replika bentuk produksi SESUDAH fotmob 8287 dipindah ke entitas Brasil."""
    db.add(TeamCanonical(id=BRA, canonical_name="Fortaleza", country="Brazil"))
    db.add(TeamCanonical(id=COL_OLD, canonical_name="Fortaleza FC", country="Colombia"))
    db.add(TeamCanonical(id=COL, canonical_name="Fortaleza CEIF", country="Colombia"))
    # Brasil: 5 pemetaan
    for prov, pid in (("whoscored", "2065"), ("espn", "name:Fortaleza"),
                      ("espn", "6272"), ("sofascore", "2020"), ("fotmob", "8287")):
        _map(db, BRA, prov, pid, "Fortaleza")
    for prov in (None, "espn", "whoscored"):
        _alias(db, BRA, "Fortaleza", prov)
    # Kolombia lama: 3 pemetaan
    for prov, pid in (("whoscored", "10008"), ("fotmob", "244167"),
                      ("espn", "name:Fortaleza FC")):
        _map(db, COL_OLD, prov, pid, "Fortaleza FC")
    for prov in (None, "espn", "whoscored"):
        _alias(db, COL_OLD, "Fortaleza", prov)
    for prov in (None, "espn", "fotmob", "whoscored"):
        _alias(db, COL_OLD, "Fortaleza FC", prov)
    # Kolombia pemenang: 3 pemetaan + alias ASING `Fortaleza` sisa FotMob 8287
    for prov, pid in (("espn", "name:Fortaleza CEIF"), ("sofascore", "89368"),
                      ("espn", "4928")):
        _map(db, COL, prov, pid, "Fortaleza CEIF")
    _alias(db, COL, "Fortaleza", "fotmob")
    for prov in (None, "espn"):
        _alias(db, COL, "Fortaleza CEIF", prov)
    db.add(Match(id=1, sofascore_id="br", home_team="Fortaleza", away_team="Bahia",
                 league="Brasileirão Série A", home_canonical_team_id=BRA))
    db.commit()


def _espn_name_fortaleza_owner(db) -> int:
    return int(db.query(TeamProviderId).filter_by(
        provider="espn", provider_team_id="name:Fortaleza").one().canonical_team_id)


def test_naive_merge_steals_the_brazilian_synthetic_key(db, monkeypatch):
    """PREMIS bahayanya — dikunci sebagai test supaya tak dianggap hipotetis."""
    monkeypatch.setattr(P, "VERIFIED_PINS", ())
    monkeypatch.setattr(P, "_PIN_INDEX", {})
    _seed(db)
    merge_canonical_entities(db, COL, COL_OLD)   # tanpa membuang alias
    db.commit()

    backfill_espn(db=db)

    assert _espn_name_fortaleza_owner(db) == COL   # DICURI — inilah bug-nya


def test_dropping_the_foreign_alias_keeps_the_key_with_brazil(db, monkeypatch):
    monkeypatch.setattr(P, "VERIFIED_PINS", ())
    monkeypatch.setattr(P, "_PIN_INDEX", {})
    monkeypatch.setattr(M, "SessionLocal", lambda: db)
    monkeypatch.setattr(M, "init_db", lambda: None)
    monkeypatch.setattr(M, "VERIFIED_MANUAL_MERGES", (
        M.ManualMerge(COL, COL_OLD, "uji", drop_aliases_on_survivor=("Fortaleza",)),
    ))
    _seed(db)

    M.run(apply=True)
    backfill_espn(db=db)

    assert _espn_name_fortaleza_owner(db) == BRA
    assert db.get(TeamCanonical, COL_OLD).status == "MERGED"


def test_merge_still_moves_everything_it_should(db, monkeypatch):
    monkeypatch.setattr(M, "SessionLocal", lambda: db)
    monkeypatch.setattr(M, "init_db", lambda: None)
    monkeypatch.setattr(M, "VERIFIED_MANUAL_MERGES", (
        M.ManualMerge(COL, COL_OLD, "uji", drop_aliases_on_survivor=("Fortaleza",)),
    ))
    _seed(db)
    db.add(Match(id=2, sofascore_id="co", home_team="Millonarios",
                 away_team="Fortaleza FC", league="Colombian Primera A",
                 away_canonical_team_id=COL_OLD))
    db.commit()

    M.run(apply=True)

    moved = {(m.provider, m.provider_team_id) for m in db.query(TeamProviderId).filter_by(
        canonical_team_id=COL).all()}
    assert ("whoscored", "10008") in moved and ("fotmob", "244167") in moved
    assert db.get(Match, 2).away_canonical_team_id == COL
    # Nama sah klub Kolombia TETAP ada.
    aliases = {a.alias for a in db.query(TeamAliasCanonical).filter_by(
        canonical_team_id=COL).all()}
    assert "Fortaleza FC" in aliases and "Fortaleza CEIF" in aliases


def test_only_the_listed_alias_is_dropped(db, monkeypatch):
    """KONTROL: pembuangan alias harus SEMPIT, bukan menyapu."""
    monkeypatch.setattr(M, "SessionLocal", lambda: db)
    monkeypatch.setattr(M, "init_db", lambda: None)
    monkeypatch.setattr(M, "VERIFIED_MANUAL_MERGES", (
        M.ManualMerge(COL, COL_OLD, "uji", drop_aliases_on_survivor=("Fortaleza",)),
    ))
    _seed(db)

    M.run(apply=True)

    remaining = {(a.alias, a.provider) for a in db.query(TeamAliasCanonical).filter_by(
        canonical_team_id=COL).all()}
    assert not any(alias == "Fortaleza" for alias, _ in remaining)
    assert ("Fortaleza CEIF", "espn") in remaining


def test_refuses_to_drop_the_survivors_own_name(db, monkeypatch):
    """Penjaga: `drop_aliases_on_survivor` tak boleh menghapus identitas pemenang."""
    monkeypatch.setattr(M, "SessionLocal", lambda: db)
    monkeypatch.setattr(M, "init_db", lambda: None)
    monkeypatch.setattr(M, "VERIFIED_MANUAL_MERGES", (
        M.ManualMerge(COL, COL_OLD, "uji", drop_aliases_on_survivor=("Fortaleza CEIF",)),
    ))
    _seed(db)

    with pytest.raises(ValueError, match="nama kanonik pemenang"):
        M.run(apply=True)


def test_manual_merge_is_idempotent(db, monkeypatch):
    monkeypatch.setattr(M, "SessionLocal", lambda: db)
    monkeypatch.setattr(M, "init_db", lambda: None)
    monkeypatch.setattr(M, "VERIFIED_MANUAL_MERGES", (
        M.ManualMerge(COL, COL_OLD, "uji", drop_aliases_on_survivor=("Fortaleza",)),
    ))
    _seed(db)

    M.run(apply=True)
    second = M.run(apply=True)

    assert second["merged"] == 0 and second["aliases_dropped"] == 0


def test_dry_run_writes_nothing(db, monkeypatch):
    monkeypatch.setattr(M, "SessionLocal", lambda: db)
    monkeypatch.setattr(M, "init_db", lambda: None)
    monkeypatch.setattr(M, "VERIFIED_MANUAL_MERGES", (
        M.ManualMerge(COL, COL_OLD, "uji", drop_aliases_on_survivor=("Fortaleza",)),
    ))
    _seed(db)

    M.run(apply=False)

    assert db.get(TeamCanonical, COL_OLD).status == "ACTIVE"
    assert _espn_name_fortaleza_owner(db) == BRA
