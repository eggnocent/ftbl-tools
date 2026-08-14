"""Mathematical invariants for the production O/U settlement path.

These tests deliberately start with the production score distribution and do
not exercise any LLM, quote interpolation, or confidence heuristic.  They
protect the invariant that executable O/U economics are derived from the
canonical total-goals distribution and the five-state Asian settlement model.
"""

from __future__ import annotations

from math import exp, factorial, isfinite

import pytest

from backend.core.bet_candidate import ou_settlement_probabilities, settlement_economics
from backend.core.math.ensemble import _compute_ensemble_markets


STANDARD_LINES = (1.5, 2.0, 2.25, 2.5, 2.75, 3.0, 3.25, 3.5, 4.0)


def _totals(lambda_home: float, lambda_away: float) -> dict[int, float]:
    return {
        int(total): float(probability)
        for total, probability in _compute_ensemble_markets(
            lambda_home, lambda_away
        )["total_distribution"].items()
    }


@pytest.mark.parametrize("lambda_home,lambda_away", [
    (0.0, 0.0), (0.2, 0.2), (1.4, 1.1), (2.5, 0.5), (4.0, 4.0),
])
def test_production_total_distribution_and_standard_settlements_are_finite(lambda_home, lambda_away):
    totals = _totals(lambda_home, lambda_away)
    assert all(isfinite(probability) and probability >= 0.0 for probability in totals.values())
    assert sum(totals.values()) == pytest.approx(1.0, abs=1.5e-7)

    for line in STANDARD_LINES:
        for direction in ("Over", "Under"):
            states = ou_settlement_probabilities(totals, direction, line)
            assert sum(states.values()) == pytest.approx(1.0, abs=1e-7)
            assert all(0.0 <= probability <= 1.0 for probability in states.values())

            economics = settlement_economics(
                market="over_under",
                selection=f"{direction} {line:g}",
                line=line,
                odds=2.0,
                distribution=totals,
            )
            fair = economics["python_fair_odds"]
            # A deterministic winner has fair decimal odds exactly 1.0.  That
            # is mathematically valid but not an executable bookmaker quote,
            # which the production contract correctly rejects.
            if fair is not None and fair > 1.0:
                at_fair = settlement_economics(
                    market="over_under",
                    selection=f"{direction} {line:g}",
                    line=line,
                    odds=fair,
                    distribution=totals,
                )
                assert at_fair["python_expected_return"] == pytest.approx(0.0, abs=2e-8)


def test_no_dixon_coles_no_nb_total_distribution_matches_poisson_sum(monkeypatch):
    """With rho=0 and no variance, H+A must be Poisson(lambda_H+lambda_A)."""
    import backend.core.math.dc_fit as dc_fit

    monkeypatch.setattr(dc_fit, "load_dc_rho", lambda: (0.0, 0.0))
    lambda_home, lambda_away = 1.4, 1.1
    totals = _totals(lambda_home, lambda_away)
    total_lambda = lambda_home + lambda_away

    for goals, probability in totals.items():
        expected = exp(-total_lambda) * total_lambda ** goals / factorial(goals)
        assert probability == pytest.approx(expected, abs=1.1e-8)


def test_total_line_full_win_probabilities_are_monotonic():
    totals = _totals(1.4, 1.1)
    over = [ou_settlement_probabilities(totals, "Over", line)["win"] for line in STANDARD_LINES]
    under = [ou_settlement_probabilities(totals, "Under", line)["win"] for line in STANDARD_LINES]

    assert all(left >= right - 1e-12 for left, right in zip(over, over[1:]))
    assert all(left <= right + 1e-12 for left, right in zip(under, under[1:]))


def test_integer_and_quarter_totals_have_hand_checked_outcomes():
    all_at_two = {2: 1.0}

    assert ou_settlement_probabilities(all_at_two, "Over", 2.0) == {
        "win": 0.0, "half_win": 0.0, "push": 1.0, "half_loss": 0.0, "loss": 0.0,
    }
    assert ou_settlement_probabilities(all_at_two, "Under", 2.0) == {
        "win": 0.0, "half_win": 0.0, "push": 1.0, "half_loss": 0.0, "loss": 0.0,
    }
    assert ou_settlement_probabilities(all_at_two, "Over", 2.25) == {
        "win": 0.0, "half_win": 0.0, "push": 0.0, "half_loss": 1.0, "loss": 0.0,
    }
    assert ou_settlement_probabilities(all_at_two, "Under", 2.25) == {
        "win": 0.0, "half_win": 1.0, "push": 0.0, "half_loss": 0.0, "loss": 0.0,
    }
