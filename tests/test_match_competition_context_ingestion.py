from __future__ import annotations

from datetime import datetime
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import backend.api.routes as routes
from backend.api.routes import _save_sofascore_fixtures, _upsert_espn_match
from backend.models.database import (
    Base,
    DomesticCupMatchStateObservation,
    Match,
    MatchCompetitionContext,
    MatchProviderId,
)
from backend.scraper.sofascore import _parse_event_fixture
from backend.services.domestic_cup_ingestion_service import (
    persist_fixture_domestic_cup_evidence,
)


def test_espn_fixture_upsert_persists_provider_identity_and_round_context():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    fixture = {
        "espn_id": "401908122",
        "provider": "espn",
        "home_team": "Blackpool",
        "away_team": "Lincoln City",
        "home_team_espn_id": "346",
        "away_team_espn_id": "314",
        "match_date": datetime(2026, 8, 26, 1, 45),
        "league": "Carabao Cup",
        "league_id": "eng.league_cup",
        "season": "2026-2027",
        "status": "scheduled",
        "home_score": None,
        "away_score": None,
        "competition_context": {
            "source": "espn_scoreboard",
            "provider_match_id": "401908122",
            "round_name": "Second Round",
            "neutral_site": False,
        },
    }
    try:
        match = _upsert_espn_match(db, fixture, {}, context="Carabao Cup")
        db.commit()

        mapping = db.query(MatchProviderId).one()
        context = db.query(MatchCompetitionContext).one()
        observation = db.query(DomesticCupMatchStateObservation).one()
        assert mapping.match_id == str(match.id)
        assert mapping.provider == "espn"
        assert mapping.provider_match_id == "401908122"
        assert context.round_name == "Second Round"
        assert context.round_number == 2
        assert context.tie_format == "SINGLE_LEG"
        assert context.venue_mode == "HOME"
        assert observation.provider == "espn"
        assert observation.evidence_mode == "FORWARD_PIT"
        assert observation.round_name == "Second Round"
        assert observation.tie_format == "SINGLE_LEG"
    finally:
        db.close()


def test_espn_fixture_upsert_refreshes_rescheduled_kickoff():
    """ESPN dapat memindahkan kickoff tanpa mengganti event ID.

    Refresh harus mengubah waktu pada baris yang sama; jika tidak, dashboard
    terus menampilkan jadwal lama sampai operator menghapus fixture secara manual.
    """
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    fixture = {
        "espn_id": "401908124",
        "provider": "espn",
        "home_team": "Blackpool",
        "away_team": "Lincoln City",
        "home_team_espn_id": "346",
        "away_team_espn_id": "314",
        "match_date": datetime(2026, 8, 26, 1, 45),
        "league": "Carabao Cup",
        "league_id": "eng.league_cup",
        "season": "2026-2027",
        "status": "scheduled",
        "home_score": None,
        "away_score": None,
        "competition_context": {},
    }
    try:
        match = _upsert_espn_match(db, fixture, {}, context="Carabao Cup")
        db.commit()

        rescheduled_kickoff = datetime(2026, 8, 26, 3, 30)
        fixture["match_date"] = rescheduled_kickoff
        refreshed = _upsert_espn_match(db, fixture, {}, context="Carabao Cup")
        db.commit()

        assert refreshed.id == match.id
        assert db.query(Match).count() == 1
        assert refreshed.match_date == rescheduled_kickoff
    finally:
        db.close()


def test_active_sofascore_fixture_path_persists_identity_and_context(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    event = {
        "id": 1401908122,
        "startTimestamp": 1787683500,
        "status": {"type": "notstarted"},
        "homeTeam": {"name": "Blackpool"},
        "awayTeam": {"name": "Lincoln City"},
        "tournament": {"uniqueTournament": {"id": 21}},
        "season": {"name": "2026/2027"},
        "roundInfo": {"round": 2, "name": "Second Round"},
        "neutralGround": False,
        "venue": {
            "name": "Bloomfield Road",
            "city": {"name": "Blackpool"},
            "country": {"name": "England"},
        },
    }
    fixture = _parse_event_fixture(event, "Carabao Cup")
    monkeypatch.setattr(routes, "sofascore_scrape_fixtures", lambda *args, **kwargs: [fixture])
    try:
        _save_sofascore_fixtures("Carabao Cup", db)

        mapping = db.query(MatchProviderId).one()
        context = db.query(MatchCompetitionContext).one()
        observation = db.query(DomesticCupMatchStateObservation).one()
        assert mapping.provider == "sofascore"
        assert mapping.provider_match_id == "1401908122"
        assert context.round_name == "Second Round"
        assert context.round_number == 2
        assert context.tie_format == "SINGLE_LEG"
        assert context.venue_mode == "HOME"
        assert observation.provider == "sofascore"
        assert observation.evidence_mode == "FORWARD_PIT"
        assert observation.tie_format == "SINGLE_LEG"
    finally:
        db.close()


def test_missing_additive_context_table_does_not_poison_fixture_transaction():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE match_competition_contexts")
    db = sessionmaker(bind=engine)()
    fixture = {
        "espn_id": "401908123",
        "provider": "espn",
        "home_team": "Blackpool",
        "away_team": "Lincoln City",
        "home_team_espn_id": "346",
        "away_team_espn_id": "314",
        "match_date": datetime(2026, 8, 26, 1, 45),
        "league": "Carabao Cup",
        "league_id": "eng.league_cup",
        "season": "2026-2027",
        "status": "scheduled",
        "home_score": None,
        "away_score": None,
        "competition_context": {
            "source": "espn_scoreboard",
            "provider_match_id": "401908123",
            "round_name": "Second Round",
            "neutral_site": False,
        },
    }
    try:
        match = _upsert_espn_match(db, fixture, {}, context="Carabao Cup")
        db.commit()

        assert match.id is not None
        assert db.query(Match).count() == 1
        assert db.query(MatchProviderId).count() == 0
    finally:
        db.close()


def test_regular_league_fixture_never_writes_domestic_cup_identity_or_state():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    match = Match(
        id=99101,
        home_team="Arsenal",
        away_team="Chelsea",
        league="Premier League",
        league_id="eng.1",
        season="2026-2027",
        match_date=datetime(2026, 8, 29, 14, 0),
        status="scheduled",
    )
    db.add(match)
    db.commit()
    try:
        result = persist_fixture_domestic_cup_evidence(
            db,
            match,
            {
                "provider": "espn",
                "espn_id": "401999101",
                "competition_context": {
                    "source": "espn_scoreboard",
                    "provider_match_id": "401999101",
                    "round_name": "Regular Season",
                },
            },
        )
        db.commit()

        assert result == {"captured": False, "reason_codes": ["NOT_DOMESTIC_CUP"]}
        assert db.query(MatchProviderId).count() == 0
        assert db.query(MatchCompetitionContext).count() == 0
        assert db.query(DomesticCupMatchStateObservation).count() == 0
    finally:
        db.close()
