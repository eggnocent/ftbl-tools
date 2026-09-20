"""Ingest standings dari Sofascore untuk liga ber-slug ESPN mati (#3).

Sebelumnya `/scrape/espn/all` hanya fallback fixture ke Sofascore; standings
di-skip total, sehingga ~9 liga Tier B (HNL, K League 1, Ekstraklasa, dst.)
selamanya tanpa baris `standings` — rank dan komponen DCI `standing_mid` (bobot
0.25) selalu None. Scraper Sofascore sudah menghasilkan shape yang sama dengan
ESPN; yang kurang hanya jalur ingestion-nya.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.models.database import Base, Standing
from backend.api import routes


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return Session(engine)


def _sofascore_row(**over):
    row = {
        "league": "K League 1", "league_id": "410", "season": "2026",
        "team_name": "Gangwon FC", "position": 1, "matches_played": 33,
        "wins": 20, "draws": 7, "losses": 6, "goals_for": 55,
        "goals_against": 30, "goal_difference": "+25", "points": 67,
    }
    row.update(over)
    return row


def test_coerce_handles_signed_strings_and_none():
    assert routes._coerce_standings_int("+25") == 25
    assert routes._coerce_standings_int("-3") == -3
    assert routes._coerce_standings_int(12) == 12
    assert routes._coerce_standings_int(None) == 0
    assert routes._coerce_standings_int(None, None) is None
    assert routes._coerce_standings_int("") == 0


def test_upsert_standings_writes_and_coerces_goal_difference():
    db = _db()
    assert routes._upsert_standings(db, [_sofascore_row()]) == 1
    s = db.query(Standing).one()
    assert s.team_name == "Gangwon FC"
    assert s.position == 1
    assert s.goal_difference == 25          # "+25" → int, bukan TEXT
    assert isinstance(s.goal_difference, int)


def test_upsert_standings_updates_existing_row_instead_of_duplicating():
    db = _db()
    routes._upsert_standings(db, [_sofascore_row(position=1, points=67)])
    routes._upsert_standings(db, [_sofascore_row(position=2, points=65)])
    rows = db.query(Standing).all()
    assert len(rows) == 1
    assert rows[0].position == 2
    assert rows[0].points == 65


def test_save_sofascore_standings_uses_the_sofascore_scraper(monkeypatch):
    db = _db()
    monkeypatch.setattr(routes, "sofascore_scrape_standings", lambda _league: [_sofascore_row()])
    assert routes._save_sofascore_standings("K League 1", db) == 1
    assert db.query(Standing).count() == 1


def test_save_espn_standings_falls_back_to_sofascore_when_espn_is_empty(monkeypatch):
    """`cze.1`/`rou.1`: ESPN 200 tapi 0 entri — harus jatuh ke Sofascore, bukan diam."""
    db = _db()
    monkeypatch.setattr(routes, "espn_scrape_standings", lambda _league: [])
    monkeypatch.setattr(routes, "sofascore_scrape_standings", lambda _league: [_sofascore_row()])
    routes._save_espn_standings("Fortuna Liga", db)
    assert db.query(Standing).count() == 1
    assert db.query(Standing).one().team_name == "Gangwon FC"


def test_save_espn_standings_prefers_espn_rows(monkeypatch):
    """Bila ESPN punya data, jangan buang ke Sofascore (tak ada browser tambahan)."""
    db = _db()
    monkeypatch.setattr(routes, "espn_scrape_standings", lambda _league: [_sofascore_row(position=3)])
    monkeypatch.setattr(
        routes, "sofascore_scrape_standings",
        lambda _league: (_ for _ in ()).throw(AssertionError("Sofascore tak boleh dipanggil")),
    )
    routes._save_espn_standings("K League 1", db)
    assert db.query(Standing).one().position == 3
