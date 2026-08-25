from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    TeamCanonical,
    TeamProviderId,
    TeamStatSnapshot,
    TeamStatValue,
)
from backend.services.team_stat_snapshot_service import (
    SnapshotConflictError,
    latest_snapshot,
    persist_snapshot,
    query_snapshots,
)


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


def _snapshot_kwargs(team_id: int, now: datetime) -> dict:
    return {
        "ingestion_run_id": "run-1",
        "provider": "sofascore",
        "source": "test-adapter",
        "canonical_team_id": team_id,
        "provider_team_id": "99",
        "provider_team_name": "Test United",
        "competition_key": "eng.1",
        "season_key": "2026-2027",
        "stage_key": "",
        "scope": "overall",
        "available_at": now,
        "coverage_end_at": now - timedelta(hours=1),
        "sample_size": 8,
        "metrics": {
            "xg_for_pm": 1.25,
            "box_shot_rate": {
                "value": 0.0,
                "unit": "rate",
                "provider_field": "boxShotPct",
                "sample_size": 8,
                "transform_version": "adapter-v1",
            },
        },
        "raw_payload": {"provider": "sofascore", "version": 1},
        "quality_status": "VALID",
        "adapter_version": "adapter-v1",
        "schema_version": "team-stat-snapshot-v1",
        "scraped_at": now,
    }


def test_persist_snapshot_is_idempotent_and_preserves_zero(session):
    team = TeamCanonical(canonical_name="Test United")
    session.add(team)
    session.commit()
    now = datetime.utcnow()
    kwargs = _snapshot_kwargs(team.id, now)

    first = persist_snapshot(session, **kwargs)
    second = persist_snapshot(session, **kwargs)

    assert first.id == second.id
    assert session.query(TeamStatSnapshot).count() == 1
    values = {value.metric_key: value for value in first.values}
    assert values["box_shot_rate"].value == 0.0
    assert values["box_shot_rate"].unit == "rate"
    assert values["xg_for_pm"].unit == "per_match"


def test_same_ingestion_run_retry_keeps_first_observation_timestamp(session):
    team = TeamCanonical(canonical_name="Test United")
    session.add(team)
    session.commit()
    first_seen = datetime.utcnow() - timedelta(minutes=5)
    kwargs = _snapshot_kwargs(team.id, first_seen)
    first = persist_snapshot(session, **kwargs)

    retry_seen = first_seen + timedelta(minutes=5)
    kwargs.update(available_at=retry_seen, scraped_at=retry_seen)
    retry = persist_snapshot(session, **kwargs)

    assert retry.id == first.id
    assert retry.available_at == first_seen
    assert session.query(TeamStatSnapshot).count() == 1


def test_explicit_idempotency_key_rejects_different_content(session):
    team = TeamCanonical(canonical_name="Test United")
    session.add(team)
    session.commit()
    now = datetime.utcnow()
    kwargs = _snapshot_kwargs(team.id, now)
    kwargs["snapshot_key"] = "a" * 64
    persist_snapshot(session, **kwargs)

    kwargs["metrics"] = {"xg_for_pm": 2.0}
    with pytest.raises(SnapshotConflictError):
        persist_snapshot(session, **kwargs)


def test_pit_query_requires_known_pre_kickoff_coverage(session):
    team = TeamCanonical(canonical_name="Test United")
    session.add(team)
    session.commit()
    now = datetime.utcnow()
    eligible = persist_snapshot(session, **_snapshot_kwargs(team.id, now))
    legacy_kwargs = _snapshot_kwargs(team.id, now - timedelta(minutes=1))
    legacy_kwargs.update(
        ingestion_run_id="legacy",
        coverage_end_at=None,
        raw_payload={"legacy": True},
        backfill_status="LEGACY_CURRENT_STATE",
    )
    persist_snapshot(session, **legacy_kwargs)

    rows = query_snapshots(
        session,
        canonical_team_id=team.id,
        competition_key="eng.1",
        season_key="2026-2027",
        scope="overall",
        decision_at=now,
        kickoff_at=now + timedelta(hours=2),
    )

    assert [row.id for row in rows] == [eligible.id]
    assert latest_snapshot(
        session,
        canonical_team_id=team.id,
        competition_key="eng.1",
        season_key="2026-2027",
        scope="overall",
        decision_at=now,
        kickoff_at=now + timedelta(hours=2),
    ).id == eligible.id


def test_query_uses_current_provider_mapping_before_stored_snapshot_identity(session):
    charleroi = TeamCanonical(canonical_name="Royal Charleroi SC")
    antwerp = TeamCanonical(canonical_name="Royal Antwerp FC")
    session.add_all([charleroi, antwerp])
    session.flush()
    session.add(TeamProviderId(
        canonical_team_id=antwerp.id,
        provider="sofascore",
        provider_team_id="2889",
        provider_team_name="Royal Antwerp FC",
        status="AUTO_VERIFIED",
    ))
    session.commit()
    kwargs = _snapshot_kwargs(charleroi.id, datetime.utcnow())
    kwargs.update(
        provider_team_id="2889",
        provider_team_name="Royal Antwerp FC",
    )
    snapshot = persist_snapshot(session, **kwargs)

    assert query_snapshots(session, canonical_team_id=charleroi.id) == []
    assert [row.id for row in query_snapshots(
        session,
        canonical_team_id=antwerp.id,
    )] == [snapshot.id]


def test_query_follows_stored_canonical_redirect_without_mutating_snapshot(session):
    current = TeamCanonical(canonical_name="Current")
    session.add(current)
    session.flush()
    old = TeamCanonical(
        canonical_name="Old",
        status="MERGED",
        merged_into_canonical_id=current.id,
    )
    session.add(old)
    session.commit()
    kwargs = _snapshot_kwargs(old.id, datetime.utcnow())
    kwargs.update(provider_team_id=None, provider_team_name="Old")
    snapshot = persist_snapshot(session, **kwargs)

    assert [row.id for row in query_snapshots(
        session,
        canonical_team_id=current.id,
    )] == [snapshot.id]
    session.refresh(snapshot)
    assert snapshot.canonical_team_id == old.id


def test_pit_query_rejects_snapshot_scraped_after_decision(session):
    team = TeamCanonical(canonical_name="Test United")
    session.add(team)
    session.commit()
    decision = datetime.utcnow()
    kwargs = _snapshot_kwargs(team.id, decision)
    kwargs.update(
        available_at=decision - timedelta(minutes=10),
        coverage_end_at=decision - timedelta(minutes=20),
        scraped_at=decision + timedelta(minutes=1),
    )
    persist_snapshot(session, **kwargs)

    rows = query_snapshots(
        session,
        canonical_team_id=team.id,
        competition_key="eng.1",
        season_key="2026-2027",
        decision_at=decision,
        kickoff_at=decision + timedelta(hours=1),
    )

    assert rows == []


def test_snapshot_tables_are_append_only_at_database_level(session):
    team = TeamCanonical(canonical_name="Test United")
    session.add(team)
    session.commit()
    snapshot = persist_snapshot(
        session,
        **_snapshot_kwargs(team.id, datetime.utcnow()),
    )

    with pytest.raises(DatabaseError, match="append-only"):
        session.execute(
            text(
                "UPDATE team_stat_snapshots "
                "SET quality_status = 'MUTATED' WHERE id = :id"
            ),
            {"id": snapshot.id},
        )
        session.commit()
    session.rollback()

    session.add(
        TeamStatValue(
            snapshot_id=snapshot.id,
            metric_key="late_orm_metric",
            value=9.9,
            unit="value",
        )
    )
    with pytest.raises(ValueError, match="sealed snapshot"):
        session.commit()
    session.rollback()

    with pytest.raises(DatabaseError, match="snapshot is sealed"):
        session.execute(
            text(
                "INSERT INTO team_stat_values "
                "(snapshot_id, metric_key, value, unit, validation_status, created_at) "
                "VALUES (:snapshot_id, 'late_sql_metric', 9.9, 'value', "
                "'VALID', :created_at)"
            ),
            {"snapshot_id": snapshot.id, "created_at": datetime.utcnow()},
        )
        session.commit()
    session.rollback()
