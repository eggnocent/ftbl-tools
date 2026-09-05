from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, OuForwardEvaluation


def test_runner_uses_the_t_minus_15_to_t_plus_5_close_window(monkeypatch):
    from backend.tools import capture_ou_closing_odds as runner

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    now = datetime(2026, 8, 8, 12, 0)
    db.add_all([
        Match(id=1, home_team="Future", away_team="Team", league="Demo", match_date=now + timedelta(hours=7, minutes=10)),
        Match(id=2, home_team="Late", away_team="Team", league="Demo", match_date=now + timedelta(hours=7) - timedelta(minutes=10)),
        OuForwardEvaluation(match_id=1, direction="Under", line=3.5, entry_status="VALID", closing_status="PENDING"),
        OuForwardEvaluation(match_id=2, direction="Under", line=3.5, entry_status="VALID", closing_status="PENDING"),
    ])
    db.commit()
    fetched = []
    monkeypatch.setattr(runner, "SessionLocal", lambda: db)
    monkeypatch.setattr(runner, "fetch_closing_odds", lambda match_id, _db: fetched.append(match_id) or 0)

    result = runner.run(now=now, settle=False)

    assert result["matches_found"] == 1
    assert fetched == [1]

