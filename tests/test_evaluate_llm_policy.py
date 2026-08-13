from datetime import datetime

from backend.tools.evaluate_llm_policy import _brier_1x2, _log_loss_1x2, _outcome, _pnl
from pathlib import Path


class _Match:
    status = "finished"
    home_score = 2
    away_score = 1


def test_outcome_and_exact_quote_pnl():
    assert _outcome(_Match()) == "Home"
    assert _pnl({"prediction": "Home", "entry_odds": 2.5}, "Home") == 1.5
    assert _pnl({"prediction": "Away", "entry_odds": 2.5}, "Home") == -1.0
    assert _pnl({"prediction": "Home", "entry_odds": None}, "Home") is None


def test_unfinished_match_is_not_settled():
    match = _Match()
    match.status = "scheduled"
    assert _outcome(match) is None


def test_probability_metrics_require_a_valid_complete_distribution():
    decision = {
        "home_prob": 0.50, "draw_prob": 0.30, "away_prob": 0.20,
        "prediction": "Home", "confidence": 0.60,
    }
    assert _brier_1x2(decision, "Home") == (0.5**2 + 0.3**2 + 0.2**2) / 3
    assert _log_loss_1x2(decision, "Home") > 0
    assert _brier_1x2({"home_prob": 0.5}, "Home") is None


def test_evaluator_never_scores_risk_adjusted_confidence_as_probability():
    source = Path("backend/tools/evaluate_llm_policy.py").read_text()
    assert "confidence_brier" not in source
    assert "confidence_ece" not in source
