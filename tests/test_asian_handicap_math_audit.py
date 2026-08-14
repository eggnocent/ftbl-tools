"""Mathematical invariants for the production Asian Handicap contract.

These checks deliberately use the canonical margin surface and settlement
contract.  They protect the distinction between the heuristic which chooses a
line and the five-state mathematics which prices and settles that line.
"""

from __future__ import annotations

import math

import pytest

from backend.core.ah_settlement import HALF_LOSS, HALF_WIN, LOSS, PUSH, WIN
from backend.core.bet_candidate import settlement_economics
from backend.core.betting_economics import BettingContract, evaluate_contract
from backend.core.math.ensemble import _compute_ensemble_markets
from backend.core.prediction.ah_margin_surface import settlement_probabilities


GOLDEN_MARGIN = {-2: 0.10, -1: 0.15, 0: 0.25, 1: 0.30, 2: 0.20}
OUTCOMES = (WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS)


def _states(side: str, line: float, distribution=GOLDEN_MARGIN):
    return settlement_probabilities(distribution, side, line)


def _positive(states: dict[str, float]) -> float:
    """Full or half win only; pushes are refunds, not positive outcomes."""
    return states[WIN] + states[HALF_WIN]


@pytest.mark.parametrize(
    ("side", "line", "expected"),
    [
        ("Home", -0.25, {WIN: .50, HALF_WIN: 0, PUSH: 0, HALF_LOSS: .25, LOSS: .25}),
        ("Home", -0.50, {WIN: .50, HALF_WIN: 0, PUSH: 0, HALF_LOSS: 0, LOSS: .50}),
        ("Home", -0.75, {WIN: .20, HALF_WIN: .30, PUSH: 0, HALF_LOSS: 0, LOSS: .50}),
        ("Home", -1.00, {WIN: .20, HALF_WIN: 0, PUSH: .30, HALF_LOSS: 0, LOSS: .50}),
        ("Home", +0.25, {WIN: .50, HALF_WIN: .25, PUSH: 0, HALF_LOSS: 0, LOSS: .25}),
    ],
)
def test_hand_calculated_home_settlement_states(side, line, expected):
    states = _states(side, line)
    assert sum(states.values()) == pytest.approx(1.0)
    for outcome in OUTCOMES:
        assert states[outcome] == pytest.approx(expected[outcome])


@pytest.mark.parametrize("home_line", [-1.0, -0.75, -0.5, -0.25, 0.0, .25, .5, .75, 1.0])
def test_opposite_contracts_are_five_state_mirrors(home_line):
    """Home h and Away -h swap profit and loss, including half outcomes."""
    home = _states("Home", home_line)
    away = _states("Away", -home_line)
    assert home[WIN] == pytest.approx(away[LOSS])
    assert home[HALF_WIN] == pytest.approx(away[HALF_LOSS])
    assert home[PUSH] == pytest.approx(away[PUSH])
    assert home[HALF_LOSS] == pytest.approx(away[HALF_WIN])
    assert home[LOSS] == pytest.approx(away[WIN])


def test_ah_zero_and_half_lines_are_exact_1x2_equivalents():
    p_home = .50
    p_draw = .25
    p_away = .25

    home_zero = _states("Home", 0.0)
    away_zero = _states("Away", 0.0)
    assert (home_zero[WIN], home_zero[PUSH], home_zero[LOSS]) == pytest.approx((p_home, p_draw, p_away))
    assert (away_zero[WIN], away_zero[PUSH], away_zero[LOSS]) == pytest.approx((p_away, p_draw, p_home))

    assert _states("Home", -.5)[WIN] == pytest.approx(p_home)
    assert _states("Away", -.5)[WIN] == pytest.approx(p_away)
    assert _states("Home", +.5)[WIN] == pytest.approx(p_home + p_draw)
    assert _states("Away", +.5)[WIN] == pytest.approx(p_away + p_draw)


@pytest.mark.parametrize("side,line", [
    ("Home", -1.0), ("Home", -.75), ("Home", -.25), ("Home", .0),
    ("Home", .25), ("Home", .5), ("Away", -.75), ("Away", .25), ("Away", 1.0),
])
def test_fair_odds_zeroes_canonical_expected_return(side, line):
    provisional = settlement_economics(
        market="asian_handicap", selection=side, line=line, odds=2.0, distribution=GOLDEN_MARGIN,
    )
    fair = provisional["python_fair_odds"]
    assert fair is not None and math.isfinite(fair)
    at_fair = settlement_economics(
        market="asian_handicap", selection=side, line=line, odds=fair, distribution=GOLDEN_MARGIN,
    )
    assert at_fair["python_expected_return"] == pytest.approx(0.0, abs=2e-8)
    assert at_fair["python_price_edge"] == pytest.approx(0.0, abs=2e-8)


def test_quarter_line_ev_matches_hand_calculation():
    # A realizable Home -0.25 distribution: draw is half-loss and there is no
    # push state.  EV = .50 - .10*.5 - .40 = .05 at decimal 2.00.
    distribution = {-2: .25, -1: .15, 0: .10, 1: .10, 2: .40}
    economics = settlement_economics(
        market="asian_handicap", selection="Home", line=-.25, odds=2.0, distribution=distribution,
    )
    states = economics["settlement_probabilities"]
    assert states == {
        WIN: pytest.approx(.50), HALF_WIN: pytest.approx(0), PUSH: pytest.approx(0),
        HALF_LOSS: pytest.approx(.10), LOSS: pytest.approx(.40),
    }
    # The hand distribution above maps to Home -0.25 W=.50/HL=.10/L=.40,
    # hence its contract EV is .50 - .05 - .40 = .05.
    assert economics["python_expected_return"] == pytest.approx(.05)


def test_five_state_ev_formula_matches_hand_calculation():
    # Generic five-state contract required by the AH/O-U economics contract:
    # .40*(2-1) + .10*.5*(2-1) - .15*.5 - .25 = .125.
    contract = BettingContract(
        market="asian_handicap",
        selection="Home -0.25",
        contract_key="audit:ah:five-state",
        odds=2.0,
        probabilities=(.40, .10, .10, .15, .25),
        profit_by_outcome=(1.0, .5, 0.0, -.5, -1.0),
        quote_source="fixture",
        line=-.25,
    )
    score = evaluate_contract(contract, execution_cost_buffer=0.0, minimum_robust_ev=-1.0)
    assert score.expected_value == pytest.approx(.125)


def test_margin_distribution_from_production_score_matrix_has_mass_and_symmetry():
    symmetric = _compute_ensemble_markets(1.2, 1.2, n_matches=20)
    margins = {int(key): value for key, value in symmetric["margin_distribution"].items()}
    assert sum(margins.values()) == pytest.approx(1.0, abs=2e-8)
    for margin, probability in margins.items():
        assert probability >= 0.0
        assert probability == pytest.approx(margins.get(-margin, 0.0), abs=2e-8)


def test_cross_line_settlement_monotonicity():
    margins = _compute_ensemble_markets(1.4, 1.1, n_matches=20)["margin_distribution"]
    lines = [-1.0, -.5, 0.0, .5, 1.0]
    states = [_states("Home", line, margins) for line in lines]
    positive = [_positive(item) for item in states]
    losses = [item[LOSS] + item[HALF_LOSS] for item in states]
    assert positive == sorted(positive)
    assert losses == sorted(losses, reverse=True)
    for item in states:
        assert sum(item.values()) == pytest.approx(1.0, abs=2e-8)


def test_home_handicap_strength_is_monotonic_in_home_lambda():
    # This is a local mathematical property, not a statement about upstream
    # lambda calibration.  Fixed away lambda; Home contract strength increases.
    samples = []
    for lambda_home in (1.33, 1.40, 1.47):
        margins = _compute_ensemble_markets(lambda_home, 1.10, n_matches=20)["margin_distribution"]
        samples.append({line: _states("Home", line, margins) for line in (-.5, 0.0, .5)})
    for line in (-.5, 0.0, .5):
        assert [_positive(sample[line]) for sample in samples] == sorted(
            _positive(sample[line]) for sample in samples
        )


@pytest.mark.parametrize("lambda_home,lambda_away", [
    (0.0, 0.0), (.2, .2), (1.2, 1.2), (2.5, .5), (.5, 2.5), (4.0, 4.0),
])
def test_extreme_lambda_and_quarter_line_settlement_stays_finite(lambda_home, lambda_away):
    margins = _compute_ensemble_markets(lambda_home, lambda_away, n_matches=20)["margin_distribution"]
    for side in ("Home", "Away"):
        for line in [value / 4 for value in range(-8, 9)]:
            states = _states(side, line, margins)
            assert sum(states.values()) == pytest.approx(1.0, abs=2e-8)
            assert all(math.isfinite(value) and value >= 0.0 for value in states.values())
