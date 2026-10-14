from __future__ import annotations

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api import routes
from backend.models import database as database_module
from backend.models.database import (
    Base,
    ScrapeJob,
    TeamCanonical,
    TeamProviderId,
    TeamStatSnapshot,
    TeamStats,
)
from backend.services.scrape_job_service import ScrapeJobService, scrape_job_to_dict


class _HttpSession:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _isolate_sofascore_provider_bulk_lock():
    """Keep a failed Tier B test from poisoning every later trigger test."""
    lock = routes._sofascore_provider_bulk_lock
    if lock.locked():
        lock.release()
    yield
    leaked = lock.locked()
    if leaked:
        lock.release()
    assert not leaked, "Tier B provider lock was not released"


@pytest.fixture(autouse=True)
def _no_inter_league_pause(monkeypatch):
    """Jeda anti-flag antar-liga (15–45 dtk) — tak relevan untuk logika progres."""
    monkeypatch.setattr(
        "backend.scraper.sofascore_http.inter_league_pause", lambda: None
    )


def test_tier_b_bulk_job_reports_progress(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()
    http_session = _HttpSession()
    scraped: list[tuple[str, int]] = []

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(
        routes,
        "_tier_league_list",
        lambda tier: ["League One", "League Two"] if tier.upper() == "B" else [],
    )
    monkeypatch.setattr(
        routes,
        "_save_sofascore_team_stats",
        lambda league, _session, scrape_job_id=None: scraped.append(
            (league, scrape_job_id)
        ),
    )
    freshness_calls: list[str] = []
    monkeypatch.setattr(
        routes,
        "scrape_batch_match_stats",
        lambda league, **_kwargs: freshness_calls.append(league),
    )
    monkeypatch.setattr(
        "backend.scraper.sofascore_http.make_session",
        lambda: http_session,
    )

    tasks = BackgroundTasks()
    queued = routes.trigger_sofascore_stats_all_tier(
        "B",
        tasks,
        request_db,
    )

    assert queued["status"] == "RUNNING"
    assert queued["progress_percent"] == 0.0
    assert queued["total_items"] == 2
    assert queued["job_id"] == queued["id"]
    assert len(tasks.tasks) == 1

    tasks.tasks[0].func()
    request_db.expire_all()
    job = request_db.query(ScrapeJob).filter_by(id=queued["job_id"]).one()
    payload = scrape_job_to_dict(job)

    assert payload["status"] == "SUCCESS"
    assert payload["processed_items"] == 2
    assert payload["success_count"] == 2
    assert payload["failed_count"] == 0
    assert payload["progress_percent"] == 100.0
    assert scraped == [
        ("League One", job.id),
        ("League Two", job.id),
    ]
    assert freshness_calls == []
    assert http_session.closed is True
    request_db.close()
    engine.dispose()


def test_tier_b_bulk_deduplicates_active_job(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(
        routes,
        "_tier_league_list",
        lambda _tier: ["League One"],
    )

    first_tasks = BackgroundTasks()
    first = routes.trigger_sofascore_stats_all_tier(
        "B",
        first_tasks,
        request_db,
    )
    second_tasks = BackgroundTasks()
    second = routes.trigger_sofascore_stats_all_tier(
        "B",
        second_tasks,
        request_db,
    )

    assert second["job_id"] == first["job_id"]
    assert second["deduplicated"] is True
    assert len(first_tasks.tasks) == 1
    assert len(second_tasks.tasks) == 0
    ScrapeJobService(request_db).cancel_scrape_job(first["job_id"])
    first_tasks.tasks[0].func()
    assert not routes._sofascore_provider_bulk_lock.locked()
    request_db.close()
    engine.dispose()


def test_tier_b_bulk_honors_cancel_before_worker_start(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()
    session_created = False

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(
        routes,
        "_tier_league_list",
        lambda _tier: ["League One"],
    )

    def _make_session():
        nonlocal session_created
        session_created = True
        return _HttpSession()

    monkeypatch.setattr(
        "backend.scraper.sofascore_http.make_session",
        _make_session,
    )

    tasks = BackgroundTasks()
    queued = routes.trigger_sofascore_stats_all_tier(
        "B",
        tasks,
        request_db,
    )
    ScrapeJobService(request_db).cancel_scrape_job(queued["job_id"])
    tasks.tasks[0].func()
    request_db.expire_all()
    job = request_db.query(ScrapeJob).one()

    assert job.status == "CANCELLED"
    assert job.processed_items == 0
    assert session_created is False
    request_db.close()
    engine.dispose()


def test_tier_b_bulk_marks_failed_when_all_leagues_fail(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(
        routes,
        "_tier_league_list",
        lambda _tier: ["League One", "League Two"],
    )
    monkeypatch.setattr(
        routes,
        "_save_sofascore_team_stats",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("empty provider response")
        ),
    )
    monkeypatch.setattr(
        "backend.scraper.sofascore_http.make_session",
        _HttpSession,
    )

    tasks = BackgroundTasks()
    queued = routes.trigger_sofascore_stats_all_tier(
        "B",
        tasks,
        request_db,
    )
    tasks.tasks[0].func()
    request_db.expire_all()
    payload = scrape_job_to_dict(request_db.query(ScrapeJob).one())

    assert payload["status"] == "FAILED"
    assert payload["processed_items"] == 2
    assert payload["success_count"] == 0
    assert payload["failed_count"] == 2
    assert payload["skipped_count"] == 0
    assert payload["progress_percent"] == 100.0
    request_db.close()
    engine.dispose()


def test_sofascore_empty_payload_refuses_false_success(monkeypatch) -> None:
    monkeypatch.setattr(routes, "sofascore_team_stats", lambda *_args, **_kwargs: [])

    with pytest.raises(RuntimeError, match="refusing false success"):
        routes._save_sofascore_team_stats("League One", session=_HttpSession())


def test_sofascore_stats_uses_verified_provider_identity_before_fuzzy(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    seed = Session()
    seed.add(TeamCanonical(id=314000, canonical_name="Kashiwa Reysol", country="Japan"))
    seed.add(
        TeamProviderId(
            canonical_team_id=314000,
            provider="sofascore",
            provider_team_id="3140",
            provider_team_name="Kashiwa Reysol",
            status="AUTO_VERIFIED",
            source="test",
        )
    )
    seed.add(
        TeamStats(
            team_name="Legacy Non Matching Name",
            canonical_team_id=314000,
            league="J1 League",
            season="2026",
            matches_played=0,
        )
    )
    seed.commit()
    seed.close()

    monkeypatch.setattr(database_module, "SessionLocal", Session)
    monkeypatch.setattr(routes, "sofascore_team_stats", lambda *_args, **_kwargs: [{
        "sofascore_team_id": 3140,
        "sofascore_team_name": "Kashiwa Reysol",
        "matches_played": 22,
        "sc_xg_per_match": 1.55,
        "_expected_team_count": 1,
    }])

    result = routes._save_sofascore_team_stats(
        "J1 League",
        session=_HttpSession(),
        season="2026",
    )

    db = Session()
    try:
        rows = db.query(TeamStats).all()
        assert result["saved_teams"] == 1
        assert len(rows) == 1
        assert rows[0].team_name == "Legacy Non Matching Name"
        assert rows[0].canonical_team_id == 314000
        assert rows[0].sofascore_team_id == 3140
        assert rows[0].matches_played == 22
        assert rows[0].sc_xg_per_match == 1.55
    finally:
        db.close()
        engine.dispose()


def test_sofascore_snapshot_failure_rolls_back_legacy_team_stats(monkeypatch) -> None:
    from backend.services import team_stat_ingestion_service

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    seed = Session()
    seed.add(
        TeamStats(
            team_name="Atomic FC",
            league="J1 League",
            season="2026",
            matches_played=0,
        )
    )
    seed.commit()
    seed.close()

    monkeypatch.setattr(database_module, "SessionLocal", Session)
    monkeypatch.setattr(routes, "sofascore_team_stats", lambda *_args, **_kwargs: [{
        "sofascore_team_id": 881,
        "sofascore_team_name": "Atomic FC",
        "matches_played": 22,
        "sc_xg_per_match": 1.55,
        "_expected_team_count": 1,
    }])

    def fail_snapshot(*_args, **_kwargs):
        raise RuntimeError("snapshot storage unavailable")

    monkeypatch.setattr(
        team_stat_ingestion_service,
        "persist_sofascore_snapshots",
        fail_snapshot,
    )

    with pytest.raises(RuntimeError, match="snapshot storage unavailable"):
        routes._save_sofascore_team_stats(
            "J1 League",
            session=_HttpSession(),
            season="2026",
        )

    db = Session()
    try:
        row = db.query(TeamStats).one()
        assert row.matches_played == 0
        assert row.sofascore_team_id is None
        assert row.sc_xg_per_match is None
        assert db.query(TeamStatSnapshot).count() == 0
    finally:
        db.close()
        engine.dispose()


def test_tier_b_main_challenge_aborts_all_follow_up_requests(monkeypatch) -> None:
    from backend.scraper.sofascore_http import SofascoreChallengeError

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()
    freshness_calls: list[str] = []

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(
        routes,
        "_tier_league_list",
        lambda _tier: ["League One", "League Two"],
    )
    monkeypatch.setattr(
        routes,
        "_save_sofascore_team_stats",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            SofascoreChallengeError("provider flagged")
        ),
    )
    monkeypatch.setattr(
        routes,
        "scrape_batch_match_stats",
        lambda league, **_kwargs: freshness_calls.append(league),
    )
    monkeypatch.setattr(
        "backend.scraper.sofascore_http.make_session",
        _HttpSession,
    )

    tasks = BackgroundTasks()
    queued = routes.trigger_sofascore_stats_all_tier("B", tasks, request_db)
    tasks.tasks[0].func()
    request_db.expire_all()
    payload = scrape_job_to_dict(request_db.query(ScrapeJob).one())

    assert payload["status"] == "FAILED"
    assert payload["processed_items"] == 2
    assert payload["failed_count"] == 1
    assert payload["skipped_count"] == 1
    assert payload["progress_percent"] == 100.0
    assert freshness_calls == []
    request_db.close()
    engine.dispose()


def test_tier_b_freshness_challenge_marks_partial_and_stops_hook(monkeypatch) -> None:
    from backend.scraper.sofascore_http import SofascoreChallengeError

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()
    freshness_calls: list[str] = []

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(
        routes,
        "_tier_league_list",
        lambda _tier: ["League One", "League Two"],
    )
    monkeypatch.setattr(
        routes,
        "_save_sofascore_team_stats",
        lambda league, *_args, **_kwargs: {
            "league": league,
            "expected_teams": 20,
            "fetched_teams": 20,
            "saved_teams": 20,
        },
    )

    def _challenge(league, **_kwargs):
        freshness_calls.append(league)
        raise SofascoreChallengeError("provider flagged")

    monkeypatch.setattr(routes, "scrape_batch_match_stats", _challenge)
    monkeypatch.setattr(
        "backend.scraper.sofascore_http.make_session",
        _HttpSession,
    )

    tasks = BackgroundTasks()
    routes.trigger_sofascore_stats_all_tier("B", tasks, request_db)
    tasks.tasks[0].func()
    request_db.expire_all()
    payload = scrape_job_to_dict(request_db.query(ScrapeJob).one())

    assert payload["status"] == "SUCCESS"
    assert payload["processed_items"] == 2
    assert payload["success_count"] == 2
    assert payload["failed_count"] == 0
    assert payload["skipped_count"] == 0
    assert payload["progress_percent"] == 100.0
    assert freshness_calls == []
    request_db.close()
    engine.dispose()


def test_xg_refresh_challenge_is_deferred_without_affecting_team_stats(monkeypatch) -> None:
    from backend.scraper.sofascore_http import SofascoreChallengeError

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(routes, "_tier_league_list", lambda _tier: ["League One"])
    monkeypatch.setattr(
        routes,
        "scrape_batch_match_stats",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            SofascoreChallengeError("provider flagged")
        ),
    )

    tasks = BackgroundTasks()
    queued = routes.trigger_sofascore_xg_refresh(
        "League One", tasks, request_db,
    )
    tasks.tasks[0].func()
    request_db.expire_all()
    payload = scrape_job_to_dict(request_db.query(ScrapeJob).one())

    assert payload["job_type"] == "MATCH_XG_REFRESH"
    assert payload["status"] == "PARTIAL_SUCCESS"
    assert payload["processed_items"] == 1
    assert payload["success_count"] == 0
    assert payload["failed_count"] == 0
    assert payload["skipped_count"] == 1
    assert payload["result_json"]["deferred"] is True
    assert payload["result_json"]["deferred_reason"].startswith("CHALLENGE:")
    request_db.close()
    engine.dispose()


def test_xg_refresh_is_bounded_to_one_league_and_fifteen_recent_matches(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()
    calls: list[tuple[str, dict]] = []

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(routes, "_tier_league_list", lambda _tier: ["League One"])

    def _refresh(league, **kwargs):
        calls.append((league, kwargs))
        return {"pending": 3, "processed": 3, "saved": 3, "teams_updated": 6}

    monkeypatch.setattr(routes, "scrape_batch_match_stats", _refresh)

    tasks = BackgroundTasks()
    queued = routes.trigger_sofascore_xg_refresh("League One", tasks, request_db)
    tasks.tasks[0].func()
    request_db.expire_all()
    payload = scrape_job_to_dict(request_db.query(ScrapeJob).one())

    assert len(calls) == 1
    called_league, kwargs = calls[0]
    assert called_league == "League One"
    assert kwargs["limit"] == 15
    assert kwargs["skip_fotmob"] is True
    assert kwargs["db"] is not None
    assert len(kwargs["since_date"]) == 10
    assert payload["status"] == "SUCCESS"
    assert payload["result_json"]["deferred"] is False
    assert payload["result_json"]["response"]["teams_updated"] == 6
    request_db.close()
    engine.dispose()


def test_xg_all_refresh_queues_known_leagues_sequentially(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()
    calls: list[str] = []

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(routes, "_tier_league_list", lambda tier: ["League One", "League Two"] if tier == "B" else [])

    def _refresh(league, **kwargs):
        calls.append(league)
        return {"pending": 3, "processed": 3, "saved": 3, "teams_updated": 6}

    monkeypatch.setattr(routes, "scrape_batch_match_stats", _refresh)

    tasks = BackgroundTasks()
    queued = routes.trigger_sofascore_xg_all_refresh(tasks, db=request_db)
    assert queued["league_count"] == 2
    tasks.tasks[0].func()
    request_db.expire_all()
    payload = scrape_job_to_dict(request_db.query(ScrapeJob).one())

    assert calls == ["League One", "League Two"]
    assert payload["status"] == "SUCCESS"
    assert payload["processed_items"] == 2
    assert payload["success_count"] == 2
    request_db.close()
    engine.dispose()


def test_xg_all_combined_runs_tsdl_gap_fill_per_league(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()
    sofa_calls: list[str] = []
    tsdl_calls: list[str] = []

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(
        routes, "_tier_league_list",
        lambda tier: ["League One", "League Two"] if tier == "B" else [],
    )

    def _refresh(league, **kwargs):
        sofa_calls.append(league)
        return {"pending": 3, "processed": 3, "saved": 3, "teams_updated": 6}

    def _gap_fill(db, league):
        tsdl_calls.append(league)
        return {"source": "tsdl", "filled": []}

    monkeypatch.setattr(routes, "scrape_batch_match_stats", _refresh)
    monkeypatch.setattr(routes, "_tsdl_xg_gap_fill", _gap_fill)

    tasks = BackgroundTasks()
    queued = routes.trigger_tier_xg_refresh_all(tasks, db=request_db)
    assert queued["include_tsdl"] is True
    assert queued["league_count"] == 2
    tasks.tasks[0].func()
    request_db.expire_all()
    payload = scrape_job_to_dict(request_db.query(ScrapeJob).one())

    assert sofa_calls == ["League One", "League Two"]
    assert tsdl_calls == ["League One", "League Two"]
    assert payload["status"] == "SUCCESS"
    request_db.close()
    engine.dispose()


def test_tier_b_incomplete_team_coverage_is_not_full_success(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(routes, "_tier_league_list", lambda _tier: ["League One"])
    monkeypatch.setattr(
        routes,
        "_save_sofascore_team_stats",
        lambda league, *_args, **_kwargs: {
            "league": league,
            "expected_teams": 20,
            "fetched_teams": 1,
            "saved_teams": 1,
        },
    )
    monkeypatch.setattr(
        routes,
        "scrape_batch_match_stats",
        lambda *_args, **_kwargs: {"pending": 0, "processed": 0, "saved": 0},
    )
    monkeypatch.setattr(
        "backend.scraper.sofascore_http.make_session",
        _HttpSession,
    )

    tasks = BackgroundTasks()
    routes.trigger_sofascore_stats_all_tier("B", tasks, request_db)
    tasks.tasks[0].func()
    request_db.expire_all()
    job = request_db.query(ScrapeJob).one()
    payload = scrape_job_to_dict(job)

    assert payload["status"] == "PARTIAL_SUCCESS"
    assert payload["processed_items"] == 1
    assert payload["success_count"] == 0
    assert payload["failed_count"] == 1
    assert job.result_json["partial_team_stats"]["League One"]["fetched_teams"] == 1
    request_db.close()
    engine.dispose()


def test_tier_b_stale_provider_season_is_reported_not_promoted(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()

    monkeypatch.setattr(routes, "SessionLocal", Session)
    monkeypatch.setattr(routes, "_tier_league_list", lambda _tier: ["League One"])
    monkeypatch.setattr(
        routes,
        "_save_sofascore_team_stats",
        lambda league, *_args, **_kwargs: {
            "league": league,
            "target_season": "2026-2027",
            "provider_season": "2025-2026",
            "ingestion_run_id": "sofascore:league-one:test",
            "expected_teams": 20,
            "fetched_teams": 20,
            "saved_teams": 20,
            "snapshot_count": 20,
        },
    )
    monkeypatch.setattr(
        routes,
        "scrape_batch_match_stats",
        lambda *_args, **_kwargs: {"pending": 0, "processed": 0, "saved": 0},
    )
    monkeypatch.setattr(
        "backend.scraper.sofascore_http.make_session",
        _HttpSession,
    )

    tasks = BackgroundTasks()
    routes.trigger_sofascore_stats_all_tier("B", tasks, request_db)
    tasks.tasks[0].func()
    request_db.expire_all()
    job = request_db.query(ScrapeJob).one()

    assert job.status == "PARTIAL_SUCCESS"
    assert (job.processed_items, job.success_count, job.failed_count, job.skipped_count) == (
        1,
        0,
        0,
        1,
    )
    result = job.result_json or {}
    assert result["stale_leagues"]["League One"]["provider_season"] == "2025-2026"
    assert result["ingestion_runs"]["League One"] == "sofascore:league-one:test"
    request_db.close()
    engine.dispose()


def test_tier_b_worker_session_init_failure_is_terminal(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()
    calls = 0

    def _session_factory():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("worker session unavailable")
        return Session()

    monkeypatch.setattr(routes, "SessionLocal", _session_factory)
    monkeypatch.setattr(routes, "_tier_league_list", lambda _tier: ["League One"])

    tasks = BackgroundTasks()
    routes.trigger_sofascore_stats_all_tier("B", tasks, request_db)
    tasks.tasks[0].func()
    request_db.expire_all()
    job = request_db.query(ScrapeJob).one()

    assert job.status == "FAILED"
    assert "worker initialization failed" in job.error_summary
    assert not routes._sofascore_provider_bulk_lock.locked()
    request_db.close()
    engine.dispose()


def test_tier_b_team_stats_does_not_open_a_second_xg_session(monkeypatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    request_db = Session()
    calls = 0

    def _session_factory():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("freshness session unavailable")
        return Session()

    monkeypatch.setattr(routes, "SessionLocal", _session_factory)
    monkeypatch.setattr(routes, "_tier_league_list", lambda _tier: ["League One"])
    monkeypatch.setattr(
        routes,
        "_save_sofascore_team_stats",
        lambda league, *_args, **_kwargs: {
            "league": league,
            "expected_teams": 20,
            "fetched_teams": 20,
            "saved_teams": 20,
        },
    )
    monkeypatch.setattr(
        "backend.scraper.sofascore_http.make_session",
        _HttpSession,
    )

    tasks = BackgroundTasks()
    routes.trigger_sofascore_stats_all_tier("B", tasks, request_db)
    tasks.tasks[0].func()
    request_db.expire_all()
    job = request_db.query(ScrapeJob).one()

    assert job.status == "SUCCESS"
    assert job.processed_items == 1
    assert job.success_count == 1
    assert calls == 1
    assert job.error_summary is None
    assert job.result_json["successful_leagues"] == ["League One"]
    assert not routes._sofascore_provider_bulk_lock.locked()
    request_db.close()
    engine.dispose()
