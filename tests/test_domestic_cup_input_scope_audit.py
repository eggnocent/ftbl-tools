from __future__ import annotations

from datetime import datetime, timedelta
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    Match,
    MatchCompetitionContext,
    TeamStats,
)
from backend.tools.audit_domestic_cup_input_scope import audit_input_scope


NOW = datetime(2026, 8, 25, 12, 0)


def test_audit_is_read_only_and_compares_cup_with_selected_parent_samples():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    db.add_all([
        TeamStats(
            id=1, team_name="Blackpool", canonical_team_id=444,
            league="League One", season="2026-2027", matches_played=5,
            updated_at=NOW - timedelta(days=1)),
        TeamStats(
            id=2, team_name="Lincoln City", canonical_team_id=917,
            league="Championship", season="2026-2027", matches_played=5,
            updated_at=NOW - timedelta(days=1)),
    ])
    for index in range(5):
        date = datetime(2026, 7, 15) + timedelta(days=index)
        db.add(Match(
            id=index + 1, home_team="Blackpool", away_team=f"L1-{index}",
            league="League One", season="2026-2027", status="finished",
            home_score=1, away_score=0, match_date=date,
        ))
        db.add(Match(
            id=index + 11, home_team=f"C-{index}", away_team="Lincoln City",
            league="Championship", season="2026-2027", status="finished",
            home_score=0, away_score=1, match_date=date,
        ))
    db.add(Match(
        id=100, home_team="Blackpool", away_team="Lincoln City",
        home_canonical_team_id=444, away_canonical_team_id=917,
        league="Carabao Cup", season="2026-2027", status="scheduled",
        match_date=NOW + timedelta(days=1),
    ))
    db.commit()

    report = audit_input_scope(db, as_of=NOW, include_details=True)

    assert report["read_only"] is True
    assert report["matches"] == 1
    assert report["scope_sources"] == {"PARENT_LEAGUE": 2}
    assert report["sample_coverage"]["legacy_cup"]["ge_5"] == 0
    assert report["sample_coverage"]["selected_scope"]["ge_5"] == 2
    assert report["details"][0]["sides"]["home"]["selected_competition"] == "League One"
    assert db.query(MatchCompetitionContext).count() == 0
    db.close()
