from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.scraper.sofascore_fixtures import _parse_event


def _event(home_score, away_score):
    return {
        "id": 123,
        "startTimestamp": 1780000000,
        "status": {"type": "finished"},
        "homeTeam": {"name": "Home"},
        "awayTeam": {"name": "Away"},
        "homeScore": home_score,
        "awayScore": away_score,
        "season": {"name": "2026"},
    }


def test_explicit_normaltime_score_is_retained_for_regulation_evaluation():
    parsed = _parse_event(
        _event(
            {"current": 4, "normaltime": 1, "penalties": 3},
            {"current": 3, "normaltime": 1, "penalties": 2},
        ),
        "Copa do Brasil",
        "123",
    )
    context = parsed["competition_context"]
    assert (context["regulation_home_score"], context["regulation_away_score"]) == (1, 1)
    assert context["result_period_status"] == "PENALTIES"


def test_current_score_without_normaltime_is_never_assumed_to_be_regulation():
    parsed = _parse_event(
        _event({"current": 2}, {"current": 1}),
        "Copa do Brasil",
        "123",
    )
    context = parsed["competition_context"]
    assert context["regulation_home_score"] is None
    assert context["regulation_away_score"] is None
    assert context["result_period_status"] == "UNKNOWN"
