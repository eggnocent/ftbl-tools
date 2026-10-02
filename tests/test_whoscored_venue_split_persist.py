"""Persist WhoScored harus menyimpan split venue (scope Home/Away).

Sebelumnya hanya `scope=="Overall"` yang ditulis, sehingga sinyal venue hilang
dan jalur λ terpaksa memakai baseline netral.
"""


def _session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import backend.models.database as dbmod

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    dbmod.Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)(), dbmod


def _records(with_venue: bool):
    recs = [
        {"scope": "Overall", "team_id": "111", "team_name": "Team A",
         "xg_pm": 1.5, "xga_pm": 1.1, "apps": 10},
    ]
    if with_venue:
        recs += [
            {"scope": "Home", "team_id": "111", "team_name": "Team A",
             "xg_pm": 1.8, "xga_pm": 0.9, "apps": 6},
            {"scope": "Away", "team_id": "111", "team_name": "Team A",
             "xg_pm": 1.2, "xga_pm": 1.3, "apps": 4},
        ]
    return recs


def test_whoscored_persist_stores_venue_splits():
    from backend.services.tier_a_team_stats_runner import save_whoscored_team_stats_club

    db, dbmod = _session()
    db.add(dbmod.TeamStats(team_name="Team A", league="Test League", season="2026", matches_played=10))
    db.commit()

    save_whoscored_team_stats_club(db, _records(True), "Test League", "2026", commit=False)

    row = db.query(dbmod.TeamStats).filter_by(team_name="Team A").one()
    assert row.ws_xg_per_match == 1.5
    assert row.ws_xga_per_match == 1.1
    assert row.ws_xg_home_pm == 1.8 and row.ws_xga_home_pm == 0.9
    assert row.ws_xg_away_pm == 1.2 and row.ws_xga_away_pm == 1.3
    assert row.ws_xg_home_apps == 6 and row.ws_xg_away_apps == 4
    db.close()


def test_whoscored_persist_without_venue_scope_leaves_splits_none():
    from backend.services.tier_a_team_stats_runner import save_whoscored_team_stats_club

    db, dbmod = _session()
    db.add(dbmod.TeamStats(team_name="Team A", league="Test League", season="2026", matches_played=10))
    db.commit()

    save_whoscored_team_stats_club(db, _records(False), "Test League", "2026", commit=False)

    row = db.query(dbmod.TeamStats).filter_by(team_name="Team A").one()
    assert row.ws_xg_per_match == 1.5
    assert row.ws_xg_home_pm is None and row.ws_xg_away_pm is None
    db.close()
