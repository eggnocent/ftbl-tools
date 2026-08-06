"""`GET /stats` menyeleksi berbasis IDENTITAS, bukan tebak-substring nama.

Bug yang ditutup (2026-08-06): filter `team=` memakai `ilike %nama%`, jadi satu
query bisa mengembalikan KLUB BERBEDA — `team=Fortaleza` menjaring `Fortaleza`
(Brasileirão Série B) DAN `Fortaleza CEIF` (Liga BetPlay). Pemanggil terpaksa
menebak; di UI tebakan itu jatuh ke skor kelengkapan lalu `matches_played`, dan
saat keduanya SERI (terukur: skor 4, mp 20 untuk kedua Fortaleza) pemenangnya
ditentukan urutan baris DB — kebetulan, bukan kebenaran.

Nama yang dipakai diambil lewat `identity_team_names`, helper yang SAMA dengan
`resolve_team_stats_row`, supaya jalur baca UI dan jalur baca prediksi tak bisa
berbeda pendapat soal siapa klub ini.

Kontrol diskriminatif yang WAJIB ada: `test_substring_behaviour_is_unchanged`
(tanpa id, perilaku lama harus utuh — kalau tidak, pemanggil lama diam-diam
berubah) dan `test_unknown_id_alone_returns_empty_not_everything` (fail-closed:
id tak dikenal tak boleh mengembalikan seluruh tabel).
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (Base, TeamStats, TeamCanonical,
                                     TeamAliasCanonical, TeamProviderId)
from backend.api.routes import get_team_stats
from backend.services.team_identity_service import identity_team_names
from backend.scraper.espn import canonical_season

BR = canonical_season("Brasileirão Série B")   # liga kalender → "2026"
# Cup memakai format Eropa ("2026-2027") — endpoint menyaring ke musim
# canonical PER LIGA, jadi baris uji harus memakai musim liganya sendiri.
CUP = canonical_season("Copa do Brasil")
CO = canonical_season("Liga BetPlay")


@pytest.fixture()
def db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    s = sessionmaker(bind=eng)()
    # Dua KLUB BERBEDA yang namanya saling substring.
    s.add(TeamCanonical(id=739, canonical_name="Fortaleza"))
    s.add(TeamAliasCanonical(id=1, canonical_team_id=739, alias="Fortaleza FC"))
    s.add(TeamCanonical(id=2212, canonical_name="Fortaleza CEIF"))
    s.add(TeamStats(team_name="Fortaleza", league="Brasileirão Série B",
                    season=BR, matches_played=20, avg_possession=49.3, avg_shots=14.45))
    s.add(TeamStats(team_name="Fortaleza CEIF", league="Liga BetPlay",
                    season=CO, matches_played=20, avg_possession=54.3, avg_shots=11.8))
    s.commit()
    return s


def _names(rows):
    return sorted(r["team_name"] for r in rows)


# ── Inti bug ─────────────────────────────────────────────────────────────────

def test_identity_selects_exactly_one_club(db):
    rows = get_team_stats(db=db, canonical_team_id=739)
    assert _names(rows) == ["Fortaleza"], "klub lain tak boleh ikut terjaring"


def test_identity_wins_over_name_when_both_given(db):
    """UI mengirim keduanya (nama sebagai cadangan) — identitas harus menang."""
    rows = get_team_stats(db=db, team="Fortaleza", canonical_team_id=739)
    assert _names(rows) == ["Fortaleza"]


def test_identity_covers_alias_names(db):
    """Baris `team_stats` bisa memakai nama provider yang beda; alias-lah yang
    menjembatani. Tanpa ini, seleksi identitas malah lebih sempit dari substring."""
    db.add(TeamStats(team_name="Fortaleza FC", league="Copa do Brasil",
                     season=CUP, matches_played=6))
    db.commit()
    assert _names(get_team_stats(db=db, canonical_team_id=739)) == ["Fortaleza", "Fortaleza FC"]


def test_verified_provider_names_are_included(db):
    from backend.services.team_identity_service import VERIFIED_STATUSES
    db.add(TeamProviderId(canonical_team_id=739, provider="fotmob",
                          provider_team_id="8109", provider_team_name="Fortaleza EC",
                          status=sorted(VERIFIED_STATUSES)[0]))
    db.add(TeamStats(team_name="Fortaleza EC", league="Copa do Brasil",
                     season=CUP, matches_played=4))
    db.commit()
    assert "Fortaleza EC" in _names(get_team_stats(db=db, canonical_team_id=739))


# ── KONTROL DISKRIMINATIF ────────────────────────────────────────────────────

def test_substring_behaviour_is_unchanged(db):
    """Tanpa id, perilaku lama HARUS utuh — pemanggil lama tak boleh berubah
    diam-diam. Ini juga yang mengunci premis bug-nya."""
    assert _names(get_team_stats(db=db, team="Fortaleza")) == ["Fortaleza", "Fortaleza CEIF"]


def test_unknown_id_alone_returns_empty_not_everything(db):
    """Fail-closed: id tak dikenal tak boleh jatuh ke "kembalikan semua"."""
    assert get_team_stats(db=db, canonical_team_id=999999) == []


def test_unknown_id_with_name_falls_back_to_substring(db):
    """Degradasi yang disengaja: baris `matches` yang identitasnya belum
    terpetakan tetap bisa menampilkan sesuatu."""
    rows = get_team_stats(db=db, team="Fortaleza", canonical_team_id=999999)
    assert _names(rows) == ["Fortaleza", "Fortaleza CEIF"]


def test_no_filter_still_returns_all(db):
    assert len(get_team_stats(db=db)) == 2


def test_league_filter_still_composes(db):
    rows = get_team_stats(db=db, canonical_team_id=739, league="Brasileirão Série B")
    assert _names(rows) == ["Fortaleza"]
    assert get_team_stats(db=db, canonical_team_id=739, league="Liga BetPlay") == []


# ── Satu definisi identitas, bukan dua ───────────────────────────────────────

def test_endpoint_uses_the_same_identity_helper_as_prediction_path(db):
    """Kalau endpoint menyalin definisinya sendiri, UI dan pipeline bisa berbeda
    pendapat soal siapa klub ini — kelas bug yang berulang di repo ini."""
    assert identity_team_names(db, 739) == {"Fortaleza", "Fortaleza FC"}
    assert identity_team_names(db, None) == set()
