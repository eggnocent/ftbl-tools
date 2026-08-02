"""Regression coverage for production Over/Under decision invariants."""

from backend.core.math.ensemble import _compute_ensemble_markets
from backend.services.market_service import _python_select_markets
from backend.core.totals_quote import resolve_totals_quote


def test_high_scoring_h2h_without_gap_does_not_crash_selector():
    probabilities = _compute_ensemble_markets(1.0, 1.0)
    high_scoring_h2h = [
        {"home_score": 2, "away_score": 1}
        for _ in range(5)
    ]

    result = _python_select_markets(
        probabilities,
        None,
        high_scoring_h2h,
        "",
        "Home",
        "Away",
    )

    assert result["over_under"]["prediction"] == "Under"


def test_probability_engine_exposes_explicit_one_one_probability():
    probabilities = _compute_ensemble_markets(1.1, 1.1)

    assert probabilities["p_1_1_pct"] == 13.76


def test_cross_market_keeps_btts_yes_when_one_one_probability_is_material():
    probabilities = _compute_ensemble_markets(1.1, 1.1)
    probabilities["p_btts"] = {"yes": 60.0, "no": 40.0}

    result = _python_select_markets(
        probabilities,
        None,
        [],
        "",
        "Home",
        "Away",
    )

    assert result["btts"]["prediction"] == "Yes"


def test_totals_quote_requires_exact_line_for_execution():
    quote = resolve_totals_quote(
        3.5,
        "Under",
        {"line": 2.5, "implied_under": 0.50},
        [{"line": 2.5, "implied_under": 0.50}],
    )

    assert quote == {
        "implied_prob": None,
        "source": "missing",
        "executable": False,
    }


def test_interpolated_totals_quote_is_informational_only():
    quote = resolve_totals_quote(
        3.5,
        "Under",
        None,
        [
            {"line": 3.0, "implied_under": 0.65},
            {"line": 4.0, "implied_under": 0.85},
        ],
    )

    assert quote["implied_prob"] == 0.75
    assert quote["source"] == "interpolated"
    assert quote["executable"] is False


def test_exact_main_totals_quote_is_executable():
    quote = resolve_totals_quote(
        2.5,
        "Over",
        {"line": 2.5, "implied_over": 0.52},
        [],
    )

    assert quote["implied_prob"] == 0.52
    assert quote["source"] == "exact_main"
    assert quote["executable"] is True


def test_value_bet_detector_does_not_cross_line_for_totals_quote():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from backend.models.database import Base, Match, MatchOdds, Prediction
    from backend.services.odds_service import detect_value_bets

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Match(id=1, home_team="H", away_team="A", league="Test"))
    db.add(
        MatchOdds(
            match_id=1,
            source="test",
            bookmaker="Book",
            market="totals",
            home_odds=1.91,
            away_odds=1.91,
            over_under_line=2.5,
        )
    )
    db.add(
        Prediction(
            match_id=1,
            prediction_type="over_under",
            prediction_value="Under 3.5",
            confidence=0.70,
            reasoning="Under 3.5 model=80.0% vs implied=76.0%",
        )
    )
    db.commit()

    detect_value_bets(1, db)
    prediction = db.query(Prediction).one()

    assert prediction.is_value_bet is False
    assert prediction.market_implied_prob is None
    assert prediction.value_bet_edge == 0.0


def test_readiness_blocks_o_u_best_bet_without_exact_quote():
    from backend.services.prediction_readiness_service import build_prediction_readiness

    readiness = build_prediction_readiness(
        audit_snapshot={
            "graph_audit_result": "WARN",
            "warnings": [],
            "details": {"odds": {"status": "AVAILABLE"}},
        },
        market_odds={
            "totals": {"line": 2.5, "implied_over": 0.52, "implied_under": 0.48},
            "totals_lines": [
                {"line": 2.5, "implied_over": 0.52, "implied_under": 0.48},
            ],
        },
        model_result={
            "poisson_probs": {"home": 0.55, "draw": 0.25, "away": 0.20},
            "best_bet": {"market": "over_under", "selection": "Under 3.5"},
        },
        persist_requested=True,
    )

    assert readiness["ready_for_market_selection"] is False
    assert "MARKET_OU_LINE_MISSING" in readiness["blocking_reason_codes"]


def test_knockout_aggregate_does_not_force_over_against_model_probability():
    probabilities = _compute_ensemble_markets(
        0.9,
        0.9,
        is_cup=True,
        match_league="Conference League",
    )

    result = _python_select_markets(
        probabilities,
        None,
        [],
        "",
        "Home",
        "Away",
        cup_context={
            "first_leg": {},
            "aggregate": {
                "leader": "home",
                "home_agg_leg1": 1,
                "away_agg_leg1": 0,
            },
        },
        match_league="Conference League",
    )

    assert result["over_under"]["prediction"] == "Under"
    assert result["over_under"]["model_pct"] >= 50.0


def test_knockout_factor_is_selected_before_probability_calculation():
    from backend.core.math.knockout import knockout_lambda_factor

    assert knockout_lambda_factor("Champions League", "home") == 1.08
    assert knockout_lambda_factor("Europa League", "level") == 1.08
    assert knockout_lambda_factor("Conference League", "away") == 1.0


def test_smile_switch_controls_asian_total_lines(monkeypatch):
    import backend.core.config as config

    enabled = _compute_ensemble_markets(1.5, 1.2)
    monkeypatch.setattr(config, "SMILE_CORRECTION", False)
    disabled = _compute_ensemble_markets(1.5, 1.2)

    assert disabled["at_table"]["3.75"] < enabled["at_table"]["3.75"]


def test_whole_number_total_push_is_not_recorded_as_loss():
    from types import SimpleNamespace

    from backend.services.prediction_service import PredictionService

    service = object.__new__(PredictionService)
    match = SimpleNamespace(home_score=1, away_score=1)
    prediction = SimpleNamespace(
        prediction_type="over_under",
        prediction_value="Under 2.0",
    )

    assert service._evaluate_prediction(match, prediction) is None


def test_dc_guard_rejects_unreliable_team_sample():
    from backend.core.math.dc_ratings import guard_dc_lambdas

    guarded_home, guarded_away, meta = guard_dc_lambdas(
        1.5,
        1.2,
        13.054,
        1.156,
        4,
        4,
        0.5,
    )

    assert (guarded_home, guarded_away) == (1.5, 1.2)
    assert meta["reason"] == "MIN_APPS"


def test_dc_guard_clamps_extreme_rating_delta_before_blend():
    from backend.core.math.dc_ratings import guard_dc_lambdas

    guarded_home, guarded_away, meta = guard_dc_lambdas(
        1.5,
        1.2,
        13.054,
        1.156,
        12,
        12,
        0.5,
    )

    assert (guarded_home, guarded_away) == (2.25, 1.178)
    assert meta["ratio_clamped"] is True
