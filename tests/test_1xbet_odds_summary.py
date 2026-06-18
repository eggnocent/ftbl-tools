from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, MatchOdds
from backend.services.odds_service import build_1xbet_odds_summary


def session_factory():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def test_build_1xbet_odds_summary_latest_snapshot():
    Session = session_factory()
    db = Session()
    try:
        db.add(Match(id=1, home_team="Home", away_team="Away", league="World Cup"))
        snapshot_at = datetime.utcnow()
        db.add_all([
            MatchOdds(
                match_id=1,
                source="1xbet",
                bookmaker="1xBet",
                market="h2h",
                home_odds=2.10,
                draw_odds=3.40,
                away_odds=3.20,
                fetched_at=snapshot_at,
            ),
            MatchOdds(
                match_id=1,
                source="1xbet",
                bookmaker="1xBet",
                market="totals",
                home_odds=1.90,
                away_odds=1.95,
                over_under_line=2.5,
                fetched_at=snapshot_at,
            ),
            MatchOdds(
                match_id=1,
                source="1xbet",
                bookmaker="1xBet",
                market="btts",
                home_odds=1.85,
                away_odds=1.90,
                fetched_at=snapshot_at,
            ),
        ])
        db.commit()

        summary = build_1xbet_odds_summary(db, 1)

        assert summary["status"] == "AVAILABLE"
        assert summary["bookmaker"] == "1xBet"
        assert summary["latest_snapshot_at"] == snapshot_at.isoformat()
        assert summary["markets_available"] == ["1X2", "OVER_UNDER", "BTTS"]
        assert summary["markets"]["1x2"]["home"] == 2.10
        assert summary["markets"]["1x2"]["overround"] is not None
        assert summary["markets"]["over_under"]["over_2_5"] == 1.90
        assert summary["markets"]["btts"]["yes"] == 1.85
    finally:
        db.close()


def test_build_1xbet_odds_summary_missing_and_stale():
    Session = session_factory()
    db = Session()
    try:
        db.add(Match(id=1, home_team="Home", away_team="Away", league="World Cup"))
        db.commit()

        missing = build_1xbet_odds_summary(db, 1)
        assert missing["status"] == "NOT_AVAILABLE"
        assert "ODDS_1XBET_MISSING" in missing["warnings"]

        db.add(MatchOdds(
            match_id=1,
            source="1xbet",
            bookmaker="1xBet",
            market="h2h",
            home_odds=2.10,
            draw_odds=3.40,
            away_odds=3.20,
            fetched_at=datetime.utcnow() - timedelta(hours=48),
        ))
        db.commit()

        stale = build_1xbet_odds_summary(db, 1, stale_after_hours=24)
        assert stale["status"] == "STALE"
        assert "ODDS_1XBET_STALE" in stale["warnings"]
    finally:
        db.close()
