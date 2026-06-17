from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    WhoScoredCompetition,
    WhoScoredStage,
    WhoScoredTeamStatsCanonical,
    WhoScoredTeamStatsRaw,
)
from backend.services.scrape_executor_service import execute_scrape_job
from backend.services.scrape_job_service import ScrapeJobService
from backend.services.whoscored_mapping_service import _upsert
from backend.tools.smoke_test_scrape_job_executor import _duplicate_audit


@pytest.fixture
def session(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    class NonClosingSession:
        def __getattr__(self, name):
            return getattr(db, name)

        def close(self):
            pass

    monkeypatch.setattr("backend.services.scrape_executor_service.SessionLocal", lambda: NonClosingSession())
    try:
        yield db
    finally:
        db.close()


def _team_stats_job(session, steps, mode="missing_only"):
    return ScrapeJobService(session).create_scrape_job(
        "TEAM_STATS_SCOPE",
        "competition",
        "stage-1",
        mode,
        {"plan": {"estimated_items": len(steps), "steps": steps}},
        total_items=len(steps),
    )


def test_executor_updates_queued_running_success(monkeypatch, session):
    monkeypatch.setattr(
        "backend.services.scrape_executor_service._execute_team_stats_step",
        lambda db, job, step: {"status": "SUCCESS", "stage_id": step["stage_id"]},
    )
    job = _team_stats_job(session, [{"action": "scrape_team_stats_stage", "stage_id": "1"}])

    result = execute_scrape_job(job.id)
    session.refresh(job)

    assert result["status"] == "SUCCESS"
    assert job.status == "SUCCESS"
    assert job.started_at is not None
    assert job.finished_at is not None
    assert job.processed_items == 1
    assert job.success_count == 1


def test_executor_marks_partial_for_success_and_skipped(monkeypatch, session):
    outcomes = iter([
        {"status": "SUCCESS", "stage_id": "1"},
        {"status": "SKIPPED_NOT_AVAILABLE", "stage_id": "2"},
    ])
    monkeypatch.setattr("backend.services.scrape_executor_service._execute_team_stats_step", lambda db, job, step: next(outcomes))
    job = _team_stats_job(session, [
        {"action": "scrape_team_stats_stage", "stage_id": "1"},
        {"action": "scrape_team_stats_stage", "stage_id": "2"},
    ])

    execute_scrape_job(job.id)
    session.refresh(job)

    assert job.status == "PARTIAL_SUCCESS"
    assert job.success_count == 1
    assert job.skipped_count == 1
    assert job.failed_count == 0


def test_executor_marks_failed_when_all_items_fail(monkeypatch, session):
    monkeypatch.setattr(
        "backend.services.scrape_executor_service._execute_team_stats_step",
        lambda db, job, step: {"status": "FAILED", "stage_id": step["stage_id"], "error": "boom"},
    )
    job = _team_stats_job(session, [{"action": "scrape_team_stats_stage", "stage_id": "1"}])

    execute_scrape_job(job.id)
    session.refresh(job)

    assert job.status == "FAILED"
    assert job.failed_count == 1
    assert job.error_summary == "1 item(s) failed"


def test_missing_only_cache_hit_does_not_duplicate_canonical_rows(session):
    session.add(WhoScoredTeamStatsCanonical(
        provider="whoscored",
        cache_key="stage:1:team:333:Overall",
        league_key_internal="uefa.wc_qualifiers",
        season_id="2026",
        stage_id="1",
        scope="Overall",
        team_id=333,
        team_name="Turkey",
    ))
    session.commit()
    job = _team_stats_job(session, [{
        "provider": "whoscored",
        "action": "scrape_team_stats_stage",
        "stage_id": "1",
        "season_id": "2026",
    }])

    execute_scrape_job(job.id)
    session.refresh(job)
    dupes = _duplicate_audit(session)

    assert job.status == "SUCCESS"
    assert job.skipped_count == 1
    assert job.result_json["items"][0]["status"] == "SKIPPED_CACHE_HIT"
    assert job.result_json["used_cache"] is True
    assert job.result_json["provider_fetch_attempted"] is False
    assert session.query(WhoScoredTeamStatsCanonical).count() == 1
    assert dupes["duplicate_canonical_keys"] == 0


def test_raw_upsert_conflict_updates_scraped_at(session):
    old_time = datetime.utcnow() - timedelta(days=1)
    new_time = datetime.utcnow()
    identity = {
        "provider": "whoscored",
        "cache_key": "k",
        "team_id": 333,
        "rate_mode": "per_game",
        "raw_field_name": "rating",
    }
    values = {
        "league_key_internal": "uefa.wc_qualifiers",
        "season_id": "2026",
        "stage_id": "1",
        "scope": "overall",
        "raw_value": 6.9,
        "scraped_at": old_time,
    }
    _upsert(session, WhoScoredTeamStatsRaw, identity, values)
    session.commit()

    _upsert(session, WhoScoredTeamStatsRaw, identity, {**values, "raw_value": 7.1, "scraped_at": new_time})
    session.commit()
    row = session.query(WhoScoredTeamStatsRaw).one()

    assert row.raw_value == 7.1
    assert row.scraped_at == new_time


def test_canonical_upsert_conflict_updates_updated_at(session):
    identity = {
        "provider": "whoscored",
        "league_key_internal": "uefa.wc_qualifiers",
        "season_id": "2026",
        "stage_id": "1",
        "scope": "overall",
        "team_id": 333,
    }
    values = {"cache_key": "canonical", "team_name": "Turkey"}
    _upsert(session, WhoScoredTeamStatsCanonical, identity, values)
    session.commit()
    row = session.query(WhoScoredTeamStatsCanonical).one()
    first_updated = row.updated_at

    _upsert(session, WhoScoredTeamStatsCanonical, identity, {**values, "team_name": "Turkiye"})
    session.commit()
    session.refresh(row)

    assert row.team_name == "Turkiye"
    assert row.updated_at >= first_updated


def test_force_refresh_bypasses_cache_and_records_write_counters(monkeypatch, session):
    session.add(WhoScoredCompetition(
        provider="whoscored",
        league_key_internal="uefa.wc_qualifiers",
        season_id="2026",
        region_id=247,
        tournament_id=721,
        competition_type="international",
    ))
    session.add(WhoScoredStage(
        provider="whoscored",
        league_key_internal="uefa.wc_qualifiers",
        season_id="2026",
        stage_id="1",
        region_id=247,
        tournament_id=721,
        competition_type="international",
        status="OK",
        scan_status="OK",
    ))
    old_time = datetime.utcnow() - timedelta(days=1)
    _upsert(session, WhoScoredTeamStatsRaw, {
        "provider": "whoscored",
        "cache_key": "k",
        "team_id": 333,
        "rate_mode": "per_game",
        "raw_field_name": "rating",
    }, {
        "league_key_internal": "uefa.wc_qualifiers",
        "season_id": "2026",
        "stage_id": "1",
        "scope": "overall",
        "raw_value": 6.9,
        "scraped_at": old_time,
    })
    _upsert(session, WhoScoredTeamStatsCanonical, {
        "provider": "whoscored",
        "league_key_internal": "uefa.wc_qualifiers",
        "season_id": "2026",
        "stage_id": "1",
        "scope": "overall",
        "team_id": 333,
    }, {"cache_key": "canonical", "team_name": "Turkey"})
    session.commit()

    def fake_run_stage(db, spec, retry, backoff_seconds):
        now = datetime.utcnow()
        _upsert(db, WhoScoredTeamStatsRaw, {
            "provider": "whoscored",
            "cache_key": "k",
            "team_id": 333,
            "rate_mode": "per_game",
            "raw_field_name": "rating",
        }, {
            "league_key_internal": "uefa.wc_qualifiers",
            "season_id": "2026",
            "stage_id": "1",
            "scope": "overall",
            "raw_value": 7.2,
            "scraped_at": now,
        })
        _upsert(db, WhoScoredTeamStatsCanonical, {
            "provider": "whoscored",
            "league_key_internal": "uefa.wc_qualifiers",
            "season_id": "2026",
            "stage_id": "1",
            "scope": "overall",
            "team_id": 333,
        }, {"cache_key": "canonical", "team_name": "Turkiye"})
        db.commit()
        return {"ok": True, "status": "OK"}

    monkeypatch.setattr("backend.tools.whoscored_stats_scrape_batch.run_stage", fake_run_stage)
    monkeypatch.setattr(
        "backend.tools.whoscored_stats_scrape_batch.stage_audit",
        lambda db, spec, result: SimpleNamespace(status="OK"),
    )
    job = _team_stats_job(session, [{
        "provider": "whoscored",
        "action": "scrape_team_stats_stage",
        "stage_id": "1",
        "season_id": "2026",
    }], mode="force_refresh")

    execute_scrape_job(job.id)
    session.refresh(job)

    assert job.status == "SUCCESS"
    assert job.result_json["provider_fetch_attempted"] is True
    assert job.result_json["provider_fetch_success"] is True
    assert job.result_json["used_cache"] is False
    assert job.result_json["raw_rows_updated"] > 0
    assert job.result_json["canonical_rows_updated"] > 0
    assert job.result_json["items"][0]["raw_max_scraped_at_after"] > job.result_json["items"][0]["raw_max_scraped_at_before"]
    dupes = _duplicate_audit(session)
    assert dupes["duplicate_raw_native_keys"] == 0
    assert dupes["duplicate_canonical_keys"] == 0


def test_match_all_data_stub_is_partial_not_fake_success(session):
    job = ScrapeJobService(session).create_scrape_job(
        "MATCH_ALL_DATA",
        "match",
        "15711",
        "missing_only",
        {
            "plan": {
                "estimated_items": 1,
                "steps": [
                    {
                        "provider": "fotmob",
                        "action": "scrape_match_lineup",
                        "execution_status": "SKIPPED_NOT_IMPLEMENTED",
                    }
                ],
            }
        },
        total_items=1,
    )

    execute_scrape_job(job.id)
    session.refresh(job)

    assert job.status == "PARTIAL_SUCCESS"
    assert job.skipped_count == 1
    assert job.error_summary == "SKIPPED_NOT_IMPLEMENTED"
    assert job.result_json["items"][0]["status"] == "SKIPPED_NOT_IMPLEMENTED"
