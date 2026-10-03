"""Fallback venue-split kanonik untuk kunci λ."""
from datetime import datetime


def _session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import backend.models.database as dbmod

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    dbmod.Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)(), dbmod


def _snap(dbmod, *, key, avail, metric_count, comp="Premier League", season="2026", team=1):
    return dbmod.TeamStatSnapshot(
        snapshot_key=key, content_hash="h", metric_count=metric_count, ingestion_run_id="run",
        provider="whoscored", source="whoscored_team_statistics", canonical_team_id=team,
        provider_team_name="Team A", competition_key="eng.1", competition_name=comp,
        season_key=season, stage_key="", scope="home", available_at=avail,
        scraped_at=avail, payload_hash="p", adapter_version="a", schema_version="s",
    )


def _val(dbmod, sid, metric, value):
    return dbmod.TeamStatValue(snapshot_id=sid, metric_key=metric, value=value, unit="per_match")


def test_returns_full_venue_mapping():
    from backend.core.prediction.canonical_venue_xg import canonical_venue_xg

    db, dbmod = _session()
    s = _snap(dbmod, key="s1", avail=datetime(2026, 9, 1), metric_count=4)
    db.add(s); db.flush()
    db.add_all([_val(dbmod, s.id, "xg_for_home_pm", 1.8), _val(dbmod, s.id, "xg_for_away_pm", 1.2),
                _val(dbmod, s.id, "xga_home_pm", 0.9), _val(dbmod, s.id, "xga_away_pm", 1.3)])
    db.commit()

    out = canonical_venue_xg(db, canonical_team_id=1, competition_name="Premier League", season_key="2026")
    assert out == {"xg_home_pm": 1.8, "xg_away_pm": 1.2, "xga_home_pm": 0.9, "xga_away_pm": 1.3}
    db.close()


def test_incomplete_metrics_returns_none():
    from backend.core.prediction.canonical_venue_xg import canonical_venue_xg

    db, dbmod = _session()
    s = _snap(dbmod, key="s1", avail=datetime(2026, 9, 1), metric_count=2)
    db.add(s); db.flush()
    db.add_all([_val(dbmod, s.id, "xg_for_home_pm", 1.8), _val(dbmod, s.id, "xg_for_away_pm", 1.2)])
    db.commit()

    assert canonical_venue_xg(db, canonical_team_id=1, competition_name="Premier League", season_key="2026") is None
    db.close()


def test_wrong_season_or_competition_returns_none():
    from backend.core.prediction.canonical_venue_xg import canonical_venue_xg

    db, dbmod = _session()
    s = _snap(dbmod, key="s1", avail=datetime(2026, 9, 1), metric_count=4, season="2025-2026")
    db.add(s); db.flush()
    db.add_all([_val(dbmod, s.id, k, 1.0) for k in
                ("xg_for_home_pm", "xg_for_away_pm", "xga_home_pm", "xga_away_pm")])
    db.commit()

    assert canonical_venue_xg(db, canonical_team_id=1, competition_name="Premier League", season_key="2026") is None
    assert canonical_venue_xg(db, canonical_team_id=1, competition_name="Serie A", season_key="2025-2026") is None
    db.close()


def test_latest_snapshot_wins_per_metric():
    from backend.core.prediction.canonical_venue_xg import canonical_venue_xg

    db, dbmod = _session()
    old = _snap(dbmod, key="old", avail=datetime(2026, 8, 1), metric_count=4)
    new = _snap(dbmod, key="new", avail=datetime(2026, 9, 1), metric_count=4)
    db.add_all([old, new]); db.flush()
    for mid in ("xg_for_home_pm", "xg_for_away_pm", "xga_home_pm", "xga_away_pm"):
        db.add(_val(dbmod, old.id, mid, 1.0))
        db.add(_val(dbmod, new.id, mid, 2.0))
    db.commit()

    out = canonical_venue_xg(db, canonical_team_id=1, competition_name="Premier League", season_key="2026")
    assert out == {"xg_home_pm": 2.0, "xg_away_pm": 2.0, "xga_home_pm": 2.0, "xga_away_pm": 2.0}
    db.close()
