from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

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


def _clear_snapshot_at(TestSession):
    from backend.models.database import MatchOdds

    s = TestSession()
    row = s.query(MatchOdds).first()
    row.fetched_at = None
    s.commit()
    s.close()


def _resolve(now, match_id=1):
    from backend.core.prediction.forward_odds_status import resolve_forward_odds_status

    return resolve_forward_odds_status(match_id, now=now)


def test_no_1xbet_rows_returns_no_odds(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    assert _resolve(now)["status"] == "NO_1XBET_ODDS"


def test_1xbet_row_with_missing_snapshot_returns_missing_snapshot(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    _seed_odds(TestSession, fetched_at=None)
    _clear_snapshot_at(TestSession)
    assert _resolve(now)["status"] == "ODDS_SNAPSHOT_AT_MISSING"


def test_snapshot_after_kickoff_returns_not_pre_kickoff(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    _seed_odds(TestSession, fetched_at=(now + timedelta(hours=13)).replace(tzinfo=None))
    assert _resolve(now)["status"] == "ODDS_NOT_PRE_KICKOFF"


def test_match_already_kicked_off_returns_post_kickoff_blocked(mem_db):
    TestSession, dbmod = mem_db
    now = datetime(2026, 6, 21, 12, 0, 0, tzinfo=timezone.utc)
    _seed_match(TestSession, kickoff=now - timedelta(hours=1))
    _seed_odds(TestSession, fetched_at=(now - timedelta(hours=2)).replace(tzinfo=None))
    assert _resolve(now)["status"] == "POST_KICKOFF_BLOCKED"


def test_stale_odds_returns_stale(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession, kickoff=datetime(2026, 6, 23, 12, 0, 0, tzinfo=timezone.utc))
    _seed_odds(TestSession, fetched_at=(now - timedelta(hours=25)).replace(tzinfo=None))
    out = _resolve(now)
    assert out["status"] == "ODDS_STALE"
    assert out["age_hours"] == 25.0


def test_valid_odds_returns_ok(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    _seed_odds(TestSession, fetched_at=(now - timedelta(hours=2)).replace(tzinfo=None))
    out = _resolve(now)
    assert out["status"] == "OK"
    assert out["reason"] is None
    assert out["odds_available"] is True


def test_non_1xbet_bookmaker_rejected(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    from backend.core.prediction.forward_odds_status import resolve_forward_odds_status

    with pytest.raises(ValueError, match="1xBet only"):
        resolve_forward_odds_status(1, bookmaker="Bet365", now=now)


def test_output_json_serializable(mem_db):
    TestSession, dbmod = mem_db
    now = _seed_match(TestSession)
    _seed_odds(TestSession, fetched_at=(now - timedelta(hours=2)).replace(tzinfo=None))
    json.loads(json.dumps(_resolve(now), default=str))
