from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core.math.ensemble import _compute_ensemble_markets
from backend.models.database import Base, HeadToHead, Match, MatchOdds, Prediction
from backend.services.market_service import _python_select_markets
from backend.services.odds_service import detect_value_bets
from backend.services.ws_team_features_service import get_h2h_records, summarise_h2h_records


def test_h2h_pair_is_not_lost_outside_global_latest_500_window():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    old_date = datetime(2023, 5, 14)
    db.add(HeadToHead(home_team="Home", away_team="Away", match_date=old_date, home_score=3, away_score=1))
    for index in range(501):
        db.add(HeadToHead(
            home_team=f"OtherHome{index}", away_team=f"OtherAway{index}",
            match_date=old_date + timedelta(days=1000 + index), home_score=0, away_score=0,
        ))
    db.commit()

    rows = get_h2h_records("Home", "Away", db=db, n_last=5)
    summary = summarise_h2h_records(rows, "Home", "Away")

    assert len(rows) == 1
    assert summary["home_wins"] == 1
    assert summary["avg_goals"] == 4.0


def test_h2h_cutoff_excludes_future_and_undated_rows_in_historical_replay():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    cutoff = datetime(2025, 1, 1)
    db.add_all([
        HeadToHead(home_team="Home", away_team="Away", match_date=cutoff - timedelta(days=7), home_score=1, away_score=0),
        HeadToHead(home_team="Home", away_team="Away", match_date=cutoff + timedelta(days=7), home_score=4, away_score=0),
        HeadToHead(home_team="Home", away_team="Away", match_date=None, home_score=9, away_score=0),
    ])
    db.commit()

    rows = get_h2h_records("Home", "Away", db=db, n_last=5, cutoff_at=cutoff)

    assert [(row["home_score"], row["away_score"]) for row in rows] == [(1, 0)]


def test_ou_edge_gate_survives_platt_calibration():
    probabilities = _compute_ensemble_markets(1.60, 1.59)
    odds = {
        "totals": {"line": 2.5, "over": 1.59, "under": 2.70, "implied_over": 0.63, "implied_under": 0.37},
        "totals_lines": [{"line": 2.5, "over": 1.59, "under": 2.70, "implied_over": 0.63, "implied_under": 0.37}],
    }
    # `_OU_EDGE_FLOOR_CFG` dibaca saat import module dari env; isolate ke default 1.5
    # supaya test deterministik di environment mana pun (mis. `OU_EDGE_FLOOR=-999` di
    # .env menonaktifkan gate edge-floor, padahal test ini menguji gate tsb bertahan
    # melewati Platt).
    with patch("backend.services.market_service._OU_EDGE_FLOOR_CFG", 1.5), \
         patch("backend.core.eval.calibration.load_platt_coeffs", return_value={
             "over_under": {"a": 0.0, "b": 1.0},
         }):
        result = _python_select_markets(
            probabilities, odds, [], "Home advantage", "Home", "Away",
            turn1_1x2="Home", turn1_ou="Over", turn1_ou_conv="moderate",
            turn1_ah_side="Home", turn1_ah_conv="strong",
            home_xga_pm=0.96, away_xga_pm=1.64,
            n_home_matches=1, n_away_matches=1,
            match_league="Danish Superliga",
        )

    over_under = result["over_under"]
    assert over_under["gated"] is True
    assert over_under["raw_confidence"] == 0.52
    assert over_under["confidence"] == 0.52


def test_ah_fwb_skip_is_excluded_from_best_bet_pool():
    probabilities = _compute_ensemble_markets(1.597, 1.586)
    odds = {
        "h2h": {"implied_home": 0.7281, "implied_draw": 0.1702, "implied_away": 0.1017},
        "totals": {"line": 2.5, "implied_over": 0.615, "implied_under": 0.385},
        "totals_lines": [{"line": 2.5, "implied_over": 0.615, "implied_under": 0.385}],
        "spreads": {"line": -3.5, "implied_home": 0.1644, "implied_away": 0.8356},
        "spreads_lines": [
            {"line": -3.5, "implied_home": 0.1644, "implied_away": 0.8356},
            {"line": -3.0, "implied_home": 0.2344, "implied_away": 0.7656},
            {"line": -2.5, "implied_home": 0.3044, "implied_away": 0.6956},
            {"line": -2.0, "implied_home": 0.3995, "implied_away": 0.6005},
            {"line": -1.5, "implied_home": 0.4947, "implied_away": 0.5053},
            {"line": -1.0, "implied_home": 0.5948, "implied_away": 0.4052},
            {"line": 0.0, "implied_home": 0.7532, "implied_away": 0.2468},
        ],
        "double_chance": {"1X": 1.05, "X2": 3.25, "12": 1.135},
        "btts": {"implied_yes": 0.506, "implied_no": 0.494},
    }
    result = _python_select_markets(
        probabilities, odds, [], "Home advantage", "Home", "Away",
        turn1_1x2="Home", turn1_ou="Over", turn1_ou_conv="moderate",
        turn1_ah_side="Home", turn1_ah_conv="strong",
        home_xga_pm=0.96, away_xga_pm=1.64,
        n_home_matches=1, n_away_matches=1,
        match_league="Danish Superliga",
    )

    assert result["asian_handicap"]["gated"] is True
    assert result["best_bet"] is None


def test_gated_prediction_never_becomes_value_bet():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Match(id=1, home_team="Home", away_team="Away", league="Test"))
    db.add(MatchOdds(
        match_id=1, source="test", bookmaker="Book", market="h2h",
        home_odds=3.0, draw_odds=3.0, away_odds=3.0,
    ))
    prediction = Prediction(
        match_id=1, prediction_type="1x2", prediction_value="Home",
        confidence=0.70, is_gated=True, is_value_bet=True,
        reasoning="model=80.0% vs implied=33.3%",
    )
    db.add(prediction)
    db.commit()

    detected = detect_value_bets(1, db)
    db.refresh(prediction)

    assert detected == []
    assert prediction.is_value_bet is False
