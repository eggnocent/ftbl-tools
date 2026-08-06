"""Penyatuan `canonical_team_id` yang terbelah — sisa normalisasi nama.

Saat `merge_split_team_names.py` menyatukan NAMA di `matches`, baris yang
di-rename tetap membawa id LAMA sementara baris bernama-baru membawa id lain →
satu (liga, nama) mengangkut DUA identitas (terukur 64 pasangan, 100% sisa merge
itu). Selama itu ada, resolusi berbasis id ambigu di liga papan atas.

Kontrol diskriminatif yang WAJIB ada: `test_rejects_pair_that_is_not_a_verified_
merge_pair`. Dua pasangan di produksi BUKAN kembar melainkan KLUB BERBEDA yang
namanya bertabrakan setelah rename — `Barcelona SC` (Ekuador) vs `FC Barcelona`,
dan `Liverpool FC` (Inggris) vs `Liverpool UY`. Tanpa test itu, implementasi
"gabungkan saja yang id-nya lebih dari satu" juga lolos hijau dan menggabungkan
dua klub berbeda secara permanen.
"""
import sys
import os
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (Base, Match, TeamStats, TeamCanonical,
                                     TeamAliasCanonical, TeamProviderId)
from backend.tools import merge_split_canonical_ids as M

LIGA = "Liga Uji"
OLD, NEW = "Klub Lama FC", "Klub Lama"     # (nama lama, nama baru) hasil merge


@pytest.fixture()
def db(monkeypatch):
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    s = sessionmaker(bind=eng)()
    # dua entitas KEMBAR: 10 = nama lama (1 provider), 20 = nama baru (3 provider)
    s.add(TeamCanonical(id=10, canonical_name=OLD, status="ACTIVE"))
    s.add(TeamCanonical(id=20, canonical_name=NEW, status="ACTIVE"))
    s.add(TeamAliasCanonical(id=1, canonical_team_id=10, alias="Alias Lama"))
    s.add(TeamProviderId(id=1, canonical_team_id=10, provider="espn",
                         provider_team_id="111", provider_team_name=OLD))
    for i, pid in enumerate(("222", "333", "444"), start=2):
        s.add(TeamProviderId(id=i, canonical_team_id=20, provider="fotmob",
                             provider_team_id=pid, provider_team_name=NEW))
    # matches: sebagian membawa id lama, sebagian id baru — semuanya bernama BARU
    for i in range(3):
        s.add(Match(id=i + 1, sofascore_id=f"a{i}", home_team=NEW, away_team=f"L{i}",
                    league=LIGA, match_date=datetime(2026, 3, 1), status="finished",
                    home_score=1, away_score=0, home_canonical_team_id=10))
    s.add(Match(id=9, sofascore_id="b0", home_team=NEW, away_team="LX", league=LIGA,
                match_date=datetime(2026, 4, 1), status="finished",
                home_score=2, away_score=1, home_canonical_team_id=20))
    s.add(TeamStats(id=1, team_name=OLD, league=LIGA, season="2026",
                    matches_played=10, canonical_team_id=10))
    s.commit()
    monkeypatch.setattr(M, "VERIFIED_PAIRS", [(LIGA, OLD, NEW, "league")])
    monkeypatch.setattr(M, "EXTRA_PAIRS", [])
    return s


def _run(db, apply):
    orig_s, orig_i = M.SessionLocal, M.init_db
    M.SessionLocal, M.init_db = (lambda: db), (lambda: None)
    try:
        return M.run(apply=apply)
    finally:
        M.SessionLocal, M.init_db = orig_s, orig_i


# ── KONTROL DISKRIMINATIF ────────────────────────────────────────────────────

def test_rejects_pair_that_is_not_a_verified_merge_pair(db, monkeypatch):
    """`Barcelona SC` (Ekuador) vs `FC Barcelona`, `Liverpool FC` vs
    `Liverpool UY` — klub BERBEDA yang namanya bertabrakan setelah rename.
    Tanpa penolakan ini, dua klub tergabung permanen."""
    monkeypatch.setattr(M, "VERIFIED_PAIRS", [])       # tak ada pasangan terverifikasi
    stat = _run(db, apply=True)
    assert stat["merged"] == 0 and stat["skipped"] == 1
    assert db.query(TeamCanonical).filter(TeamCanonical.id == 10).one().status == "ACTIVE"


def test_pair_must_match_both_names_exactly(db, monkeypatch):
    """Nama entitas harus PERSIS (lama, baru). Kalau salah satu beda, itu bukan
    pasangan yang sudah diverifikasi merge — jangan ditebak."""
    monkeypatch.setattr(M, "VERIFIED_PAIRS", [(LIGA, "Klub Lain Sama Sekali", NEW, "league")])
    assert _run(db, apply=True)["merged"] == 0


# ── Penggabungan ─────────────────────────────────────────────────────────────

def test_survivor_is_the_entity_with_most_provider_mappings(db):
    _run(db, apply=True)
    assert db.query(TeamCanonical).filter(TeamCanonical.id == 10).one().status == "MERGED"
    assert db.query(TeamCanonical).filter(TeamCanonical.id == 20).one().status == "ACTIVE"


def test_match_references_are_repointed(db):
    _run(db, apply=True)
    ids = {m.home_canonical_team_id for m in db.query(Match).all()}
    assert ids == {20}, "seluruh baris harus menunjuk satu identitas"


def test_team_stats_reference_is_repointed(db):
    _run(db, apply=True)
    assert db.query(TeamStats).one().canonical_team_id == 20


def test_loser_names_are_copied_as_aliases_to_survivor(db):
    """`_alias_team_rows` menyaring entitas MERGED, jadi alias yang tertinggal di
    sana tak lagi terbaca — harus DISALIN, bukan dibiarkan."""
    _run(db, apply=True)
    al = {a.alias for a in db.query(TeamAliasCanonical).filter(
        TeamAliasCanonical.canonical_team_id == 20).all()}
    assert "Alias Lama" in al and OLD in al


def test_provider_mapping_is_moved(db):
    _run(db, apply=True)
    assert db.query(TeamProviderId).filter(
        TeamProviderId.canonical_team_id == 10).count() == 0
    assert db.query(TeamProviderId).filter(
        TeamProviderId.canonical_team_id == 20).count() == 4


def test_provider_id_is_globally_unique_so_move_cannot_collide(db):
    """Mengunci invarian yang membuat pemindahan provider-mapping aman TANPA
    penanganan bentrok: `(provider, provider_team_id)` unik GLOBAL, jadi satu
    provider-id hanya bisa dimiliki satu entitas. Kalau constraint ini dilonggarkan
    suatu hari, test ini memerah dan tool-nya wajib ditinjau ulang."""
    from sqlalchemy.exc import IntegrityError
    db.add(TeamProviderId(id=99, canonical_team_id=20, provider="espn",
                          provider_team_id="111", provider_team_name=NEW))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_dry_run_writes_nothing(db):
    _run(db, apply=False)
    assert db.query(TeamCanonical).filter(TeamCanonical.id == 10).one().status == "ACTIVE"
    assert {m.home_canonical_team_id for m in db.query(Match).all()} == {10, 20}


def test_is_idempotent(db):
    _run(db, apply=True)
    stat = _run(db, apply=True)
    assert stat["pairs"] == 0 and stat["merged"] == 0


def test_shipped_extra_pairs_are_wellformed():
    seen = set()
    for entry in M.EXTRA_PAIRS:
        assert len(entry) == 2
        assert entry not in seen
        seen.add(entry)
