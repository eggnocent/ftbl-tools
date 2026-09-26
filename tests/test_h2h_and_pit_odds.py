from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, HeadToHead, MatchOdds
from backend.services.odds_service import get_odds_summary
from backend.services.ws_team_features_service import get_h2h_records


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_h2h_fuzzy_fallback_does_not_substitute_bolton_for_wolves():
    db = _db()
    db.add(HeadToHead(
        home_team="Sheffield United",
        away_team="Bolton Wanderers",
        match_date=datetime(2019, 2, 2),
        home_score=2,
        away_score=0,
    ))
    db.commit()

    rows = get_h2h_records("Sheffield United", "Wolverhampton Wanderers", db=db)

    assert rows == []


def test_odds_summary_as_of_uses_only_pre_kickoff_quote_per_line():
    db = _db()
    db.add_all([
        MatchOdds(
            match_id=1, source="1xbet", bookmaker="1xbet", market="spreads",
            handicap_line=-0.25, home_odds=2.10, away_odds=1.70,
            fetched_at=datetime(2026, 9, 13, 9, 0),
        ),
        MatchOdds(
            match_id=1, source="1xbet", bookmaker="1xbet", market="spreads",
            handicap_line=-0.25, home_odds=9.90, away_odds=1.01,
            fetched_at=datetime(2026, 9, 13, 12, 0),
        ),
    ])
    db.commit()

    odds = get_odds_summary(
        1,
        db,
        as_of=datetime(2026, 9, 13, 11, 0),
    )

    assert odds["spreads_lines"] == [{
        "line": -0.25,
        "home": 2.10,
        "away": 1.70,
        "implied_home": odds["spreads_lines"][0]["implied_home"],
        "implied_away": odds["spreads_lines"][0]["implied_away"],
    }]
    assert odds["fetched_at"] == "2026-09-13T09:00:00"
