from __future__ import annotations

from unittest.mock import MagicMock


def _db_with_match(match_id: int = 15796):
    match = MagicMock()
    match.id = match_id
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = match
    return db


def _summary(snapshot_at: str | None = "2026-06-20T10:00:00"):
    return {
        "latest_snapshot_at": snapshot_at,
        "markets_available": ["1X2", "OVER_UNDER", "BTTS", "AH", "DC"],
    }


def test_fresh_odds_refresh_endpoint_skips_without_calling_scraper(monkeypatch):
    from backend.api import routes

    db = _db_with_match(15796)
    readiness = {
        "ready_for_market_selection": True,
        "ready_for_value_bet": True,
        "reason_codes": ["DRY_RUN"],
        "required_action_codes": [],
        "required_actions": [],
    }
    fetch_mock = MagicMock(return_value=31)
    monkeypatch.setattr(routes, "_build_match_prediction_readiness", lambda db, match_id: readiness)
    monkeypatch.setattr(routes, "fetch_and_save_odds", fetch_mock)
    monkeypatch.setattr(routes, "build_1xbet_odds_summary", lambda db, match_id: _summary())

    response = routes.refresh_match_1xbet_odds(15796, db=db)

    assert response["status"] == "SKIPPED"
    assert response["reason"] == "ODDS_REFRESH_NOT_REQUIRED"
    assert response["bookmaker"] == "1xBet"
    assert response["rows_inserted"] == 0
    fetch_mock.assert_not_called()


def test_stale_odds_refresh_endpoint_calls_1xbet_scraper(monkeypatch):
    from backend.api import routes

    db = _db_with_match(15789)
    readiness_values = [
        {
            "ready_for_market_selection": False,
            "ready_for_value_bet": False,
            "reason_codes": ["ODDS_1XBET_STALE", "DRY_RUN"],
            "required_action_codes": ["REFRESH_1XBET_ODDS"],
            "required_actions": [{"code": "REFRESH_1XBET_ODDS"}],
        },
        {
            "ready_for_market_selection": True,
            "ready_for_value_bet": True,
            "reason_codes": ["DRY_RUN"],
            "required_action_codes": [],
            "required_actions": [],
        },
    ]
    fetch_mock = MagicMock(return_value=12)
    monkeypatch.setattr(routes, "_build_match_prediction_readiness", lambda db, match_id: readiness_values.pop(0))
    monkeypatch.setattr(routes, "fetch_and_save_odds", fetch_mock)
    monkeypatch.setattr(routes, "build_1xbet_odds_summary", lambda db, match_id: _summary())

    response = routes.refresh_match_1xbet_odds(15789, db=db)

    assert response["status"] == "SUCCESS"
    assert response["bookmaker"] == "1xBet"
    assert response["rows_inserted"] == 12
    assert "1X2" in response["markets"]
    assert response["prediction_readiness"]["required_action_codes"] == []
    fetch_mock.assert_called_once_with(15789, db)


def test_missing_odds_refresh_endpoint_calls_scraper_and_fails_honestly(monkeypatch):
    from backend.api import routes

    db = _db_with_match(15786)
    readiness = {
        "ready_for_market_selection": False,
        "ready_for_value_bet": False,
        "reason_codes": ["ODDS_1XBET_MISSING", "DRY_RUN"],
        "required_action_codes": ["REFRESH_1XBET_ODDS"],
        "required_actions": [{"code": "REFRESH_1XBET_ODDS"}],
    }
    fetch_mock = MagicMock(return_value=0)
    monkeypatch.setattr(routes, "_build_match_prediction_readiness", lambda db, match_id: readiness)
    monkeypatch.setattr(routes, "fetch_and_save_odds", fetch_mock)
    monkeypatch.setattr(routes, "build_1xbet_odds_summary", lambda db, match_id: _summary(None))

    response = routes.refresh_match_1xbet_odds(15786, db=db)

    assert response["status"] == "FAILED"
    assert response["reason"] == "ODDS_NOT_FOUND"
    assert response["bookmaker"] == "1xBet"
    assert response["rows_inserted"] == 0
    assert response["prediction_readiness"]["required_action_codes"] == ["REFRESH_1XBET_ODDS"]
    fetch_mock.assert_called_once_with(15786, db)


def test_refresh_endpoint_does_not_generate_or_persist_predictions(monkeypatch):
    from backend.api import routes

    db = _db_with_match(15787)
    readiness = {
        "reason_codes": ["ODDS_1XBET_MISSING", "DRY_RUN"],
        "required_action_codes": ["REFRESH_1XBET_ODDS"],
        "required_actions": [{"code": "REFRESH_1XBET_ODDS"}],
    }
    prediction_service = MagicMock()
    detect_value_bets = MagicMock()
    monkeypatch.setattr(routes, "_build_match_prediction_readiness", lambda db, match_id: readiness)
    monkeypatch.setattr(routes, "fetch_and_save_odds", lambda match_id, db: 0)
    monkeypatch.setattr(routes, "build_1xbet_odds_summary", lambda db, match_id: _summary(None))
    monkeypatch.setattr(routes, "PredictionService", prediction_service)
    monkeypatch.setattr(routes, "detect_value_bets", detect_value_bets)

    response = routes.refresh_match_1xbet_odds(15787, db=db)

    assert response["status"] == "FAILED"
    prediction_service.assert_not_called()
    detect_value_bets.assert_not_called()
