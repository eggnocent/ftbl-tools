from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services.match_identity_service import MatchIdentityService
from backend.services.scrape_job_service import ScrapeJobService
from backend.services.team_identity_service import TeamIdentityService
from backend.tools.smoke_test_fotmob_lineup_executor import run_smoke


@pytest.fixture
def session(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    monkeypatch.setattr("backend.tools.smoke_test_fotmob_lineup_executor.init_db", lambda: None)
    monkeypatch.setattr("backend.tools.smoke_test_fotmob_lineup_executor.SessionLocal", lambda: db)
    try:
        yield db
    finally:
        db.close()


def mapped_match(session, *, with_match_provider=True):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("Argentina", is_national_team=True)
    away = svc.upsert_canonical_team("Brazil", is_national_team=True)
    for team, prefix in ((home, "h"), (away, "a")):
        svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        svc.upsert_provider_mapping(team.id, "fotmob", f"{prefix}f", team.canonical_name, status="MANUAL_APPROVED")
        svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    match = Match(
        id=15711,
        home_team="Argentina",
        away_team="Brazil",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.flush()
    if with_match_provider:
        MatchIdentityService(session).upsert_match_provider_id(
            match_id=match.id,
            provider="fotmob",
            provider_match_id="4500001",
            provider_match_name="Argentina vs Brazil",
            status="MANUAL_APPROVED",
        )
    session.commit()
    return match


def test_smoke_reports_match_provider_mapping_required(session):
    match = mapped_match(session, with_match_provider=False)

    result = run_smoke(match.id, "force_refresh", execute_via_worker=False)

    assert result["status"] == "MATCH_PROVIDER_MAPPING_REQUIRED"
    assert result["missing"] == ["fotmob_match_id"]
    assert result["result"] == "FAIL"


def test_smoke_execute_via_worker_passes(monkeypatch, session):
    match = mapped_match(session)

    def fake_run_job(job_id, worker_id=None):
        svc = ScrapeJobService(session)
        claimed = svc.claim_job(job_id, worker_id or "test-worker")
        assert claimed is not None
        summary = {
            "provider_fetch_attempted": True,
            "provider_fetch_success": True,
            "used_cache": False,
            "raw_rows_inserted": 1,
            "raw_rows_updated": 0,
            "lineup_team_rows_inserted": 2,
            "lineup_team_rows_updated": 0,
            "lineup_player_rows_inserted": 22,
            "lineup_player_rows_updated": 0,
            "players_found": 22,
            "starters_found": 22,
            "substitutes_found": 0,
        }
        svc.update_scrape_job_progress(job_id, processed_delta=1, success_delta=1, result=summary)
        svc.mark_scrape_job_success(job_id, result=summary)
        return {"status": "SUCCESS"}

    monkeypatch.setattr("backend.tools.smoke_test_fotmob_lineup_executor.run_job", fake_run_job)

    result = run_smoke(match.id, "force_refresh", execute_via_worker=True)

    assert result["result"] == "PASS"
    assert result["status_after"] == "SUCCESS"
    assert result["players_found"] == 22
    assert result["duplicate_lineup_players"] == 0
