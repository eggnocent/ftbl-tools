from __future__ import annotations

from datetime import datetime, timedelta
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.models.database import Base, TeamStats
from backend.services.match_competition_context import TeamCompetitionContext
from backend.services.prediction_service import PredictionService


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)()


def test_resolved_parent_stats_win_even_when_cup_sample_is_equal():
    db = _db()
    db.add_all([
        TeamStats(id=1, team_name="Blackpool", canonical_team_id=444,
                  league="Carabao Cup", season="2025-2026", matches_played=1,
                  xg_per_match=0.3, xga_per_match=1.7,
                  avg_goals_for=0.1, avg_goals_against=1.0),
        TeamStats(id=2, team_name="Blackpool", canonical_team_id=444,
                  league="League One", season="2026-2027", matches_played=1,
                  xg_per_match=1.5, xga_per_match=1.1,
                  avg_goals_for=1.2, avg_goals_against=0.8),
    ])
    db.commit()
    service = PredictionService(db, read_season="2026-2027")

    stats = service._get_enriched_stats(
        "Blackpool", "Carabao Cup", 444,
        season="2026-2027", cutoff_at=datetime(2026, 8, 25),
        parent_competition="League One",
    )

    assert stats["stats_source"] == "League One"
    assert stats["league"] == "League One"
    # Existing continental/cup blending may combine the parent baseline with
    # supplementary cup data. The identity contract is that the selected row
    # and source remain the resolved parent, not that every metric is unblended.
    assert stats["matches_played"] == 1
    assert stats["xg_per_match"] != 0.3
    cutover = service._cup_stats_cutover_side(
        "Blackpool", "Carabao Cup", 444,
        TeamCompetitionContext(
            canonical_team_id=444, parent_competition_key="League One",
            pyramid_level=3, evidence_source="team_stats_current_season",
            evidence_season="2026-2027", team_stats_row_id=2,
        ),
        stats,
    )
    assert cutover == {
        "legacy_source": "Carabao Cup",
        "legacy_team_stats_row_id": 1,
        "resolved_source": "League One",
        "resolved_team_stats_row_id": 2,
        "resolved_season": "2026-2027",
        "source_changed": True,
    }


def test_regular_league_lookup_is_unchanged_without_parent_context():
    db = _db()
    db.add(TeamStats(id=3, team_name="Arsenal", canonical_team_id=10,
                     league="Premier League", season="2026-2027", matches_played=5,
                     xg_per_match=1.8, xga_per_match=0.9))
    db.commit()
    service = PredictionService(db, read_season="2026-2027")

    stats = service._get_enriched_stats(
        "Arsenal", "Premier League", 10,
        season="2026-2027", cutoff_at=datetime(2026, 8, 25),
    )

    assert stats["stats_source"] == "Premier League"
    assert stats["xg_per_match"] == 1.8


def test_enriched_stats_reject_current_row_updated_after_availability_cutoff():
    db = _db()
    cutoff = datetime(2026, 8, 25, 18, 45)
    db.add_all([
        TeamStats(id=10, team_name="Blackpool", canonical_team_id=444,
                  league="League One", season="2026-2027", matches_played=2,
                  xg_per_match=2.9, xga_per_match=0.2,
                  updated_at=cutoff + timedelta(seconds=1)),
        TeamStats(id=11, team_name="Blackpool", canonical_team_id=444,
                  league="League One", season="2025-2026", matches_played=46,
                  xg_per_match=1.1, xga_per_match=1.2,
                  updated_at=cutoff - timedelta(days=7)),
    ])
    db.commit()
    service = PredictionService(db, read_season="2026-2027")

    stats = service._get_enriched_stats(
        "Blackpool", "League One", 444,
        season="2026-2027", cutoff_at=datetime(2026, 8, 26, 1, 45),
        available_as_of=cutoff,
    )

    assert stats["xg_per_match"] == 1.1
    assert stats["xg_per_match"] != 2.9
