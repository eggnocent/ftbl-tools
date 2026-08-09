import pytest

from backend.core.best_bet_forward_metrics import promotion_gate, summarize


def test_summary_uses_flat_stake_profit_and_exposure():
    summary = summarize([
        {"profit_units": 0.9, "active_odds": 2.0, "clv": 0.03, "brier": 0.2},
        {"profit_units": -1.0, "active_odds": 2.1, "clv": -0.01, "brier": 0.3},
    ])
    assert summary.settled_picks == 2
    assert summary.coverage == 1.0
    assert summary.roi == pytest.approx(-0.05)
    assert summary.execution_rate == 1.0


def test_promotion_is_blocked_until_dual_evidence_exists():
    legacy = summarize([{"profit_units": 0.1, "active_odds": 2.0, "clv": 0.01, "brier": 0.2}] * 1000)
    robust = summarize([{"profit_units": 0.2, "active_odds": 2.0, "clv": 0.02, "brier": 0.2}] * 100)
    decision = promotion_gate(robust, legacy)
    assert not decision.eligible
    assert "INSUFFICIENT_FORWARD_MATCHES" in decision.reasons
