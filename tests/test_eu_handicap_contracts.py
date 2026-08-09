"""Regression contracts for executable European Handicap selections."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.core.eu_quote import resolve_eu_quote
from backend.models.database import Base, Match, MatchOdds, Prediction
from backend.services.eu_forward_evaluation_service import (
    capture_closing_snapshot,
    capture_entry_snapshot,
    settle_finished_evaluations,
)
from backend.services.market_service import _python_select_markets
from backend.services.odds_service import detect_value_bets


def _run(poisson_data, odds):
    return _python_select_markets(
        poisson_data=poisson_data,
        market_odds=odds,
        h2h=[],
        turn1_verdict="",
        home_team="Home",
        away_team="Away",
        match_league="Premier League",
        n_home_matches=30,
        n_away_matches=30,
    )


def _base(*, p1x2, eu_table):
    return {
        "p1x2": p1x2,
        "p_btts": {"yes": 50.0},
        "ou_table": {"1.5": 70.0, "2.5": 45.0, "3.5": 22.0},
        "at_table": {},
        "ah_table": {},
        "eu_table": eu_table,
        "lambda_home": 1.2,
        "lambda_away": 2.2,
        "expected_margin": -1.0,
        "top_scores": [{"score": "0-2", "prob_pct": 12.0}],
        "p_1_1_pct": 8.0,
    }


def test_away_minus_two_is_selectable_with_its_exact_half_line_quote():
    poisson = _base(
        p1x2={"home": 1.0, "draw": 5.0, "away": 94.0},
        eu_table={"+0.0": 5.0, "+1.0": 6.0, "+1.5": 20.0, "+2.5": 40.0, "-1.0": 1.0, "-2.0": 1.0},
    )
    odds = {
        "double_chance": {"1X": 10.0, "X2": 1.10, "12": 1.50},
        "spreads_lines": [
            {"line": 1.5, "home": 4.0, "away": 1.333, "implied_home": 0.25, "implied_away": 0.75},
            {"line": 2.5, "home": 1.4, "away": 3.333, "implied_home": 0.70, "implied_away": 0.30},
        ],
    }

    result = _run(poisson, odds)["eu_handicap"]

    assert result["side"] == "Away"
    assert result["line"] == "-2"
    assert result["model_pct"] == 60.0
    assert result["execution_status"] == "EXECUTABLE"
    assert result["entry_odds"] == 3.333


def test_interpolated_negative_line_is_analysis_only_not_an_actionable_edge():
    quote = resolve_eu_quote(
        "Home", 1,
        {"spreads_lines": [
            {"line": -1.75, "home": 2.20, "away": 1.70, "implied_home": 0.436, "implied_away": 0.564},
            {"line": -1.25, "home": 1.80, "away": 2.05, "implied_home": 0.532, "implied_away": 0.468},
        ]},
    )
    assert quote["executable"] is False
    assert quote["status"] == "ANALYSIS_INTERPOLATED"
    assert quote["analysis_implied_prob"] == 0.484

    poisson = _base(
        p1x2={"home": 90.0, "draw": 5.0, "away": 5.0},
        eu_table={"+1.0": 95.0, "+0.0": 90.0, "-1.0": 70.0, "-2.0": 30.0, "+1.5": 95.0, "+2.5": 98.0},
    )
    result = _run(poisson, {"spreads_lines": [
        {"line": -1.75, "home": 2.20, "away": 1.70, "implied_home": 0.436, "implied_away": 0.564},
        {"line": -1.25, "home": 1.80, "away": 2.05, "implied_home": 0.532, "implied_away": 0.468},
    ]})["eu_handicap"]

    assert result["line"] == "-1"
    assert result["execution_status"] == "ANALYSIS_INTERPOLATED"
    assert result["edge"] is None
    assert result["gated"] is True


def test_exact_ah_equivalent_enforces_min_odds_for_eu_negative_line():
    poisson = _base(
        p1x2={"home": 98.0, "draw": 1.0, "away": 1.0},
        eu_table={"+1.0": 99.0, "+0.0": 98.0, "-1.0": 95.0, "-2.0": 30.0, "+1.5": 99.0, "+2.5": 99.0},
    )
    result = _run(poisson, {"spreads_lines": [
        {"line": -1.5, "home": 1.10, "away": 9.0, "implied_home": 0.90, "implied_away": 0.10},
        {"line": -2.5, "home": 4.0, "away": 1.25, "implied_home": 0.25, "implied_away": 0.75},
    ]})["eu_handicap"]

    assert result["line"] == "-1"
    assert result["execution_status"] == "EXECUTABLE"
    assert result["entry_odds"] == 1.10
    assert result["gated"] is True
    assert "MinOdds" in result["gate_reason"]


def test_eu_forward_evaluation_records_exact_entry_close_and_settlement():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    now = datetime(2026, 8, 9, 10, 0, 0)
    match = Match(
        home_team="Home", away_team="Away", league="Premier League",
        match_date=now + timedelta(minutes=10), status="scheduled",
    )
    session.add(match)
    session.commit()
    session.add(Prediction(
        match_id=match.id, prediction_type="eu_handicap", prediction_value="Home -1",
    ))
    session.commit()
    result = {"eu_handicap": {
        "side": "Home", "line": "-1", "model_pct": 62.0, "edge": 8.0,
        "confidence": 0.62, "gated": False,
    }}
    odds = {"spreads_lines": [
        {"line": -1.5, "home": 2.00, "away": 1.90, "implied_home": 0.50, "implied_away": 0.50},
    ]}

    entry = capture_entry_snapshot(session, match=match, result=result, market_odds=odds, captured_at=now)
    assert entry.entry_status == "VALID"
    assert entry.contract_market == "asian_handicap"
    assert entry.contract_line == -1.5
    assert entry.entry_odds == 2.00

    close = capture_closing_snapshot(session, match=match, closing_odds=odds, captured_at=now)
    assert close["valid"] == 1
    match.status, match.home_score, match.away_score = "finished", 2, 0
    session.commit()
    assert settle_finished_evaluations(session) == {"settled": 1}
    session.refresh(entry)
    assert entry.settlement_result == "WIN"
    assert entry.profit_units == 1.0


def test_value_bet_clears_stale_eu_edge_when_only_interpolation_exists():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    match = Match(home_team="Home", away_team="Away", league="Premier League")
    session.add(match)
    session.commit()
    prediction = Prediction(
        match_id=match.id,
        prediction_type="eu_handicap",
        prediction_value="Home -1",
        confidence=0.70,
        reasoning="EU line -1 model=70.0% vs implied=48.4%[interpolated] → edge=+21.6%",
        is_value_bet=True,
        market_implied_prob=0.484,
        value_bet_edge=0.216,
    )
    session.add(prediction)
    session.add_all([
        MatchOdds(match_id=match.id, source="test", bookmaker="1xBet", market="spreads",
                  handicap_line=-1.75, home_odds=2.20, away_odds=1.70),
        MatchOdds(match_id=match.id, source="test", bookmaker="1xBet", market="spreads",
                  handicap_line=-1.25, home_odds=1.80, away_odds=2.05),
    ])
    session.commit()

    assert detect_value_bets(match.id, session) == []
    session.refresh(prediction)
    assert prediction.is_value_bet is False
    assert prediction.market_implied_prob is None
    assert prediction.value_bet_edge is None
