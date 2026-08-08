from types import SimpleNamespace

from backend.tools.audit_ah_settlement import (
    audit_prediction_row,
    build_report,
    summarize_rows,
)


def _prediction(value, prediction_id=1, **kwargs):
    defaults = {
        "id": prediction_id,
        "match_id": 1,
        "prediction_value": value,
        "confidence": 0.62,
        "raw_confidence": 0.62,
        "is_gated": False,
        "odds_at_prediction": '{"spreads": {}}',
        "updated_at": None,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _match(home_score, away_score, **kwargs):
    defaults = {
        "id": 1,
        "status": "finished",
        "home_score": home_score,
        "away_score": away_score,
        "match_date": None,
        "league": "Test League",
        "home_team": "Home",
        "away_team": "Away",
        "best_bet": None,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def test_audit_row_preserves_all_granular_outcomes():
    cases = {
        ("Home -0.50", 2, 0): "win",
        ("Home -0.25", 1, 1): "half_loss",
        ("Home 0.00", 1, 1): "push",
        ("Home 0.25", 1, 1): "half_win",
        ("Home -0.50", 0, 1): "loss",
    }

    rows = [
        audit_prediction_row(_prediction(selection, prediction_id=index), _match(home, away))
        for index, ((selection, home, away), _) in enumerate(cases.items(), start=1)
    ]

    assert [row["settlement_outcome"] for row in rows] == list(cases.values())
    assert all(row["valid"] for row in rows)


def test_audit_reconciles_accuracy_log_and_score_snapshot():
    prediction = _prediction("Home 0.00")
    match = _match(1, 1)
    accuracy = SimpleNamespace(
        id=10,
        was_correct=True,
        checked_at=None,
        home_score_at_check=0,
        away_score_at_check=0,
    )

    row = audit_prediction_row(prediction, match, accuracy)

    assert row["settlement_outcome"] == "push"
    assert row["production_boolean"] is None
    assert row["snapshot_settlement_outcome"] == "push"
    assert row["score_snapshot_mismatch"] is True
    assert row["accuracy_verdict_mismatch"] is True
    assert row["accuracy_snapshot_verdict_mismatch"] is False


def test_summary_uses_stake_weighted_effective_rate():
    rows = [
        audit_prediction_row(_prediction("Home -0.25", prediction_id=1), _match(1, 1)),
        audit_prediction_row(_prediction("Home 0.25", prediction_id=2), _match(1, 1)),
        audit_prediction_row(_prediction("Home -0.50", prediction_id=3), _match(2, 0)),
    ]

    summary = summarize_rows(rows)

    assert summary["n"] == 3
    assert summary["outcomes"] == {
        "win": 1,
        "half_win": 1,
        "push": 0,
        "half_loss": 1,
        "loss": 0,
    }
    assert summary["risked_stake"] == 2.0
    assert summary["won_stake"] == 1.5
    assert summary["effective_rate"] == 0.75
    assert summary["mean_unit_settlement"] == 1 / 3


def test_report_keeps_full_population_and_best_bet_as_segment():
    rows = [
        audit_prediction_row(
            _prediction("Home -0.50", prediction_id=1),
            _match(2, 0, best_bet='{"market":"asian_handicap","selection":"Home -0.50"}'),
        ),
        audit_prediction_row(_prediction("Away +0.25", prediction_id=2), _match(1, 1)),
    ]

    report = build_report(rows, raw_count=2, min_sample=1)

    assert report["counts"]["valid_predictions"] == 2
    assert report["counts"]["best_bet_predictions"] == 1
    assert report["overall"]["n"] == 2
    assert report["by"]["best_bet"]["best_bet"]["n"] == 1
    assert report["by"]["best_bet"]["candidate"]["n"] == 1


def test_invalid_rows_are_reported_instead_of_silently_dropped():
    row = audit_prediction_row(_prediction("Home not-a-line"), _match(1, 0))

    report = build_report([row], raw_count=1)

    assert report["counts"]["invalid_predictions"] == 1
    assert report["counts"]["invalid_reasons"] == {"invalid_selection": 1}
