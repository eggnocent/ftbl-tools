"""Penyelarasan nama provider yang berubah — dan penjaga agar tetap SEMPIT.

Konteks (2026-08-31): `ProviderIdentityConflictError` memblokir 11 liga Tier B
karena Sofascore mengganti label klub pada ID yang sudah terverifikasi. Tool ini
memutakhirkan `TeamProviderId.provider_team_name` saja.

Kontrol yang paling penting bukan "nama ter-update" melainkan
`test_no_alias_is_ever_created`: menambah alias akan mengajarkan padanan
nama→kanonik GLOBAL, dan salah satu nama baru (`Fortaleza FC`) sudah dimiliki
klub lain. Lalu `test_stale_allowlist_entry_is_skipped`: allow-list adalah
keputusan manusia atas keadaan tertentu — kalau keadaannya sudah bergeser,
keputusan itu tak lagi berlaku dan tool tak boleh menulis.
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
    Base, TeamAliasCanonical, TeamCanonical, TeamProviderId,
)
from backend.services.team_identity_service import identity_team_names
from backend.services.team_stat_ingestion_service import persist_sofascore_snapshots
from backend.tools import sync_sofascore_provider_renames as S


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _seed(db, *, canonical_id=1647, stored="RB Salzburg", status="AUTO_VERIFIED"):
    db.add(TeamCanonical(id=canonical_id, canonical_name=stored))
    db.add(TeamProviderId(
        canonical_team_id=canonical_id, provider="sofascore",
        provider_team_id="2046", provider_team_name=stored, status=status,
        updated_at=datetime(2026, 1, 1),
    ))
    db.commit()


_RENAME = S.Rename(
    "Austrian Bundesliga", "2046", "RB Salzburg", "Red Bull Salzburg",
    1647, "uji",
)


def _run(db, renames=(_RENAME,), apply=False):
    original_session, original_init = S.SessionLocal, S.init_db
    original_renames = S.VERIFIED_RENAMES
    S.SessionLocal = lambda: db
    S.init_db = lambda: None
    S.VERIFIED_RENAMES = renames
    try:
        return S.run(apply=apply)
    finally:
        S.SessionLocal, S.init_db = original_session, original_init
        S.VERIFIED_RENAMES = original_renames


def test_rename_is_applied_to_the_provider_row(db):
    _seed(db)
    stat = _run(db, apply=True)

    assert stat["update"] == 1
    row = db.query(TeamProviderId).one()
    assert row.provider_team_name == "Red Bull Salzburg"


def test_renamed_provider_name_unblocks_the_ingestion_guard(db):
    """Inti perbaikannya: nama baru masuk ke himpunan yang dibaca guard."""
    _seed(db)
    assert "Red Bull Salzburg" not in identity_team_names(db, 1647)

    _run(db, apply=True)

    assert "Red Bull Salzburg" in identity_team_names(db, 1647)


def test_no_alias_is_ever_created(db):
    """KONTROL TERPENTING — alias menciptakan padanan nama→kanonik GLOBAL.

    Tanpa test ini, implementasi yang "sekalian menambah alias" juga lolos
    hijau, dan `Fortaleza FC` (milik klub lain) jadi ambigu permanen.
    """
    _seed(db)
    _run(db, apply=True)

    assert db.query(TeamAliasCanonical).count() == 0


def test_dry_run_writes_nothing(db):
    _seed(db)
    stat = _run(db, apply=False)

    assert stat["update"] == 1                      # dilaporkan
    assert db.query(TeamProviderId).one().provider_team_name == "RB Salzburg"


def test_stale_allowlist_entry_is_skipped(db):
    """Nama tersimpan bukan yang direview → keputusan lama tak berlaku lagi."""
    _seed(db, stored="Sesuatu Yang Lain")
    stat = _run(db, apply=True)

    assert stat["update"] == 0 and stat["skip"] == 1
    assert db.query(TeamProviderId).one().provider_team_name == "Sesuatu Yang Lain"


def test_canonical_drift_is_skipped(db):
    _seed(db, canonical_id=9999)
    stat = _run(db, apply=True)

    assert stat["update"] == 0 and stat["skip"] == 1
    assert db.query(TeamProviderId).one().provider_team_name == "RB Salzburg"


def test_unverified_mapping_is_skipped(db):
    """Guard hanya berlaku untuk pemetaan terverifikasi; jangan sentuh kandidat."""
    _seed(db, status="CANDIDATE")
    stat = _run(db, apply=True)

    assert stat["update"] == 0 and stat["skip"] == 1


def test_already_current_name_is_a_noop(db):
    _seed(db, stored="Red Bull Salzburg")
    stat = _run(db, apply=True)

    assert stat["update"] == 0 and stat["already"] == 1


def test_missing_provider_id_is_skipped_not_created(db):
    db.add(TeamCanonical(id=1647, canonical_name="RB Salzburg"))
    db.commit()

    stat = _run(db, apply=True)

    assert stat["update"] == 0 and stat["skip"] == 1
    assert db.query(TeamProviderId).count() == 0


@pytest.mark.parametrize(
    ("provider_team_id", "old_name", "new_name", "canonical_id"),
    [
        ("511206", "ADC Juan Pablo II", "ACD Juan Pablo II", 279),
        ("853574", "Al Diriyah", "Diriyah", 2522),
    ],
)
def test_shipped_rename_unblocks_the_current_tier_b_identity_conflicts(
    db, provider_team_id, old_name, new_name, canonical_id,
):
    """Regression for the two leagues that failed in the 2026-10-10 bulk run."""
    rename = next(
        item for item in S.VERIFIED_RENAMES
        if item.provider_team_id == provider_team_id
    )
    assert (rename.old_name, rename.new_name, rename.canonical_team_id) == (
        old_name, new_name, canonical_id,
    )

    db.add(TeamCanonical(id=canonical_id, canonical_name=old_name))
    db.add(TeamProviderId(
        canonical_team_id=canonical_id,
        provider="sofascore",
        provider_team_id=provider_team_id,
        provider_team_name=old_name,
        status="AUTO_VERIFIED",
        updated_at=datetime(2026, 10, 10),
    ))
    db.commit()

    stat = _run(db, renames=(rename,), apply=True)

    assert stat == {"update": 1, "already": 0, "skip": 0}
    assert db.query(TeamProviderId).one().provider_team_name == new_name
    assert new_name in identity_team_names(db, canonical_id)

    result = persist_sofascore_snapshots(
        db,
        [{
            "sofascore_team_id": int(provider_team_id),
            "sofascore_team_name": new_name,
            "matches_played": 5,
            "avg_shots": 10.0,
        }],
        league=rename.league,
        season="2026-2027",
        ingestion_run_id=f"regression:{provider_team_id}",
        available_at=datetime(2026, 10, 10),
    )
    assert result["persisted"] == 1
    assert result["unmapped"] == []


def test_shipped_allowlist_has_no_duplicate_provider_ids():
    """Dua entri untuk satu ID = dua keputusan yang saling menimpa diam-diam."""
    ids = [r.provider_team_id for r in S.VERIFIED_RENAMES]
    assert len(ids) == len(set(ids))


def test_shipped_allowlist_never_renames_to_the_same_name():
    for rename in S.VERIFIED_RENAMES:
        assert rename.old_name != rename.new_name
