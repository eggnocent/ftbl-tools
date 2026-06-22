from __future__ import annotations

import inspect
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest


@pytest.fixture
def mem_db(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import backend.models.database as dbmod

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    dbmod.Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine)
    monkeypatch.setattr(dbmod, "SessionLocal", TestSession)
    monkeypatch.setattr(dbmod, "init_db", lambda: None)
    return TestSession, dbmod


def _seed_match(TestSession, match_id=1, kickoff=None):
    from backend.models.database import Match

    now = datetime(2026, 6, 21, 12, 0, 0, tzinfo=timezone.utc)
    kickoff = kickoff or (now + timedelta(hours=12))
    s = TestSession()
    s.add(Match(id=match_id, home_team=f"Home {match_id}", away_team=f"Away {match_id}",
                league="Test", match_date=kickoff.replace(tzinfo=None),
                status="scheduled"))
    s.commit()
    s.close()
    return now


def _seed_odds(TestSession, match_id=1, bookmaker="1xBet", fetched_at=None):
    from backend.models.database import MatchOdds

    s = TestSession()
    s.add(MatchOdds(match_id=match_id, source="test", bookmaker=bookmaker,
                    market="h2h", home_odds=2.0, draw_odds=3.2, away_odds=3.6,
                    fetched_at=fetched_at))
    s.commit()
    s.close()


def _run(now, match_id=1):
    from backend.tools.audit_forward_odds_freshness import run

    return run(match_ids=[match_id], now=now)


def test_odds_before_kickoff_status_ok(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    _seed_odds(TestSession, fetched_at=(now - timedelta(hours=2)).replace(tzinfo=None))
    out = _run(now)
    assert out["matches"][0]["status"] == "OK"


def test_odds_after_kickoff_status_not_pre_kickoff(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    _seed_odds(TestSession, fetched_at=(now + timedelta(hours=13)).replace(tzinfo=None))
    out = _run(now)
    assert out["matches"][0]["status"] == "ODDS_NOT_PRE_KICKOFF"


def test_post_kickoff_status_blocked(mem_db):
    TestSession, dbmod = mem_db
    now = datetime(2026, 6, 21, 12, 0, 0, tzinfo=timezone.utc)
    _seed_match(TestSession, kickoff=now - timedelta(hours=1))
    _seed_odds(TestSession, fetched_at=(now - timedelta(hours=2)).replace(tzinfo=None))
    out = _run(now)
    assert out["matches"][0]["status"] == "POST_KICKOFF_BLOCKED"
    assert out["summary"]["POST_KICKOFF_BLOCKED"] == 1


def test_missing_odds_status_no_1xbet(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    out = _run(now)
    assert out["matches"][0]["status"] == "NO_1XBET_ODDS"


def test_missing_snapshot_time_status_missing(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    _seed_odds(TestSession, fetched_at=None)
    from backend.models.database import MatchOdds
    s = TestSession()
    row = s.query(MatchOdds).first()
    row.fetched_at = None
    s.commit()
    s.close()
    out = _run(now)
    assert out["matches"][0]["status"] == "ODDS_SNAPSHOT_AT_MISSING"


def test_stale_odds_status_stale(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    _seed_odds(TestSession, fetched_at=(now - timedelta(hours=25)).replace(tzinfo=None))
    out = _run(now)
    assert out["matches"][0]["status"] == "ODDS_STALE"


def test_non_1xbet_ignored(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    _seed_odds(TestSession, bookmaker="Bet365",
               fetched_at=(now - timedelta(hours=2)).replace(tzinfo=None))
    out = _run(now)
    assert out["matches"][0]["status"] == "NO_1XBET_ODDS"


def test_output_json_serializable(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    _seed_odds(TestSession, fetched_at=(now - timedelta(hours=2)).replace(tzinfo=None))
    out = _run(now)
    json.loads(json.dumps(out, default=str))


def test_consistency_tool_reports_no_mismatch_for_same_fixture(mem_db):
    # Root cause: original test hardcoded kickoff = 2026-06-22 00:00 UTC. Both the
    # freshness resolver and the freeze dry-run use wall-clock datetime.now(UTC)
    # internally, so once the real clock passes that timestamp the match becomes
    # POST_KICKOFF_BLOCKED → freshness_status != freeze_status → mismatch.
    # Fix: seed kickoff = now + 12h (wall-clock) so the match is always within
    # the 1-24h freeze window AND always in the future regardless of run date.
    TestSession, dbmod = mem_db
    from backend.models.database import Match

    future_kickoff = datetime.now(timezone.utc) + timedelta(hours=12)
    s = TestSession()
    s.add(Match(id=1, home_team="Home 1", away_team="Away 1",
                league="Test", match_date=future_kickoff.replace(tzinfo=None),
                status="scheduled"))
    s.commit()
    s.close()

    from backend.tools.audit_forward_odds_status_consistency import run

    watchlist = {
        "candidates": [],
        "per_match": [{"match_id": 1, "fixture": "Home 1 vs Away 1",
                       "headline_tier": "NO_EDGE", "eligible_count": 0}],
        "summary": {},
    }
    with patch("backend.tools.build_shadow_watchlist.run", return_value=watchlist):
        out = run([1])
    assert out["summary"] == {"matches_checked": 1, "consistent": True, "mismatches": 0}
    assert out["matches"][0]["freshness_status"] == "NO_1XBET_ODDS"
    assert out["matches"][0]["freeze_status"] == "NO_1XBET_ODDS"


def test_no_db_writes_no_llm_no_production_market_selection():
    import backend.tools.audit_forward_odds_freshness as mod

    src = inspect.getsource(mod)
    for banned in ("db.add(", "db.commit(", "openai", "ollama", "llm_service",
                   "chat_completion", "_python_select_markets", "market_service",
                   ".best_bet ="):
        assert banned not in src
