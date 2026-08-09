from types import SimpleNamespace

from backend.services.best_bet_uncertainty_service import (
    FALLBACK_RADIUS,
    estimate_uncertainty,
)


def _row(*, profit: float, expected: float, payouts=(1.0, -1.0)):
    return SimpleNamespace(
        profit_units=profit,
        expected_value=expected,
        active_contract_key="btts:Yes:None",
        candidate_payload={
            "candidates": [{
                "contract_key": "btts:Yes:None",
                "settlement_contract": {"profit_by_outcome": list(payouts)},
            }]
        },
    )


def test_empty_evidence_uses_explicit_conservative_fallback():
    estimate = estimate_uncertainty([])
    assert estimate.radius == FALLBACK_RADIUS
    assert estimate.source == "STATIC_FALLBACK"
    assert estimate.sample_size == 0


def test_settled_error_becomes_l1_equivalent_radius():
    # payoff spread=2; absolute profit error=0.4 => L1 radius=0.4.
    estimate = estimate_uncertainty([_row(profit=0.5, expected=0.1)] * 30)
    assert estimate.radius == 0.4
    assert estimate.source == "SETTLED_ECONOMIC_Q90"
    assert estimate.sample_size == 30


def test_invalid_payload_does_not_pollute_uncertainty_estimate():
    invalid = SimpleNamespace(profit_units=1.0, expected_value=0.1, active_contract_key="x", candidate_payload={})
    estimate = estimate_uncertainty([invalid])
    assert estimate.source == "STATIC_FALLBACK"
