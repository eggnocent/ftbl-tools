from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api import routes
from backend.models.database import Base, TeamStats


def _db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine)()


def test_tsdl_gap_fill_only_fills_rows_without_xg(monkeypatch) -> None:
    """TSDL melengkapi celah saja: baris yang sudah punya xG tidak ditimpa."""
    engine, db = _db()
    try:
        db.add(TeamStats(team_name="Alpha", league="Fortuna Liga", season="2026-2027", matches_played=5))
        db.add(TeamStats(
            team_name="Beta", league="Fortuna Liga", season="2026-2027",
            matches_played=5, xg_per_match=1.5,
        ))
        db.commit()
        monkeypatch.setattr(routes, "scrape_tsdl_xg", lambda _league: [
            {"team_name": "Alpha", "xg_per_match": 1.1, "xga_per_match": 0.9, "matches_played": 5},
            {"team_name": "Beta", "xg_per_match": 9.9, "matches_played": 5},
            {"team_name": "Gamma", "xg_per_match": 2.0, "matches_played": 5},  # tak ada di roster
        ])
        monkeypatch.setattr(routes, "canonical_season", lambda _league: "2026-2027")
        monkeypatch.setattr(routes, "_dual_write_generic_xg_snapshots", lambda *a, **k: None)

        out = routes._tsdl_xg_gap_fill(db, "Fortuna Liga")

        alpha = db.query(TeamStats).filter_by(team_name="Alpha").one()
        beta = db.query(TeamStats).filter_by(team_name="Beta").one()
        assert alpha.xg_per_match == 1.1          # celah terisi
        assert alpha.xga_per_match == 0.9
        assert beta.xg_per_match == 1.5           # tidak ditimpa TSDL
        assert out["teams"] == 3
        assert out["filled"] == ["Alpha"]         # Gamma di luar roster, Beta sudah punya xG
    finally:
        db.close()
        engine.dispose()


def test_tsdl_gap_fill_skips_league_not_in_tsdl_map(monkeypatch) -> None:
    engine, db = _db()
    try:
        called = False

        def _boom(_league):
            nonlocal called
            called = True
            return []

        monkeypatch.setattr(routes, "scrape_tsdl_xg", _boom)

        out = routes._tsdl_xg_gap_fill(db, "Liga 1")

        assert out["skipped"] == "not_in_tsdl_map"
        assert called is False                    # tak menyentuh jaringan untuk liga non-TSDL
    finally:
        db.close()
        engine.dispose()
