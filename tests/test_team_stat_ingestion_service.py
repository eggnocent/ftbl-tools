from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    Match,
    MatchStatistics,
    TeamCanonical,
    TeamAliasCanonical,
    TeamProviderId,
    TeamStatSnapshot,
    TeamStats,
)
from backend.services import team_stat_ingestion_service as ingestion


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
        engine.dispose()


def test_sofascore_fuzzy_legacy_rewrite_does_not_verify_identity(session):
    wrong = TeamCanonical(canonical_name="Liverpool")
    session.add(wrong)
    session.commit()

    result = ingestion.persist_sofascore_snapshots(
        session,
        [
            {
                "sofascore_team_name": "Arsenalish",
                "_resolved_team_name": "Liverpool",
                "sofascore_team_id": 99,
                "matches_played": 10,
                "avg_shots": 12.0,
            }
        ],
        league="Premier League",
        season="2026-2027",
        ingestion_run_id="run-fuzzy",
        available_at=datetime(2026, 7, 1, 10, 0),
    )
    session.commit()

    snapshot = session.query(TeamStatSnapshot).one()
    assert result["unmapped"] == ["Arsenalish"]
    assert snapshot.provider_team_name == "Arsenalish"
    assert snapshot.canonical_team_id is None
    assert session.query(TeamProviderId).count() == 0


def test_verified_provider_id_accepts_known_alias_name(session):
    team = TeamCanonical(canonical_name="Royal Antwerp FC")
    session.add(team)
    session.flush()
    session.add_all([
        TeamAliasCanonical(
            canonical_team_id=team.id,
            alias="Antwerp",
            provider="sofascore",
        ),
        TeamProviderId(
            canonical_team_id=team.id,
            provider="sofascore",
            provider_team_id="2889",
            provider_team_name="Royal Antwerp FC",
            status="AUTO_VERIFIED",
        ),
    ])
    session.commit()

    result = ingestion.persist_sofascore_snapshots(
        session,
        [{
            "sofascore_team_name": "Antwerp",
            "sofascore_team_id": 2889,
            "matches_played": 10,
            "avg_shots": 12.0,
        }],
        league="Pro League",
        season="2026-2027",
        ingestion_run_id="run-alias",
        available_at=datetime(2026, 7, 1, 10, 0),
    )

    assert result["persisted"] == 1
    assert session.query(TeamStatSnapshot).one().canonical_team_id == team.id


def test_verified_provider_id_rejects_cross_club_name_without_writes(session):
    antwerp = TeamCanonical(canonical_name="Royal Antwerp FC")
    session.add(antwerp)
    session.flush()
    session.add(TeamProviderId(
        canonical_team_id=antwerp.id,
        provider="sofascore",
        provider_team_id="2889",
        provider_team_name="Royal Antwerp FC",
        status="AUTO_VERIFIED",
    ))
    session.commit()

    with pytest.raises(
        ingestion.ProviderIdentityConflictError,
        match="PROVIDER_IDENTITY_CONFLICT",
    ) as error:
        ingestion.persist_sofascore_snapshots(
            session,
            [{
                "sofascore_team_name": "Royal Charleroi SC",
                "sofascore_team_id": 2889,
                "matches_played": 10,
                "avg_shots": 12.0,
            }],
            league="Pro League",
            season="2026-2027",
            ingestion_run_id="run-conflict",
            available_at=datetime(2026, 7, 1, 10, 0),
        )

    assert error.value.code == "PROVIDER_IDENTITY_CONFLICT"
    assert error.value.context["provider_team_id"] == "2889"
    assert session.query(TeamStatSnapshot).count() == 0
    assert session.query(TeamAliasCanonical).count() == 0


def test_sofascore_batch_is_atomic_when_caller_rolls_back(session, monkeypatch):
    original = ingestion.persist_snapshot
    calls = 0

    def _fail_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("synthetic batch failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(ingestion, "persist_snapshot", _fail_second)
    with pytest.raises(RuntimeError, match="synthetic batch failure"):
        ingestion.persist_sofascore_snapshots(
            session,
            [
                {
                    "sofascore_team_name": "Alpha",
                    "sofascore_team_id": 1,
                    "matches_played": 10,
                    "avg_shots": 10.0,
                },
                {
                    "sofascore_team_name": "Beta",
                    "sofascore_team_id": 2,
                    "matches_played": 10,
                    "avg_shots": 11.0,
                },
            ],
            league="Premier League",
            season="2026-2027",
            ingestion_run_id="run-atomic",
            available_at=datetime(2026, 7, 1, 10, 0),
        )
    session.rollback()

    assert session.query(TeamStatSnapshot).count() == 0


def test_sofascore_match_xg_is_persisted_as_canonical_snapshot(session):
    canonical = TeamCanonical(canonical_name="Arsenal")
    session.add(canonical)
    session.flush()
    session.add(
        TeamProviderId(
            canonical_team_id=canonical.id,
            provider="sofascore",
            provider_team_id="42",
            provider_team_name="Arsenal",
            status="VERIFIED",
        )
    )
    session.add(
        TeamStats(
            team_name="Arsenal",
            sofascore_team_id=42,
            league="Premier League",
            season="2026-2027",
            matches_played=10,
            sc_xg_per_match=1.7,
            sc_xga_per_match=0.9,
        )
    )
    match = Match(
        home_team="Arsenal",
        away_team="Chelsea",
        league="Premier League",
        season="2026-2027",
        match_date=datetime(2026, 7, 10, 15, 0),
        status="finished",
    )
    session.add(match)
    session.flush()
    session.add(
        MatchStatistics(
            match_id=match.id,
            home_xg=1.7,
            away_xg=0.9,
        )
    )
    session.commit()

    result = ingestion.persist_sofascore_match_xg_snapshots(
        session,
        league="Premier League",
        season="2026-2027",
        ingestion_run_id="run-match-xg",
        available_at=datetime(2026, 7, 11, 10, 0),
    )
    session.commit()

    assert result["persisted"] == 1
    snapshot = session.query(TeamStatSnapshot).one()
    assert snapshot.coverage_end_at == datetime(2026, 7, 10, 15, 0)
    values = {value.metric_key: value for value in snapshot.values}
    assert values["xg_for_pm"].value == pytest.approx(1.7)
    assert values["xga_pm"].value == pytest.approx(0.9)


def test_whoscored_uses_metric_denominators_and_scraper_field_names(session):
    ingestion.persist_whoscored_snapshots(
        session,
        [
            {
                "team_name": "Arsenal",
                "team_id": 10,
                "scope": "Overall",
                "apps": 10,
                "xg_pm": 1.5,
                "xga_pm": 1.2,
                "shots_pm": 12.0,
                "shots_conceded_pm": 8.0,
                "shots_on_target_pm": 5.0,
                "valid_apps_per_metric": {
                    "xg_pm": 10,
                    "xga_pm": 2,
                    "shots_pm": 9,
                    "shots_conceded_pm": 8,
                    "shots_on_target_pm": 7,
                },
            }
        ],
        competition="Premier League",
        season="2026-2027",
        stage_key="1",
        ingestion_run_id="run-whoscored",
        available_at=datetime(2026, 7, 1, 10, 0),
    )
    session.commit()

    snapshot = session.query(TeamStatSnapshot).one()
    values = {value.metric_key: value for value in snapshot.values}

    assert values["xg_for_pm"].metric_sample_size == 10
    assert values["xga_pm"].metric_sample_size == 2
    assert values["shots_for_pm"].value == pytest.approx(12.0)
    assert values["shots_for_pm"].provider_field == "shots_pm"
    assert values["shots_for_pm"].metric_sample_size == 9
    assert values["shots_against_pm"].provider_field == "shots_conceded_pm"
    assert values["shots_against_pm"].metric_sample_size == 8
    assert values["shots_on_target_for_pm"].provider_field == "shots_on_target_pm"
    assert values["shots_on_target_for_pm"].metric_sample_size == 7


def test_generic_xg_rejects_zero_and_uses_scope_specific_samples(session):
    team = TeamCanonical(canonical_name="Arsenal")
    session.add(team)
    session.commit()

    result = ingestion.persist_generic_xg_snapshots(
        session,
        [
            {
                "team_name": "Arsenal",
                "matches_played": 10,
                "_home_matches_played": 1,
                "xg_per_match": 0.0,
                "xga_per_match": 1.1,
                "xg_home_pm": 1.4,
                "xga_home_pm": 0.8,
            }
        ],
        provider="understat",
        league="Premier League",
        season="2026-2027",
        ingestion_run_id="run-xg",
        available_at=datetime(2026, 7, 1, 10, 0),
    )
    session.commit()

    snapshots = {
        row.scope: row
        for row in session.query(TeamStatSnapshot).order_by(
            TeamStatSnapshot.scope
        )
    }
    overall_values = {
        value.metric_key: value.value for value in snapshots["overall"].values
    }
    assert "xg_for_pm" not in overall_values
    assert overall_values["xga_pm"] == pytest.approx(1.1)
    assert snapshots["home"].sample_size == 1
    assert {
        value.metric_sample_size for value in snapshots["home"].values
    } == {1}
    assert result["rejected_nonpositive_fields"] == 1
