import pytest

from backend.core.betting_economics import BettingContract, evaluate_candidates, evaluate_contract


def test_positive_ev_is_not_hit_rate_only():
    contract = BettingContract(
        market="btts",
        selection="Yes",
        contract_key="btts:yes",
        odds=2.10,
        probabilities=(0.55, 0.45),
        profit_by_outcome=(1.10, -1.0),
        quote_source="book",
    )
    score = evaluate_contract(contract)
    assert score.eligible
    assert score.expected_value == pytest.approx(0.155)
    assert score.robust_expected_value == pytest.approx(0.15)


def test_uncertainty_can_reject_a_marginal_contract():
    contract = BettingContract(
        market="asian_handicap",
        selection="Home -0.25",
        contract_key="ah:home:-0.25",
        odds=1.90,
        probabilities=(0.52, 0.10, 0.38),
        # win, half-win, loss
        profit_by_outcome=(0.90, 0.45, -1.0),
        quote_source="book",
    )
    score = evaluate_contract(contract, uncertainty_radius=0.20)
    assert not score.eligible
    assert "ROBUST_EV_BELOW_THRESHOLD" in score.reasons


def test_duplicate_contracts_are_not_double_counted():
    first = BettingContract("eu_handicap", "Home +1", "dc:1x", 1.60, (0.70, 0.30), (0.60, -1), "book")
    duplicate = BettingContract("double_chance", "1X", "dc:1x", 1.70, (0.70, 0.30), (0.70, -1), "book")
    _, scored = evaluate_candidates([first, duplicate], minimum_robust_ev=-1.0)
    assert len(scored) == 1


def test_missing_quote_is_never_active():
    contract = BettingContract("over_under", "Over 2.5", "ou:o25", 1.0, (0.6, 0.4), (0.9, -1), "")
    score = evaluate_contract(contract)
    assert not score.eligible
    assert "INVALID_EXECUTABLE_ODDS" in score.reasons
    assert "QUOTE_SOURCE_MISSING" in score.reasons
