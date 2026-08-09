from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.routes import router
import backend.api.routes as routes
from backend.models.database import Base, Match, ScrapeJob, WhoScoredStage, get_db
from backend.services.match_identity_service import MatchIdentityService
from backend.services.scrape_job_service import ScrapeJobService
from backend.services.team_identity_service import TeamIdentityService


@pytest.fixture
def client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    def override_db():
        try:
            yield db
        finally:
            pass

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    try:
        yield TestClient(app), db
    finally:
        db.close()


def _stage(db):
    db.add(WhoScoredStage(
        provider="whoscored",
        league_key_internal="uefa.wc_qualifiers",
        season_id="2026",
        stage_id="22001",
        stage_name="Qualifiers",
        region_id=252,
        tournament_id=1,
        competition_type="international",
        status="OK",
        scan_status="OK",
    ))
    db.commit()


def _ready_match(db, match_id=None):
    svc = TeamIdentityService(db)
    home = svc.upsert_canonical_team("Argentina", is_national_team=True)
    away = svc.upsert_canonical_team("Brazil", is_national_team=True)
    for team, prefix in ((home, "h"), (away, "a")):
        svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        svc.upsert_provider_mapping(team.id, "fotmob", f"{prefix}f", team.canonical_name, status="MANUAL_APPROVED")
        svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    match = Match(
        id=match_id,
        home_team="Argentina",
        away_team="Brazil",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    db.add(match)
    db.commit()
    MatchIdentityService(db).upsert_match_provider_id(
        match_id=match.id,
        provider="fotmob",
        provider_match_id=f"fm-{match.id}",
        provider_match_name="Argentina vs Brazil",
        status="MANUAL_APPROVED",
    )
    db.commit()
    return match


def _missing_match(db, match_id=None):
    svc = TeamIdentityService(db)
    home = svc.upsert_canonical_team("Argentina", is_national_team=True)
    away = svc.upsert_canonical_team("Brazil", is_national_team=True)
    for team, prefix in ((home, "h"), (away, "a")):
        svc.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        svc.upsert_provider_mapping(team.id, "fotmob", f"{prefix}f", team.canonical_name, status="CANDIDATE")
        svc.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    match = Match(
        id=match_id,
        home_team="Argentina",
        away_team="Brazil",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    db.add(match)
    db.commit()
    return match


def test_dry_run_team_stats_scope_does_not_create_job(client):
    api, db = client
    _stage(db)

    response = api.post("/api/scrape/team-stats", json={
        "scope_type": "competition",
        "scope_key": "22001",
        "competition_type": "international",
        "mode": "missing_only",
        "dry_run": True,
    })

    assert response.status_code == 200
    assert response.json()["status"] == "DRY_RUN"
    assert response.json()["estimated_items"] == 1
    assert db.query(ScrapeJob).count() == 0


def test_real_team_stats_scope_creates_job(client):
    api, db = client
    _stage(db)

    response = api.post("/api/scrape/team-stats", json={
        "scope_type": "competition",
        "scope_key": "22001",
        "competition_type": "international",
        "mode": "missing_only",
        "dry_run": False,
    })

    payload = response.json()
    assert payload["status"] == "QUEUED"
    assert payload["job_id"]
    assert db.query(ScrapeJob).count() == 1


def test_match_lineup_returns_team_mapping_required(client):
    api, db = client
    match = _missing_match(db)

    response = api.post(f"/api/scrape/match/{match.id}/lineup")

    assert response.status_code == 200
    assert response.json()["status"] == "TEAM_MAPPING_REQUIRED"
    assert "home.fotmob_team_id" in response.json()["missing"]


def test_match_lineup_creates_job_when_ready(client):
    api, db = client
    match = _ready_match(db)

    response = api.post(f"/api/scrape/match/{match.id}/lineup")

    payload = response.json()
    assert payload["status"] == "QUEUED"
    assert payload["match_id"] == str(match.id)
    assert db.query(ScrapeJob).filter_by(job_type="MATCH_LINEUP").count() == 1


def test_match_player_stats_creates_job_when_ready(client):
    api, db = client
    match = _ready_match(db)

    response = api.post(f"/api/scrape/match/{match.id}/player-stats")

    payload = response.json()
    assert payload["status"] == "QUEUED"
    assert payload["match_id"] == str(match.id)
    assert db.query(ScrapeJob).filter_by(job_type="MATCH_PLAYER_STATS").count() == 1


def test_match_player_stats_requires_match_provider_mapping(client):
    api, db = client
    match = _ready_match(db)
    row = MatchIdentityService(db).get_match_provider_mapping(match.id, "fotmob", production_only=False)
    db.delete(row)
    db.commit()

    response = api.post(f"/api/scrape/match/{match.id}/player-stats")

    payload = response.json()
    assert payload["status"] == "MATCH_PROVIDER_MAPPING_REQUIRED"
    assert db.query(ScrapeJob).filter_by(job_type="MATCH_PLAYER_STATS").count() == 0


def test_job_status_and_cancel_endpoints(client):
    api, db = client
    match = _ready_match(db)
    created = api.post(f"/api/scrape/match/{match.id}/all").json()

    detail = api.get(f"/api/scrape/jobs/{created['job_id']}").json()
    assert detail["status"] == "QUEUED"
    assert detail["progress_percent"] == 0.0

    cancelled = api.post(f"/api/scrape/jobs/{created['job_id']}/cancel").json()
    assert cancelled["status"] == "CANCELLED"
    assert cancelled["cancel_status"] == "CANCELLED"


def test_job_status_endpoint_returns_progress_percent(client):
    api, db = client
    svc = ScrapeJobService(db)
    job = svc.create_scrape_job("TEAM_STATS_SCOPE", "competition", "22001", "missing_only", {}, total_items=4)
    svc.update_scrape_job_progress(job.id, processed_delta=4, success_delta=4)
    svc.mark_scrape_job_success(job.id, result={"items": []})

    detail = api.get(f"/api/scrape/jobs/{job.id}").json()

    assert detail["status"] == "SUCCESS"
    assert detail["progress_percent"] == 100.0
    assert detail["processed_items"] == 4


def test_cancel_completed_job_is_rejected_without_status_change(client):
    api, db = client
    svc = ScrapeJobService(db)
    job = svc.create_scrape_job("TEAM_STATS_SCOPE", "competition", "22001", "missing_only", {}, total_items=1)
    svc.mark_scrape_job_success(job.id, result={"items": []})

    payload = api.post(f"/api/scrape/jobs/{job.id}/cancel").json()

    assert payload["status"] == "SUCCESS"
    assert payload["cancel_status"] == "NOT_CANCELLED_TERMINAL"


def test_cancel_race_reports_actual_terminal_status(client, monkeypatch):
    api, db = client
    svc = ScrapeJobService(db)
    job = svc.create_scrape_job(
        "TEAM_STATS_SCOPE",
        "competition",
        "22001",
        "missing_only",
        {},
        total_items=1,
    )

    def _finish_before_cancel(service, job_id):
        return service.mark_scrape_job_success(job_id, result={"items": []})

    monkeypatch.setattr(ScrapeJobService, "cancel_scrape_job", _finish_before_cancel)

    payload = api.post(f"/api/scrape/jobs/{job.id}/cancel").json()

    assert payload["status"] == "SUCCESS"
    assert payload["cancel_status"] == "NOT_CANCELLED_TERMINAL"


def test_match_15711_all_creates_stubbed_job_when_ready(client):
    api, db = client
    match = _ready_match(db, match_id=15711)

    response = api.post(f"/api/scrape/match/{match.id}/all")

    payload = response.json()
    assert payload["status"] == "QUEUED"
    job = db.query(ScrapeJob).filter_by(job_type="MATCH_ALL_DATA", scope_key="15711").one()
    assert job.mode == "force_refresh"


def test_match_15719_all_always_queues_and_defers_mapping_check(client):
    """Kontrak /all sejak fix-hang 2026-07: respons SELALU {QUEUED, job_id}.

    Dulu endpoint ini membangun plan + autoresolve FotMob SINKRON di handler dan
    bisa membalas TEAM_MAPPING_REQUIRED — tapi itu bikin request nge-hang 30-40s
    (autoresolve termasuk discovery Playwright) sampai $fetch frontend timeout.
    Sekarang job dibuat segera dan seluruh kerja berat pindah ke background;
    mapping yang tak resolve muncul sebagai job FAILED beserta plan-nya, bukan
    sebagai status HTTP. Test lama meng-encode kontrak sinkron yang sudah mati.
    """
    api, db = client
    match = _missing_match(db, match_id=15719)

    payload = api.post(f"/api/scrape/match/{match.id}/all").json()

    assert payload["status"] == "QUEUED"
    assert payload["job_id"]
    assert db.query(ScrapeJob).filter_by(job_type="MATCH_ALL_DATA", scope_key="15719").count() == 1


def test_match_all_data_plan_still_flags_missing_team_mapping(client):
    """Invariant yang sesungguhnya dijaga: planner TETAP menolak mapping tak terverifikasi.

    Pengecekannya cuma pindah tempat (handler → background), jadi yang diuji
    langsung planner-nya — tanpa menyentuh jaringan/Playwright.
    """
    from backend.services.scrape_planner_service import ScrapePlannerService

    _, db = client
    match = _missing_match(db, match_id=15720)

    plan = ScrapePlannerService(db).build_match_all_data_plan(match.id)

    assert plan["status"] != "READY"
    assert any("fotmob" in str(item).lower() for item in plan.get("missing", []))


def test_today_match_batch_queues_only_todays_scheduled_matches(client, monkeypatch):
    api, db = client
    now = datetime(2026, 8, 6, 12, 0)
    monkeypatch.setattr(routes, "_now_wib", lambda: now)
    monkeypatch.setattr(routes, "_run_today_match_all_data_batch", lambda *_: None)

    today = _ready_match(db, match_id=15731)
    today.match_date = datetime(2026, 8, 6, 20, 0)
    today.status = "scheduled"
    tomorrow = Match(
        id=15732,
        home_team="Tomorrow Home",
        away_team="Tomorrow Away",
        league="Test League",
        match_date=datetime(2026, 8, 7, 1, 0),
        status="scheduled",
    )
    finished = Match(
        id=15733,
        home_team="Finished Home",
        away_team="Finished Away",
        league="Test League",
        match_date=datetime(2026, 8, 6, 19, 0),
        status="finished",
    )
    db.add_all([tomorrow, finished])
    db.commit()

    response = api.post("/api/scrape/matches/today/all")

    assert response.status_code == 200
    assert response.json()["status"] == "QUEUED"
    assert response.json()["total_items"] == 1
    job = db.query(ScrapeJob).filter_by(job_type="MATCH_ALL_DATA_BATCH").one()
    assert job.payload_json["match_ids"] == [today.id]
