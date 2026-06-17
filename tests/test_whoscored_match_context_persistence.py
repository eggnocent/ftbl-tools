from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, MatchPreviousMeeting, MatchRecentForm, MatchVenueContext
from backend.services.match_identity_service import MatchIdentityService
from backend.services.team_identity_service import TeamIdentityService
from backend.services.whoscored_match_context_service import (
    WHOSCORED_DOM_SOURCE,
    scrape_and_store_whoscored_match_context,
)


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


def mapped_match(session):
    svc = TeamIdentityService(session)
    home = svc.upsert_canonical_team("England", country="England", is_national_team=True)
    away = svc.upsert_canonical_team("Croatia", country="Croatia", is_national_team=True)
    serbia = svc.upsert_canonical_team("Serbia", country="Serbia", is_national_team=True)
    faroes = svc.upsert_canonical_team("Faroe Islands", country="Faroe Islands", is_national_team=True)
    svc.upsert_alias(faroes.id, "F. Islands", provider="whoscored")
    for team, provider_id in ((home, "1"), (away, "2"), (serbia, "3"), (faroes, "4")):
        svc.upsert_provider_mapping(team.id, "whoscored", provider_id, team.canonical_name, status="AUTO_VERIFIED")
    match = Match(
        id=10,
        home_team="England",
        away_team="Croatia",
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
    )
    session.add(match)
    session.flush()
    MatchIdentityService(session).upsert_match_provider_id(
        match_id=match.id,
        provider="whoscored",
        provider_match_id="1953900",
        provider_match_url="https://www.whoscored.com/matches/1953900/show/international-fifa-world-cup-2026-england-croatia",
        status="MANUAL_APPROVED",
    )
    session.commit()
    return match, home, away, serbia, faroes


def raw_dom_result():
    previous = [
        {"ws_match_id": str(1000 + idx), "date": date, "competition": comp, "home_team": home, "away_team": away, "home_score": hs, "away_score": as_}
        for idx, (date, comp, home, away, hs, as_) in enumerate(
            [
                ("13-06-2021", "UEC", "England", "Croatia", 1, 0),
                ("18-11-2018", "UNL", "England", "Croatia", 2, 1),
                ("12-10-2018", "UNL", "Croatia", "England", 0, 0),
                ("11-07-2018", "WOC", "Croatia", "England", 2, 1),
                ("09-09-2009", "WQE", "England", "Croatia", 5, 1),
                ("10-09-2008", "WQE", "Croatia", "England", 1, 4),
                ("01-01-2007", "FR", "England", "Croatia", 0, 0),
            ]
        )
    ]
    home = [
        {"date": f"{13 + idx:02d}-11-25", "competition": "WCQ", "home_team": "England", "away_team": opponent, "home_score": hs, "away_score": as_, "result": result}
        for idx, (opponent, hs, as_, result) in enumerate(
            [
                ("Serbia", 2, 0, "W"),
                ("Albania", 2, 1, "W"),
                ("Slovenia", 0, 0, "D"),
                ("France", 1, 2, "L"),
                ("Latvia", 3, 0, "W"),
                ("USA", 1, 1, "D"),
                ("Czechia", 4, 2, "W"),
            ]
        )
    ]
    away = [
        {"date": f"{14 + idx:02d}-11-25", "competition": "WCQ", "home_team": opponent, "away_team": "Croatia", "home_score": hs, "away_score": as_, "result": result}
        for idx, (opponent, hs, as_, result) in enumerate(
            [
                ("F. Islands", 1, 3, "W"),
                ("Montenegro", 2, 3, "W"),
                ("Czech Republic", 1, 1, "D"),
                ("Spain", 1, 0, "L"),
                ("Gibraltar", 0, 4, "W"),
                ("Turkey", 2, 2, "D"),
                ("USA", 1, 2, "W"),
            ]
        )
    ]
    return {
        "url": "https://www.whoscored.com/matches/1953900/show/international-fifa-world-cup-2026-england-croatia",
        "home_team": "England",
        "away_team": "Croatia",
        "match_header": {
            "whoscored_match_id": "1953900",
            "home_team_name": "England",
            "away_team_name": "Croatia",
            "match_date_text": "Wed, 17-Jun-26",
            "kickoff_time": "21:00",
        },
        "previous_meetings": previous,
        "home_fixtures": home,
        "away_fixtures": away,
        "_meta": {"source": WHOSCORED_DOM_SOURCE},
    }


def test_scrape_and_store_dom_context_idempotent(monkeypatch, session):
    match, home, away, serbia, faroes = mapped_match(session)
    monkeypatch.setattr(
        "backend.services.whoscored_match_context_service.fetch_whoscored_match_context",
        lambda *a, **k: raw_dom_result(),
    )

    first = scrape_and_store_whoscored_match_context(session, match.id, mode="force_refresh")
    second = scrape_and_store_whoscored_match_context(session, match.id, mode="force_refresh")

    assert first["status"] == "SUCCESS"
    assert first["previous_meetings_count"] == 6
    assert first["home_recent_form_count"] == 5
    assert first["away_recent_form_count"] == 5
    assert second["previous_meetings_rows_inserted"] == 0
    assert second["recent_form_rows_inserted"] == 0
    assert session.query(MatchPreviousMeeting).count() == 6
    assert session.query(MatchRecentForm).count() == 10

    england_first = session.query(MatchRecentForm).filter_by(
        match_id=str(match.id),
        canonical_team_id=home.id,
        form_order=1,
    ).one()
    croatia_first = session.query(MatchRecentForm).filter_by(
        match_id=str(match.id),
        canonical_team_id=away.id,
        form_order=1,
    ).one()
    venue = session.query(MatchVenueContext).filter_by(match_id=str(match.id)).one()

    assert england_first.source == WHOSCORED_DOM_SOURCE
    assert england_first.team_score == 2
    assert england_first.opponent_score == 0
    assert england_first.opponent_canonical_team_id == serbia.id
    assert croatia_first.team_score == 3
    assert croatia_first.opponent_score == 1
    assert croatia_first.opponent_canonical_team_id == faroes.id
    assert venue.source == WHOSCORED_DOM_SOURCE
    assert venue.neutral_reason == "NOT_PRESENT_IN_PARSED_DOM"


def test_scrape_and_store_rejects_mismatch_without_rows(monkeypatch, session):
    match, *_ = mapped_match(session)
    bad = raw_dom_result()
    bad["match_header"] = {**bad["match_header"], "home_team_name": "France"}
    bad["home_team"] = "France"
    monkeypatch.setattr(
        "backend.services.whoscored_match_context_service.fetch_whoscored_match_context",
        lambda *a, **k: bad,
    )

    result = scrape_and_store_whoscored_match_context(session, match.id, mode="force_refresh")

    assert result["status"] == "FAILED"
    assert result["error_code"] == "MATCH_URL_MISMATCH"
    assert session.query(MatchPreviousMeeting).count() == 0
    assert session.query(MatchRecentForm).count() == 0
    assert session.query(MatchVenueContext).count() == 0
