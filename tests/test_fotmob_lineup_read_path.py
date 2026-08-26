"""Jalur BACA lineup FotMob untuk pipeline prediksi.

Kenapa ini ada: lineup di sistem ini FotMob-only, tapi `prediction_service` dulu hanya
membaca tabel legacy `match_lineups` (Sofascore). Terukur 2026-08-05: Agustus 0 baris
ber-starting vs 657 STUB di tabel legacy, sementara 111 match (17 UPCOMING) punya
lineup FotMob ter-scrape yang TAK PERNAH terlihat pipeline. Akibat berantainya bukan
cuma "formasi tak tampil di prompt": step 8b (player stats) dan 8d (missing-player λ)
ikut ter-gate pada baris legacy yang sama, sehingga Player Module jalan tanpa XI dan
kanal absensi (`missing_att_loss`/`gk_absence`) selalu nol — yang selama ini tercatat
di CLAUDE.md sebagai "mati karena data", padahal datanya ada di tabel lain.

Suite ini menjaga EMPAT hal:
  1. Kode grid FotMob → label posisi yang benar (bukan semua jadi MID)
  2. Bentuk output identik jalur legacy (hilir tak perlu tahu sumbernya)
  3. Absensi + alasannya terbaca (kanal yang tadinya nol)
  4. Fallback ke legacy tetap utuh untuk match historis
"""
import sys
import os
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base, FotMobMatchLineup, FotMobMatchLineupPlayer,
)
from backend.services.fotmob_lineup_service import (
    _formation_groups, load_prediction_lineup,
)
from backend.core.formatters.lineup import _pos_group


@pytest.fixture()
def db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng)()


def _seed(db, match_id="23565"):
    """Data NYATA match 23565 (Odense 4-4-2 vs Sønderjyske 3-4-2-1) — dipakai apa
    adanya supaya test menguji encoding grid yang sebenarnya, bukan asumsi saya."""
    db.add_all([
        FotMobMatchLineup(match_id=match_id, fotmob_match_id="5739474",
                          canonical_team_id=1653, fotmob_team_id="8414",
                          team_name="Odense", side="home", formation="4-4-2"),
        FotMobMatchLineup(match_id=match_id, fotmob_match_id="5739474",
                          canonical_team_id=1655, fotmob_team_id="8487",
                          team_name="Sønderjyske", side="away", formation="3-4-2-1"),
    ])
    home = [("11", "Martin Hansen"), ("32", "Marcus McCoy"), ("34", "Peter Therkildsen"),
            ("36", "James Gomez"), ("38", "Adam Sørensen"), ("72", "Jann-Fiete Arp"),
            ("74", "Jakob Bonde"), ("76", "Ismahila Ouedraogo"), ("78", "Topi Keskinen"),
            ("104", "Noah Ganaus"), ("106", "Jona Niemiec")]
    away = [("11", "Marcus Bundgaard"), ("33", "Maxime Soulas"), ("35", "Magnus Jensen"),
            ("37", "Daniel Gretarsson"), ("62", "Simon Waever"), ("64", "Sefer Emini"),
            ("66", "Mathias Olesen"), ("68", "Ebube Duru"), ("84", "Mohamed Cherif"),
            ("86", "Ismail Seydi"), ("105", "Matthew Hoppe")]
    pid = 1000
    for side, roster, team in (("home", home, 1653), ("away", away, 1655)):
        for pos, name in roster:
            pid += 1
            db.add(FotMobMatchLineupPlayer(
                match_id=match_id, fotmob_match_id="5739474", canonical_team_id=team,
                fotmob_team_id="8414", fotmob_player_id=str(pid), player_name=name,
                side=side, lineup_role="starter", shirt_number="7", position=pos))
    # absensi + cadangan
    db.add(FotMobMatchLineupPlayer(
        match_id=match_id, fotmob_match_id="5739474", canonical_team_id=1653,
        fotmob_team_id="8414", fotmob_player_id="9001", player_name="Julius Askou",
        side="home", lineup_role="missing", position="",
        raw_json={"reason": "injury", "expected_return": "Mid August 2026"}))
    db.add(FotMobMatchLineupPlayer(
        match_id=match_id, fotmob_match_id="5739474", canonical_team_id=1655,
        fotmob_team_id="8487", fotmob_player_id="9002", player_name="Suspended Guy",
        side="away", lineup_role="missing", position="", raw_json={"reason": "suspension"}))
    db.add(FotMobMatchLineupPlayer(
        match_id=match_id, fotmob_match_id="5739474", canonical_team_id=1653,
        fotmob_team_id="8414", fotmob_player_id="9003", player_name="Bench Bob",
        side="home", lineup_role="substitute", shirt_number="21", position="0"))
    db.commit()


# ─── 1. Kode grid → posisi ────────────────────────────────────────────────────

def test_grid_codes_map_to_real_positions_not_all_mid(db):
    """FotMob menyimpan posisi sebagai kode grid numerik ("11","32","72","104").
    Kalau diteruskan mentah, `_pos_group` mengklasifikasi SEMUA jadi MID — itu bukan
    'kurang rapi', itu informasi posisi yang salah masuk ke prompt & Player Module."""
    _seed(db)
    home, _ = load_prediction_lineup(db, "23565")
    groups = [_pos_group(p["position"]) for p in home["starting"]]
    assert groups == ["GK"] + ["DEF"] * 4 + ["MID"] * 4 + ["FWD"] * 2
    assert len(set(groups)) == 4, "semua sama = pemetaan gagal diam-diam"


def test_formation_drives_mapping_across_different_shapes(db):
    """3-4-2-1: baris pertama DEF, terakhir FWD, sisanya MID. Diturunkan dari FORMASI,
    bukan menebak semantik grid FotMob."""
    _seed(db)
    _, away = load_prediction_lineup(db, "23565")
    groups = [_pos_group(p["position"]) for p in away["starting"]]
    assert groups == ["GK"] + ["DEF"] * 3 + ["MID"] * 6 + ["FWD"] * 1


@pytest.mark.parametrize("formation,n,expected_first,expected_last", [
    ("4-4-2", 10, "D", "F"),
    ("3-4-2-1", 10, "D", "F"),
    ("4-3-3", 10, "D", "F"),
])
def test_formation_groups_shape(formation, n, expected_first, expected_last):
    g = _formation_groups(formation, n)
    assert len(g) == n and g[0] == expected_first and g[-1] == expected_last


def test_unknown_formation_does_not_guess():
    """Formasi absen/tak konsisten → "" (jatuh ke MID di `_pos_group`) = jujur
    'tak diketahui'. Menebak posisi dari data yang tak cukup lebih buruk daripada
    mengaku tak tahu."""
    assert _formation_groups(None, 10) == [""] * 10
    assert _formation_groups("4-4-2", 9) == [""] * 9   # jumlah tak cocok → tak menebak


# ─── 2 & 3. Bentuk output + absensi ───────────────────────────────────────────

def test_output_shape_matches_legacy_contract(db):
    """Hilir (prompt Turn 1, Player Module, gate absensi) tak boleh perlu tahu
    sumbernya — bentuknya harus identik jalur legacy."""
    _seed(db)
    home, away = load_prediction_lineup(db, "23565")
    for side in (home, away):
        assert set(side) == {"formation", "starting", "bench", "missing"}
        for p in side["starting"]:
            assert set(p) >= {"name", "position", "number"}
        for m in side["missing"]:
            assert set(m) >= {"name", "type", "reason"}


def test_absences_are_read_with_reasons(db):
    """Kanal yang selama ini nol. `MatchLineup.home_missing` cuma terisi 5,6%,
    sementara FotMob punya 270 baris missing ber-alasan di 54 match."""
    _seed(db)
    home, away = load_prediction_lineup(db, "23565")
    assert [m["name"] for m in home["missing"]] == ["Julius Askou"]
    assert home["missing"][0]["reason"] == "cedera"
    assert away["missing"][0]["reason"] == "suspensi"


def test_player_id_present_for_id_first_join(db):
    """`fotmob_player_id` ikut supaya join player-stats bisa ID-first, bukan fuzzy
    nama — jalur legacy Sofascore hanya punya nama."""
    _seed(db)
    home, _ = load_prediction_lineup(db, "23565")
    assert all(p.get("player_id") for p in home["starting"])


def test_bench_separated_from_starters(db):
    _seed(db)
    home, _ = load_prediction_lineup(db, "23565")
    assert len(home["starting"]) == 11
    assert [p["name"] for p in home["bench"]] == ["Bench Bob"]
    assert "Bench Bob" not in [p["name"] for p in home["starting"]]


def test_returns_none_when_no_fotmob_rows(db):
    """Tanpa baris FotMob → (None, None) supaya pemanggil fallback ke legacy;
    BUKAN dict kosong yang akan tampak seperti 'lineup ada tapi kosong'."""
    assert load_prediction_lineup(db, "99999") == (None, None)


def test_as_of_rejects_lineup_rows_first_observed_after_cutoff(db):
    """Historical replay must not consume a lineup learned after its cutoff."""
    _seed(db)
    cutoff = datetime(2026, 8, 25, 18, 45)
    learned_late = cutoff + timedelta(seconds=1)
    db.query(FotMobMatchLineup).update({
        FotMobMatchLineup.scraped_at: learned_late,
        FotMobMatchLineup.updated_at: learned_late,
    })
    db.query(FotMobMatchLineupPlayer).update({
        FotMobMatchLineupPlayer.scraped_at: learned_late,
        FotMobMatchLineupPlayer.updated_at: learned_late,
    })
    db.commit()

    assert load_prediction_lineup(db, "23565", as_of=cutoff) == (None, None)


def test_as_of_does_not_leak_late_formation_into_eligible_players(db):
    """Every lineup component owns its timestamp; a late formation is omitted."""
    _seed(db)
    cutoff = datetime(2026, 8, 25, 18, 45)
    db.query(FotMobMatchLineupPlayer).update({
        FotMobMatchLineupPlayer.scraped_at: cutoff - timedelta(minutes=5),
        FotMobMatchLineupPlayer.updated_at: cutoff - timedelta(minutes=5),
    })
    db.query(FotMobMatchLineup).update({
        FotMobMatchLineup.scraped_at: cutoff + timedelta(seconds=1),
        FotMobMatchLineup.updated_at: cutoff + timedelta(seconds=1),
    })
    db.commit()

    home, away = load_prediction_lineup(db, "23565", as_of=cutoff)

    assert home is not None and away is not None
    assert home["formation"] is None
    assert away["formation"] is None


# ─── 4. Integrasi: satu sumber kebenaran di prediction_service ────────────────

def test_prediction_service_uses_single_resolved_lineup_source():
    """Guard anti-drift: step 8b (player stats) & 8d (missing-λ) HARUS memakai lineup
    hasil resolve langkah [6/8], bukan query ulang `MatchLineup`. Dua sumber kebenaran
    untuk hal yang sama persis adalah bug yang baru saja diperbaiki di sini."""
    import inspect
    from backend.services import prediction_service as ps
    src = inspect.getsource(ps.PredictionService.predict_by_match_id)
    assert "load_prediction_lineup(" in src
    assert "as_of=_availability_cutoff" in src
    # 8b tak boleh lagi men-gate pada baris legacy
    assert "if (home_lineup or away_lineup) and not _fast_predict:" in src
    # 8d tak boleh lagi membaca lineup_row
    assert "_json2.loads(lineup_row.home_missing" not in src
