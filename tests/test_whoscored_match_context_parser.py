from __future__ import annotations

from backend.services.whoscored_match_context_service import (
    parse_previous_meetings,
    parse_recent_form,
    parse_venue_context,
    parse_whoscored_match_context,
)


def sample_raw():
    return {
        "match_header": {
            "whoscored_match_id": "1953900",
            "home_team_name": "England",
            "away_team_name": "Croatia",
            "match_date_text": "Wed, 17-Jun-26",
            "kickoff_time": "21:00",
        },
        "recent_form": {
            "home": [
                {"date": "2026-06-01", "competition": "Qualifier", "opponent_name": "Serbia", "venue_side": "home", "team_score": 2, "opponent_score": 0},
                {"date": "bad-date", "competition": "Friendly", "opponent_name": "USA", "venue_side": "away", "team_score": None, "opponent_score": None},
            ],
            "away": [
                {"date": "2026-06-02", "competition": "Qualifier", "opponent_name": "France", "venue_side": "neutral", "team_score": 1, "opponent_score": 1},
            ],
        },
        "previous_meetings": [
            {"date": "2024-10-10", "competition": "Nations League", "home_team_name": "Croatia", "away_team_name": "England", "home_score": 1, "away_score": 1},
            {"date": "unknown", "competition": "Friendly", "home_team_name": "England", "away_team_name": "Croatia", "home_score": None, "away_score": None},
        ],
        "venue": {"venue_name": "Wembley Stadium", "city": "London", "country": "England", "home_country": "England", "away_country": "Croatia"},
    }


def context():
    return {
        "match_id": "10",
        "home": {"canonical_team_id": 1, "provider_team_id": "hws", "team_name": "England", "country": "England"},
        "away": {"canonical_team_id": 2, "provider_team_id": "aws", "team_name": "Croatia", "country": "Croatia"},
    }


def test_parse_last_5_home_and_away_form():
    parsed = parse_whoscored_match_context(sample_raw())
    rows = parse_recent_form(parsed, context())

    assert len([row for row in rows if row["context_side"] == "home"]) == 2
    assert len([row for row in rows if row["context_side"] == "away"]) == 1
    assert rows[0]["result"] == "W"


def test_parse_previous_meetings_last_6_and_unknown_date_null():
    rows = parse_previous_meetings(sample_raw(), context())

    assert len(rows) == 2
    assert rows[0]["home_team_name"] == "Croatia"
    assert rows[1]["meeting_date"] is None


def test_parse_venue_context_and_missing_venue_does_not_fail():
    venue = parse_venue_context(sample_raw(), context())
    missing = parse_venue_context({}, context())

    assert venue["venue_name"] == "Wembley Stadium"
    assert venue["is_neutral"] is False
    assert missing["venue_name"] is None
