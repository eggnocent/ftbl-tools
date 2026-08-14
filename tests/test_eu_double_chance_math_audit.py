"""Cross-market mathematical invariants for Double Chance and EU handicap.

The product exposes EU as a supported Home/Away selection whose executable
price can be an exactly equivalent DC, 1X2, or AH-half-line contract.  These
tests intentionally distinguish that binary proxy contract from the complete
three-way European-Handicap partition, where the adjusted draw is its own
selection.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.core.ah_settlement import HALF_LOSS, HALF_WIN, LOSS, PUSH, WIN
from backend.core.betting_economics import BettingContract, evaluate_contract
from backend.core.eu_quote import resolve_eu_quote
from backend.core.prediction.ah_margin_surface import settlement_probabilities
from backend.services.market_service import _eu_push_trap_probability, _python_select_markets


MARGINS = {-2: 0.10, -1: 0.15, 0: 0.25, 1: 0.30, 2: 0.20}


def _hda(distribution: dict[int, float]) -> tuple[float, float, float]:
    return (
        sum(p for margin, p in distribution.items() if margin > 0),
        distribution.get(0, 0.0),
        sum(p for margin, p in distribution.items() if margin < 0),
    )


def _eu_three_way(
    distribution: dict[int, float], side: str, line: int
) -> tuple[float, float, float]:
    """Return selected-side win / adjusted draw / opposing-side win for EU."""
    orientation = 1 if side == "Home" else -1
    selected = drawn = opponent = 0.0
    for margin, probability in distribution.items():
        adjusted = orientation * margin + line
        if adjusted > 0:
            selected += probability
        elif adjusted < 0:
            opponent += probability
        else:
            drawn += probability
    return selected, drawn, opponent


def _binary_contract(*, market: str, selection: str, probability: float, odds: float) -> BettingContract:
    return BettingContract(
        market=market,
        selection=selection,
        contract_key=f"{market}:{selection}",
        odds=odds,
        probabilities=(probability, 1.0 - probability),
        profit_by_outcome=(odds - 1.0, -1.0),
        quote_source="exact_test_quote",
    )


def test_double_chance_is_exact_sum_of_canonical_hda_and_matches_ah_plus_half():
    home, draw, away = _hda(MARGINS)
    assert home + draw + away == pytest.approx(1.0, abs=1e-12)
    assert home + draw == pytest.approx(0.75, abs=1e-12)  # 1X
    assert draw + away == pytest.approx(0.50, abs=1e-12)  # X2
    assert home + away == pytest.approx(1.0 - draw, abs=1e-12)  # 12

    home_plus_half = settlement_probabilities(MARGINS, "Home", 0.5)
    away_plus_half = settlement_probabilities(MARGINS, "Away", 0.5)
    assert home_plus_half[WIN] == pytest.approx(home + draw, abs=1e-8)
    assert away_plus_half[WIN] == pytest.approx(away + draw, abs=1e-8)
    assert home_plus_half[PUSH] == away_plus_half[PUSH] == 0.0


@pytest.mark.parametrize("line", [-2, -1, 0, 1, 2])
@pytest.mark.parametrize("side", ["Home", "Away"])
def test_eu_integer_partition_exactly_matches_ah_win_push_loss(side: str, line: int):
    eu_win, eu_draw, eu_loss = _eu_three_way(MARGINS, side, line)
    ah = settlement_probabilities(MARGINS, side, float(line))
    assert eu_win + eu_draw + eu_loss == pytest.approx(1.0, abs=1e-12)
    assert ah[WIN] == pytest.approx(eu_win, abs=1e-8)
    assert ah[PUSH] == pytest.approx(eu_draw, abs=1e-8)
    assert ah[LOSS] == pytest.approx(eu_loss, abs=1e-8)
    assert ah[HALF_WIN] == ah[HALF_LOSS] == 0.0


def test_eu_zero_exactly_reconstructs_1x2_and_home_away_mirror():
    home, draw, away = _hda(MARGINS)
    assert _eu_three_way(MARGINS, "Home", 0) == pytest.approx((home, draw, away), abs=1e-12)
    assert _eu_three_way(MARGINS, "Away", 0) == pytest.approx((away, draw, home), abs=1e-12)

    for line in (-2, -1, 0, 1, 2):
        home_outcomes = _eu_three_way(MARGINS, "Home", line)
        away_outcomes = _eu_three_way(MARGINS, "Away", -line)
        assert home_outcomes == pytest.approx(tuple(reversed(away_outcomes)), abs=1e-12)


@pytest.mark.parametrize(
    ("margin", "expected"),
    [
        (0, {"dc_1x": True, "dc_x2": True, "dc_12": False, "eh_minus1_home": False, "eh_zero_draw": True, "eh_plus1_home": True}),
        (1, {"dc_1x": True, "dc_x2": False, "dc_12": True, "eh_minus1_draw": True, "eh_zero_home": True, "eh_plus1_home": True}),
        (-1, {"dc_1x": False, "dc_x2": True, "dc_12": True, "eh_minus1_away": True, "eh_zero_away": True, "eh_plus1_draw": True}),
        (2, {"dc_1x": True, "dc_x2": False, "dc_12": True, "eh_minus1_home": True, "eh_zero_home": True, "eh_plus1_home": True}),
        (-2, {"dc_1x": False, "dc_x2": True, "dc_12": True, "eh_minus1_away": True, "eh_zero_away": True, "eh_plus1_away": True}),
    ],
)
def test_extreme_margin_outcomes_are_hand_verifiable(margin: int, expected: dict[str, bool]):
    distribution = {margin: 1.0}
    home, draw, away = _hda(distribution)
    assert (home + draw == 1.0) is expected["dc_1x"]
    assert (away + draw == 1.0) is expected["dc_x2"]
    assert (home + away == 1.0) is expected["dc_12"]

    eu_minus = _eu_three_way(distribution, "Home", -1)
    eu_zero = _eu_three_way(distribution, "Home", 0)
    eu_plus = _eu_three_way(distribution, "Home", 1)
    for name, actual in {
        "eh_minus1_home": eu_minus[0] == 1.0,
        "eh_minus1_draw": eu_minus[1] == 1.0,
        "eh_minus1_away": eu_minus[2] == 1.0,
        "eh_zero_home": eu_zero[0] == 1.0,
        "eh_zero_draw": eu_zero[1] == 1.0,
        "eh_zero_away": eu_zero[2] == 1.0,
        "eh_plus1_home": eu_plus[0] == 1.0,
        "eh_plus1_draw": eu_plus[1] == 1.0,
        "eh_plus1_away": eu_plus[2] == 1.0,
    }.items():
        if name in expected:
            assert actual is expected[name]


def test_binary_dc_and_supported_eu_selection_have_zero_ev_at_fair_odds():
    home, draw, _away = _hda(MARGINS)
    dc_probability = home + draw
    dc = _binary_contract(
        market="double_chance", selection="1X", probability=dc_probability, odds=1.0 / dc_probability
    )
    eu_probability = _eu_three_way(MARGINS, "Home", 1)[0]
    eu = _binary_contract(
        market="eu_handicap", selection="Home +1", probability=eu_probability, odds=1.0 / eu_probability
    )
    assert evaluate_contract(dc, execution_cost_buffer=0.0, minimum_robust_ev=-1.0).expected_value == pytest.approx(0.0, abs=1e-12)
    assert evaluate_contract(eu, execution_cost_buffer=0.0, minimum_robust_ev=-1.0).expected_value == pytest.approx(0.0, abs=1e-12)


def test_eu_quote_resolver_allows_only_explicit_equivalent_market_contracts():
    plus_one = resolve_eu_quote("Home", -1, {"double_chance": {"1X": 1.50}})
    assert plus_one["executable"] and plus_one["source"] == "exact_double_chance"

    negative_one = resolve_eu_quote("Home", 1, {"spreads_lines": [
        {"line": -1.5, "home": 2.20, "away": 1.70, "implied_home": 0.45, "implied_away": 0.55},
    ]})
    assert negative_one["executable"] and "ah_-1.5" in negative_one["source"]

    assert resolve_eu_quote("Home", -1, {"spreads_lines": []})["status"] == "MISSING_EXACT_DOUBLE_CHANCE"
    assert resolve_eu_quote("Home", 1, {"double_chance": {"1X": 1.50}})["status"] == "MISSING_EXACT_AH_EQUIVALENT"


def test_eu_push_trap_uses_canonical_margin_distribution_not_fixed_poisson_grid():
    # Home +1 loses exactly at Home margin -1; the adaptive canonical value is
    # deliberately unlike a tiny independent-Poisson reconstruction.
    assert _eu_push_trap_probability({"-1": 0.37, "0": 0.63}, "Home", 1.2, 1.2) == pytest.approx(0.37)
    assert _eu_push_trap_probability({"1": 0.41, "0": 0.59}, "Away", 1.2, 1.2) == pytest.approx(0.41)


def test_double_chance_without_its_exact_quote_exposes_unavailable_economics():
    result = _python_select_markets(
        poisson_data={
            "p1x2": {"home": 55.0, "draw": 25.0, "away": 20.0},
            "p_btts": {"yes": 50.0},
            "ou_table": {"1.5": 70.0, "2.5": 45.0, "3.5": 22.0},
            "at_table": {},
            "ah_table": {},
            "eu_table": {"+1.0": 80.0, "+0.0": 55.0, "-1.0": 30.0, "-2.0": 10.0, "+1.5": 88.0, "+2.5": 95.0},
            "margin_distribution": {"-1": 0.20, "0": 0.25, "1": 0.35, "2": 0.20},
            "lambda_home": 1.4,
            "lambda_away": 1.0,
            "expected_margin": 0.4,
            "top_scores": [{"score": "1-0", "prob_pct": 12.0}],
            "p_1_1_pct": 8.0,
        },
        market_odds={}, h2h=[], turn1_verdict="", home_team="Home", away_team="Away",
        match_league="Premier League", n_home_matches=30, n_away_matches=30,
    )
    dc = result["double_chance"]
    assert dc["prediction"] == "1X"
    assert dc["model_pct"] == 80.0
    assert dc["entry_odds"] is None
    assert dc["implied_pct"] is None
    assert dc["edge"] is None
    assert dc["execution_status"] == "MISSING_EXACT_DOUBLE_CHANCE"
