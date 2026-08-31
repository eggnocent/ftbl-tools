"""Pin identitas harus BERTAHAN terhadap backfill ESPN — itu seluruh gunanya.

`POST /scrape/espn/all` memanggil `backfill(update_matches=True)` setiap kali,
dan loop-nya MENIMPA `Match.{side}_canonical_team_id` tanpa syarat dari
`resolve_team_by_provider("espn", espn_id or f"name:{nama}")`. Untuk dua klub
yang namanya sama, kunci `name:<nama>` unik global sehingga salah satu klub
PASTI salah — dan perbaikan data apa pun akan dibatalkan di scrape berikutnya.

Suite ini menguji dua sisi yang sama pentingnya: pin menang saat ada, dan
resolusi provider TIDAK berubah saat tak ada pin.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services import team_identity_league_pins as P
from backend.services.team_identity_service import TeamIdentityService
from backend.tools.backfill_team_identity_from_espn_matches import backfill as backfill_espn


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def pins(monkeypatch):
    """Injeksi allow-list uji tanpa menyentuh yang di-ship."""
    def _install(*entries: P.TeamLeaguePin):
        monkeypatch.setattr(P, "VERIFIED_PINS", tuple(entries))
        monkeypatch.setattr(
            P, "_PIN_INDEX", {P._key(e.league, e.team_name): e for e in entries}
        )
    return _install


def _two_clubs_one_name(db):
    """Replika keadaan produksi: dua klub, nama identik, tanpa espn_id."""
    svc = TeamIdentityService(db)
    col = svc.upsert_canonical_team("Alianza FC", country="Colombia")
    slv = svc.upsert_canonical_team("Alianza FC ES", country="El Salvador")
    svc.upsert_alias(slv.id, "Alianza FC", provider=None, source="uji")
    # Kunci sintetis hanya bisa menunjuk SATU entitas — di sini yang Kolombia.
    svc.upsert_provider_mapping(col.id, "espn", "name:Alianza FC", "Alianza FC",
                                status="AUTO_VERIFIED")
    db.add(Match(sofascore_id="m-col", home_team="Alianza FC", away_team="X",
                 league="Liga BetPlay", season="2026"))
    db.add(Match(sofascore_id="m-slv", home_team="Alianza FC", away_team="Y",
                 league="Salvadoran Primera Division", season="2026"))
    db.commit()
    return col.id, slv.id


def test_without_a_pin_both_clubs_collapse_onto_one_identity(session, pins):
    """PREMIS bug-nya, dikunci sebagai test supaya tak dianggap hipotetis."""
    pins()  # kosong
    col_id, slv_id = _two_clubs_one_name(session)

    backfill_espn(db=session)

    rows = {m.sofascore_id: m for m in session.query(Match).all()}
    assert rows["m-col"].home_canonical_team_id == col_id
    assert rows["m-slv"].home_canonical_team_id == col_id  # SALAH, dan itu intinya


def test_pin_wins_over_the_synthetic_name_mapping(session, pins):
    col_id, slv_id = _two_clubs_one_name(session)
    pins(P.TeamLeaguePin("Salvadoran Primera Division", "Alianza FC", slv_id, "uji"))

    backfill_espn(db=session)

    rows = {m.sofascore_id: m for m in session.query(Match).all()}
    assert rows["m-slv"].home_canonical_team_id == slv_id
    assert rows["m-col"].home_canonical_team_id == col_id


def test_pin_survives_a_second_backfill_run(session, pins):
    """Idempoten — scrape berjalan berkali-kali, bukan sekali."""
    col_id, slv_id = _two_clubs_one_name(session)
    pins(P.TeamLeaguePin("Salvadoran Primera Division", "Alianza FC", slv_id, "uji"))

    backfill_espn(db=session)
    backfill_espn(db=session)

    row = session.query(Match).filter_by(sofascore_id="m-slv").one()
    assert row.home_canonical_team_id == slv_id


def test_pin_applies_to_the_away_side_too(session, pins):
    svc = TeamIdentityService(session)
    col = svc.upsert_canonical_team("Alianza FC", country="Colombia")
    slv = svc.upsert_canonical_team("Alianza FC ES", country="El Salvador")
    svc.upsert_provider_mapping(col.id, "espn", "name:Alianza FC", "Alianza FC",
                                status="AUTO_VERIFIED")
    session.add(Match(sofascore_id="m-away", home_team="CD FAS",
                      away_team="Alianza FC",
                      league="Salvadoran Primera Division", season="2026"))
    session.commit()
    pins(P.TeamLeaguePin("Salvadoran Primera Division", "Alianza FC", slv.id, "uji"))

    backfill_espn(db=session)

    row = session.query(Match).filter_by(sofascore_id="m-away").one()
    assert row.away_canonical_team_id == slv.id


def test_unpinned_matches_keep_provider_resolution(session, pins):
    """KONTROL TERPENTING: 42rb baris lain tak boleh bergeser.

    Tanpa test ini, implementasi yang mem-pin terlalu lebar (atau mengubah
    urutan resolusi) juga lolos hijau.
    """
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("Arsenal")
    svc.upsert_provider_mapping(team.id, "espn", "359", "Arsenal",
                                status="AUTO_VERIFIED")
    session.add(Match(sofascore_id="m-pl", home_team="Arsenal", away_team="Chelsea",
                      home_team_espn_id="359", league="Premier League", season="2026-2027"))
    session.commit()
    pins(P.TeamLeaguePin("Salvadoran Primera Division", "Alianza FC", 999, "uji"))

    backfill_espn(db=session)

    row = session.query(Match).filter_by(sofascore_id="m-pl").one()
    assert row.home_canonical_team_id == team.id


def test_brazil_side_resolves_without_any_pin(session, pins):
    """Fortaleza SENGAJA tak bergantung pin — anchornya ID provider.

    Setelah `name:Fortaleza` dipindah ke entitas Brasil, laga Brasil harus
    resolve benar walau daftar pin DIKOSONGKAN. Kalau test ini merah, berarti
    pemisahan Fortaleza cuma ditopang pin dan klaim strukturalnya bohong.
    """
    pins()  # kosong
    svc = TeamIdentityService(session)
    br = svc.upsert_canonical_team("Fortaleza", country="Brazil")
    co = svc.upsert_canonical_team("Fortaleza FC", country="Colombia")
    svc.upsert_provider_mapping(br.id, "espn", "name:Fortaleza", "Fortaleza",
                                status="AUTO_VERIFIED")
    svc.upsert_provider_mapping(co.id, "espn", "name:Fortaleza FC", "Fortaleza FC",
                                status="AUTO_VERIFIED")
    session.add(Match(sofascore_id="m-br", home_team="Fortaleza", away_team="Bahia",
                      league="Brasileirão Série A", season="2026"))
    session.add(Match(sofascore_id="m-co", home_team="Fortaleza FC", away_team="Millonarios",
                      league="Colombian Primera A", season="2025"))
    session.commit()

    backfill_espn(db=session)

    rows = {m.sofascore_id: m for m in session.query(Match).all()}
    assert rows["m-br"].home_canonical_team_id == br.id
    assert rows["m-co"].home_canonical_team_id == co.id
