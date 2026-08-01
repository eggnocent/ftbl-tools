from __future__ import annotations

from unittest.mock import MagicMock

from backend.services.prediction_readiness_service import (
    apply_prediction_readiness_gate,
    build_prediction_readiness,
)


def _audit(*, warnings=None, odds_status="AVAILABLE", result="WARN"):
    return {
        "graph_audit_result": result,
        "warnings": list(warnings or []),
        "ready_for_prediction_data_layer": result != "FAIL",
        "details": {"odds": {"status": odds_status}},
    }


def _fresh_odds():
    return {
        "h2h": {"implied_home": 0.5, "implied_draw": 0.25, "implied_away": 0.25},
        "spreads": {"implied_home": 0.5, "implied_away": 0.5},
        "totals": {"implied_over": 0.5, "implied_under": 0.5},
        "btts": {"implied_yes": 0.5, "implied_no": 0.5},
        "double_chance": {"1X": 1.2, "X2": 1.6, "12": 1.1},
    }


def _model_result():
    return {
        "poisson_probs": {"home": 0.5, "draw": 0.25, "away": 0.25},
        "1x2": {"prediction": "Home"},
        "asian_handicap": {"side": "Home", "line": "-0.5"},
        "over_under": {"prediction": "Over", "line": "2.5"},
        "btts": {"prediction": "Yes"},
        "double_chance": {"prediction": "1X"},
    }


def test_odds_missing_requires_1xbet_refresh_action():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(warnings=["ODDS_1XBET_MISSING"], odds_status="NOT_AVAILABLE"),
        market_odds=None,
        model_result=_model_result(),
    )

    assert "REFRESH_1XBET_ODDS" in readiness["required_action_codes"]
    assert readiness["required_actions"][0]["code"] == "REFRESH_1XBET_ODDS"
    assert readiness["required_actions"][0]["endpoint"] == "POST /api/scrape/match/{match_id}/odds"


def test_odds_stale_requires_1xbet_refresh_action():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(warnings=["ODDS_1XBET_STALE"], odds_status="STALE"),
        market_odds=_fresh_odds(),
        model_result=_model_result(),
    )

    assert readiness["ready_for_market_selection"] is False
    assert readiness["required_action_codes"] == ["REFRESH_1XBET_ODDS"]


def test_invalid_odds_requires_1xbet_refresh_action():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(odds_status="INVALID"),
        market_odds=_fresh_odds(),
        model_result=_model_result(),
    )

    assert readiness["ready_for_market_selection"] is False
    assert readiness["required_action_codes"] == ["REFRESH_1XBET_ODDS"]


def test_dry_run_does_not_create_blocking_action():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(),
        market_odds=_fresh_odds(),
        model_result=_model_result(),
        persist_requested=False,
    )

    assert "DRY_RUN" in readiness["reason_codes"]
    assert readiness["required_action_codes"] == []
    assert readiness["required_actions"] == []


def test_player_shadow_only_does_not_create_refresh_action():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(warnings=["PLAYER_FEATURE_SHADOW_ONLY"]),
        market_odds=_fresh_odds(),
        model_result=_model_result(),
    )

    assert "REFRESH_1XBET_ODDS" not in readiness["required_action_codes"]


def test_market_false_with_missing_odds_clears_best_bet():
    result = {**_model_result(), "best_bet": {"market": "over_under", "selection": "Over 2.5"}}
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(warnings=["ODDS_1XBET_MISSING"], odds_status="NOT_AVAILABLE"),
        market_odds=None,
        model_result=result,
    )

    apply_prediction_readiness_gate(result, readiness)

    assert readiness["ready_for_market_selection"] is False
    assert result["best_bet"] is None
    assert result["best_bet_suppressed"] == {
        "candidate": {"market": "over_under", "selection": "Over 2.5"},
        "blocking_reason_codes": ["ODDS_1XBET_MISSING"],
    }
    assert result["market_selection_note"]


def test_after_mocked_odds_refresh_success_market_readiness_true():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(),
        market_odds=_fresh_odds(),
        model_result=_model_result(),
    )

    assert readiness["ready_for_probability_model"] is True
    assert readiness["ready_for_market_selection"] is True
    assert readiness["ready_for_value_bet"] is True
    assert readiness["required_action_codes"] == []


def test_refresh_match_1xbet_odds_endpoint_success(monkeypatch):
    from backend.api import routes

    match = MagicMock()
    match.id = 15789
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = match
    monkeypatch.setattr(
        routes,
        "_build_match_prediction_readiness",
        lambda db, match_id: {"required_action_codes": ["REFRESH_1XBET_ODDS"]},
    )
    monkeypatch.setattr(routes, "fetch_and_save_odds", lambda match_id, db: 31)
    monkeypatch.setattr(routes, "build_1xbet_odds_summary", lambda db, match_id: {
        "latest_snapshot_at": "2026-06-20T10:00:00",
        "markets_available": ["1X2", "OVER_UNDER", "BTTS", "AH", "DC"],
    })

    response = routes.refresh_match_1xbet_odds(15789, db=db)

    assert response["status"] == "SUCCESS"
    assert response["bookmaker"] == "1xBet"
    assert response["rows_inserted"] == 31
    assert response["markets"] == ["1X2", "OVER_UNDER", "BTTS", "AH", "DC"]


def test_refresh_match_1xbet_odds_endpoint_skips_when_refresh_not_required(monkeypatch):
    from backend.api import routes

    match = MagicMock()
    match.id = 15796
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = match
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
    monkeypatch.setattr(routes, "build_1xbet_odds_summary", lambda db, match_id: {
        "latest_snapshot_at": "2026-06-19T23:56:37.829385",
        "markets_available": ["1X2", "OVER_UNDER", "BTTS", "AH", "DC"],
    })

    response = routes.refresh_match_1xbet_odds(15796, db=db)

    assert response["status"] == "SKIPPED"
    assert response["reason"] == "ODDS_REFRESH_NOT_REQUIRED"
    assert response["rows_inserted"] == 0
    assert response["prediction_readiness"] == readiness
    fetch_mock.assert_not_called()
