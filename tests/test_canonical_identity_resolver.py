from __future__ import annotations

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, TeamCanonical
from backend.services.canonical_identity_resolver import (
    CanonicalRedirectError,
    equivalent_canonical_ids,
    resolve_canonical_id,
)
from backend.services.team_identity_merge import merge_canonical_entities


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _team(db, team_id: int, name: str, *, target: int | None = None, status="ACTIVE"):
    db.add(TeamCanonical(
        id=team_id,
        canonical_name=name,
        status=status,
        merged_into_canonical_id=target,
    ))


def test_resolves_redirect_chain_and_equivalent_ids(session):
    _team(session, 1, "Oldest", target=2, status="MERGED")
    _team(session, 2, "Old", target=3, status="MERGED")
    _team(session, 3, "Current")
    _team(session, 4, "Other")
    session.commit()

    assert resolve_canonical_id(session, 1) == 3
    assert resolve_canonical_id(session, 3) == 3
    assert equivalent_canonical_ids(session, 3) == {1, 2, 3}
    assert equivalent_canonical_ids(session, 1) == {1, 2, 3}


def test_rejects_self_redirect_and_cycle(session):
    _team(session, 1, "Self", target=1, status="MERGED")
    _team(session, 2, "Cycle A", target=3, status="MERGED")
    _team(session, 3, "Cycle B", target=2, status="MERGED")
    session.commit()

    with pytest.raises(CanonicalRedirectError, match="self redirect"):
        resolve_canonical_id(session, 1)
    with pytest.raises(CanonicalRedirectError, match="cycle"):
        resolve_canonical_id(session, 2)


def test_rejects_chain_beyond_hop_cap(session):
    for team_id in range(1, 5):
        _team(
            session,
            team_id,
            f"Team {team_id}",
            target=team_id + 1 if team_id < 4 else None,
            status="MERGED" if team_id < 4 else "ACTIVE",
        )
    session.commit()

    with pytest.raises(CanonicalRedirectError, match="hop limit"):
        resolve_canonical_id(session, 1, max_hops=2)


def test_merge_records_redirect_and_backfills_legacy_merged_row(session):
    _team(session, 10, "Survivor")
    _team(session, 20, "Loser")
    session.commit()

    first = merge_canonical_entities(session, 10, 20)
    session.commit()
    loser = session.get(TeamCanonical, 20)
    assert first["redirects"] == 1
    assert loser.status == "MERGED"
    assert loser.merged_into_canonical_id == 10

    second = merge_canonical_entities(session, 10, 20)
    assert second["skipped"] is True
    assert second["redirects"] == 0

    loser.merged_into_canonical_id = None
    session.commit()
    legacy = merge_canonical_entities(session, 10, 20)
    session.commit()
    assert legacy["redirects"] == 1
    assert loser.merged_into_canonical_id == 10


def test_additive_redirect_schema_upgrades_existing_table():
    from backend.models.database import ensure_canonical_redirect_schema

    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE teams_canonical (
                id INTEGER PRIMARY KEY,
                canonical_name TEXT NOT NULL,
                status TEXT NOT NULL
            )
        """))
        conn.commit()
        assert ensure_canonical_redirect_schema(conn) == "MIGRATED"
        assert ensure_canonical_redirect_schema(conn) == "ALREADY_CURRENT"
        columns = {
            column["name"]
            for column in inspect(conn).get_columns("teams_canonical")
        }
        indexes = {
            index["name"]
            for index in inspect(conn).get_indexes("teams_canonical")
        }
        assert "merged_into_canonical_id" in columns
        assert "ix_teams_canonical_merged_into" in indexes
