from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import AhForwardEvaluation, Base, Match


def _entry(match_id: int) -> AhForwardEvaluation:
    return AhForwardEvaluation(
        match_id=match_id,
        selector_arm="exact_shadow",
        side="Home",
        line=-0.25,
        home_perspective_line=-0.25,
        entry_status="VALID",
        entry_odds=1.95,
        entry_devig_implied_prob=0.5128,
    )


def test_runner_captures_due_close_and_settles_finished_evidence(monkeypatch):
    from backend.tools import capture_ah_closing_odds as tool

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine)
    now = datetime(2026, 8, 8, 12, 0)
    db = TestSession()
    db.add_all([
        Match(id=1, home_team="Due", away_team="Close", league="Test", match_date=now + timedelta(minutes=2), status="scheduled"),
        Match(id=2, home_team="Done", away_team="Settled", league="Test", match_date=now - timedelta(hours=2), status="finished", home_score=1, away_score=1),
        _entry(1),
        _entry(2),
    ])
    db.commit()
    db.close()

    calls: list[int] = []
    monkeypatch.setattr(tool, "SessionLocal", TestSession)
    monkeypatch.setattr(tool, "fetch_closing_odds", lambda match_id, db: calls.append(match_id) or 4)

    report = tool.run(limit=100, settle=True, now=now)

    assert report["matches_found"] == 1
    assert report["results"] == [{
        "match_id": 1,
        "fixture": "Due vs Close",
        "predictions_updated": 4,
    }]
    assert report["settlement"] == {"settled": 1}
    assert calls == [1]


def test_runner_reports_one_match_error_and_continues(monkeypatch):
    from backend.tools import capture_ah_closing_odds as tool

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine)
    now = datetime(2026, 8, 8, 12, 0)
    db = TestSession()
    db.add_all([
        Match(id=1, home_team="Works", away_team="One", league="Test", match_date=now, status="scheduled"),
        Match(id=2, home_team="Fails", away_team="Two", league="Test", match_date=now, status="scheduled"),
        _entry(1),
        _entry(2),
    ])
    db.commit()
    db.close()

    def fetch(match_id, _db):
        if match_id == 2:
            raise RuntimeError("provider unavailable")
        return 3

    monkeypatch.setattr(tool, "SessionLocal", TestSession)
    monkeypatch.setattr(tool, "fetch_closing_odds", fetch)

    report = tool.run(limit=100, settle=False, now=now)

    assert report["matches_found"] == 2
    assert report["results"] == [
        {"match_id": 1, "fixture": "Works vs One", "predictions_updated": 3},
        {"match_id": 2, "error": "provider unavailable"},
    ]
    assert report["settlement"] == {"settled": 0}
