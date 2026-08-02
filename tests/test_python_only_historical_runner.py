from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, BacktestRun, BacktestRunMatch, Match
from backend.tools.recalculate_python_only_historical import _metrics_summary, _prior_ended_before_kickoff


def test_historical_backtest_storage_is_separate_from_production_predictions():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    run = BacktestRun(
        id="bt-test", contract_version="python_only_pit_safe_historical_v1",
        mode="python_only_pit_safe", seasons_json=["2025"], config_hash="x" * 64,
    )
    match = Match(id=1, home_team="A", away_team="B", league="Demo", season="2025", status="finished")
    db.add_all([run, match])
    db.commit()
    db.add(BacktestRunMatch(
        run_id=run.id, match_id=match.id, status="SKIPPED", reason_code="PIT_INPUT_UNAVAILABLE",
        season="2025", league="Demo", prediction_mode="python_only",
    ))
    db.commit()
    assert db.query(BacktestRunMatch).count() == 1
    # The run has no relationship to the production Prediction table.
    assert db.query(Match).one().predictions == []


def test_replay_refuses_prior_season_that_ends_after_actual_kickoff():
    invalid = Match(
        id=1, home_team="A", away_team="B", league="Demo", season="2026",
        match_date=datetime(2025, 4, 1), status="finished",
    )
    valid = Match(
        id=2, home_team="A", away_team="B", league="Demo", season="2026",
        match_date=datetime(2026, 4, 1), status="finished",
    )
    assert not _prior_ended_before_kickoff(invalid)
    assert _prior_ended_before_kickoff(valid)


def test_backtest_metrics_score_persisted_poisson_probabilities_by_league():
    record = BacktestRunMatch(
        run_id="bt-test", match_id=1, status="PROCESSED", season="2025", league="Demo",
        prediction_mode="python_only", actual_home_score=2, actual_away_score=1,
        result_json={
            "poisson_probs": {
                "p1x2": {"home": 60.0, "draw": 25.0, "away": 15.0},
                "ou_table": {"2.5": 55.0},
                "p_btts": {"yes": 58.0},
            },
            "1x2": {"prediction": "Home"},
            "over_under": {"prediction": "Over"},
            "btts": {"prediction": "Yes"},
        },
    )
    summary = _metrics_summary([record])
    assert summary["probability_source"] == "persisted_poisson_ensemble_pre_market_caps"
    assert summary["overall"]["1x2"]["n"] == 1
    assert summary["overall"]["1x2"]["hit_rate"] == 1.0
    assert summary["overall"]["over_under_2_5"]["calibration_bias"] == -0.45
    assert summary["by_league"]["Demo"]["btts"]["hit_rate"] == 1.0
