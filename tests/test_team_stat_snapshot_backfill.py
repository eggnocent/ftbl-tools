from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    TeamAliasCanonical,
    TeamCanonical,
    TeamProviderId,
    TeamStatSnapshot,
    TeamStats,
)
from backend.tools.backfill_team_stat_snapshots import backfill


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        yield db
    finally:
        db.close()


def test_duplicate_backfill_uses_survivor_and_never_mutates_legacy(session):
    team = TeamCanonical(canonical_name="Test United")
    session.add(team)
    session.flush()
    session.add(
        TeamProviderId(
            canonical_team_id=team.id,
            provider="sofascore",
            provider_team_id="99",
            provider_team_name="Test United",
            status="AUTO_VERIFIED",
        )
    )
    older = datetime.utcnow() - timedelta(days=2)
    newer = datetime.utcnow() - timedelta(days=1)
    complete_old = TeamStats(
        team_name="Test United",
        sofascore_team_id=99,
        league="Test League",
        league_id="test.1",
        season="2026-2027",
        matches_played=8,
        goals_for=10,
        goals_against=6,
        xg=11.0,
        xg_per_match=1.375,
        avg_possession=55.0,
        updated_at=older,
    )
    sparse_new = TeamStats(
        team_name="Test United",
        sofascore_team_id=99,
        league="Test League",
        league_id="test.1",
        season="2026-2027",
        matches_played=8,
        xg=12.0,
        avg_shots=10.0,
        updated_at=newer,
    )
    session.add_all([complete_old, sparse_new])
    session.commit()
    original_old_shots = complete_old.avg_shots

    first = backfill(db=session, apply=True)
    second = backfill(db=session, apply=True)
    session.refresh(complete_old)

    assert first["duplicate_groups"] == 1
    assert first["extra_duplicate_rows"] == 1
    assert first["safe_fields_merged"] >= 1
    assert any(conflict["field"] == "xg" for conflict in first["conflicts"])
    assert first["snapshots_created"] == 2
    assert second["snapshots_created"] == 0
    assert second["snapshots_existing"] == 2
    assert complete_old.avg_shots == original_old_shots
    assert session.query(TeamStats).count() == 2

    snapshots = session.query(TeamStatSnapshot).all()
    assert {snapshot.provider for snapshot in snapshots} == {"legacy", "sofascore"}
    assert all(snapshot.coverage_end_at is None for snapshot in snapshots)
    assert all(snapshot.available_at == newer for snapshot in snapshots)
    assert all(snapshot.backfill_status == "LEGACY_PARTIAL" for snapshot in snapshots)
    sofa = next(snapshot for snapshot in snapshots if snapshot.provider == "sofascore")
    metrics = {value.metric_key: value for value in sofa.values}
    assert metrics["possession_rate"].value == pytest.approx(0.55)
    assert metrics["shots_for_pm"].value == pytest.approx(10.0)


def test_backfill_plan_does_not_write(session):
    session.add(
        TeamStats(
            team_name="Unmapped FC",
            league="Test League",
            season=None,
            matches_played=3,
            goals_for=2,
        )
    )
    session.commit()

    result = backfill(db=session, apply=False)

    assert result["snapshots_planned"] == 1
    assert result["snapshots_created"] == 0
    assert session.query(TeamStatSnapshot).count() == 0


def test_backfill_keeps_alias_rows_with_same_canonical_identity_distinct(session):
    team = TeamCanonical(canonical_name="Canonical FC")
    session.add(team)
    session.flush()
    session.add_all(
        [
            TeamAliasCanonical(
                canonical_team_id=team.id,
                alias="Alias One",
                source="test",
            ),
            TeamAliasCanonical(
                canonical_team_id=team.id,
                alias="Alias Two",
                source="test",
            ),
            TeamStats(
                team_name="Alias One",
                league="Test League",
                season="2026-2027",
                matches_played=5,
                goals_for=7,
            ),
            TeamStats(
                team_name="Alias Two",
                league="Test League",
                season="2026-2027",
                matches_played=5,
                goals_for=6,
            ),
        ]
    )
    session.commit()

    first = backfill(db=session, apply=True)
    second = backfill(db=session, apply=True)

    assert first["snapshots_created"] == 2
    assert second["snapshots_created"] == 0
    snapshots = session.query(TeamStatSnapshot).all()
    assert len(snapshots) == 2
    assert {snapshot.canonical_team_id for snapshot in snapshots} == {team.id}
    assert len({snapshot.snapshot_key for snapshot in snapshots}) == 2
