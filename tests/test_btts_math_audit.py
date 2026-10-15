"""Deterministic invariants for the production BTTS probability contract.

These tests deliberately target the canonical score-matrix event, separate
selector-policy provenance, and executable binary economics.  They do not
change any market-selection heuristic.
"""

from __future__ import annotations

from math import exp
from pathlib import Path
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.core.betting_economics import BettingContract, evaluate_contract
from backend.core.eval.source_arbitration_eval import normalize_probabilities
from backend.core.math.ensemble import (
    _btts_probability_from_matrix,
    _compute_ensemble_markets,
)
from backend.services.best_bet_economics_service import build_economic_shadow
from backend.services.market_service import _python_select_markets
from backend.models.database import Base, TeamStats
from backend.services.prediction_service import PredictionService


def _selector_input(p_yes: float = 60.0) -> dict:
    return {
        "p1x2": {"home": 40.0, "draw": 25.0, "away": 35.0},
        "p_btts": {"yes": p_yes, "no": 100.0 - p_yes},
        "ou_table": {"1.5": 85.0, "2.5": 62.0, "3.5": 30.0},
        "at_table": {}, "ah_table": {}, "eu_table": {},
        "lambda_home": 1.3, "lambda_away": 1.1,
        "expected_margin": 0.2,
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}],
        "p_1_1_pct": 10.0,
    }


def _select(poisson: dict, **kwargs) -> dict:
    defaults = {
        "market_odds": None,
        "h2h": [],
        "turn1_verdict": "",
        "home_team": "Home",
        "away_team": "Away",
        "match_league": "Premier League",
        "n_home_matches": 20,
        "n_away_matches": 20,
        "home_xga_pm": 1.0,
        "away_xga_pm": 1.0,
    }
    defaults.update(kwargs)
    return _python_select_markets(poisson_data=poisson, **defaults)


@pytest.mark.parametrize(
    ("matrix", "expected_yes"),
    [
        ({(0, 0): 1.0}, 0.0),
        ({(1, 0): 1.0}, 0.0),
        ({(1, 1): 1.0}, 1.0),
        ({(1, 1): 0.5, (2, 0): 0.5}, 0.5),
    ],
)
def test_btts_score_matrix_identity_and_hand_checked_fixtures(matrix, expected_yes):
    yes, no = _btts_probability_from_matrix(matrix)
    complement_identity = 1.0 - sum(
        probability for (home, _away), probability in matrix.items() if home == 0
    ) - sum(
        probability for (_home, away), probability in matrix.items() if away == 0
    ) + matrix.get((0, 0), 0.0)

    assert yes == pytest.approx(expected_yes, abs=1e-12)
    assert yes == pytest.approx(complement_identity, abs=1e-12)
    assert yes + no == pytest.approx(1.0, abs=1e-12)


def test_pure_poisson_btts_closed_form_and_extreme_cases(monkeypatch):
    # Isolate independent Poisson: no fitted DC rho and no NB branch at n=0.
    monkeypatch.setattr("backend.core.math.dc_fit.load_dc_rho", lambda *_: (0.0, 0.0))
    result = _compute_ensemble_markets(1.4, 1.1, n_matches=0)
    expected = (1.0 - exp(-1.4)) * (1.0 - exp(-1.1)) * 100.0
    assert result["p_btts_score_matrix"]["yes"] == pytest.approx(expected, abs=0.05)
    assert result["p_btts"]["yes"] == pytest.approx(expected, abs=0.05)

    for home, away, expected_yes in ((0.0, 0.0, 0.0), (0.0, 2.0, 0.0), (2.0, 0.0, 0.0)):
        probabilities = _compute_ensemble_markets(home, away, n_matches=0)["p_btts"]
        assert probabilities["yes"] == pytest.approx(expected_yes, abs=1e-12)
        assert probabilities["yes"] + probabilities["no"] == pytest.approx(100.0, abs=1e-12)


def test_btts_is_symmetric_and_monotonic_before_the_explicit_gap_policy(monkeypatch):
    monkeypatch.setattr("backend.core.math.dc_fit.load_dc_rho", lambda *_: (0.0, 0.0))
    swapped_a = _compute_ensemble_markets(1.4, 1.1, n_matches=0)["p_btts_score_matrix"]["yes"]
    swapped_b = _compute_ensemble_markets(1.1, 1.4, n_matches=0)["p_btts_score_matrix"]["yes"]
    assert swapped_a == pytest.approx(swapped_b, abs=1e-12)

    values = [
        _compute_ensemble_markets(home, 1.1, n_matches=0)["p_btts_score_matrix"]["yes"]
        for home in (0.2, 0.8, 1.4, 2.0, 3.0)
    ]
    assert values == sorted(values)


def test_retired_lambda_gap_is_observable_but_has_no_probability_effect():
    result = _compute_ensemble_markets(4.0, 0.5, n_matches=0)
    score_matrix = result["p_btts_score_matrix"]
    canonical = result["p_btts"]

    assert result["lambda_gap"] == pytest.approx(3.5)
    assert result["lambda_gap_threshold_triggered"] is True
    assert result["legacy_lambda_gap_factor"] == pytest.approx(0.85)
    assert result["btts_lambda_gap_damp"] == 1.0
    assert result["lambda_gap_policy_effect"] == "NONE_ON_PROBABILITY"
    assert result["btts_probability_policy_version"] == "btts_score_matrix_no_lambda_gap_no_xga_reblend_v3"
    assert canonical == score_matrix
    assert canonical["yes"] + canonical["no"] == pytest.approx(100.0, abs=1e-12)


def test_previous_lambda_gap_regression_is_monotonic_after_fix():
    lower = _compute_ensemble_markets(2.5, 0.5, n_matches=0)["p_btts"]["yes"]
    higher = _compute_ensemble_markets(3.0, 0.5, n_matches=0)["p_btts"]["yes"]
    assert higher >= lower


@pytest.mark.parametrize("fixed_away", (0.2, 0.5, 1.0, 1.5, 2.0))
def test_btts_is_monotonic_across_broad_home_lambda_sweep(fixed_away):
    values = [
        _compute_ensemble_markets(index * 0.05, fixed_away, n_matches=0)["p_btts"]["yes"]
        for index in range(101)
    ]
    assert values == sorted(values)


@pytest.mark.parametrize("fixed_home", (0.2, 0.5, 1.0, 1.5, 2.0))
def test_btts_is_monotonic_across_broad_away_lambda_sweep(fixed_home):
    values = [
        _compute_ensemble_markets(fixed_home, index * 0.05, n_matches=0)["p_btts"]["yes"]
        for index in range(101)
    ]
    assert values == sorted(values)


def test_no_artificial_discontinuity_at_legacy_lambda_gap_threshold():
    below = _compute_ensemble_markets(2.49, 0.5, n_matches=0)["p_btts"]["yes"]
    at = _compute_ensemble_markets(2.50, 0.5, n_matches=0)["p_btts"]["yes"]
    above = _compute_ensemble_markets(2.51, 0.5, n_matches=0)["p_btts"]["yes"]
    assert below <= at <= above
    assert _compute_ensemble_markets(2.51, 0.5, n_matches=0)["legacy_lambda_gap_factor"] < 1.0


def test_nb_ensemble_keeps_btts_monotonic_when_variance_is_active():
    # Keep variance tied to lambda so each point is a valid over-dispersed
    # score model, rather than injecting an invalid variance at lambda=0.
    values = []
    for home in (0.2, 0.8, 1.4, 2.0, 3.0, 4.0):
        result = _compute_ensemble_markets(
            home, 1.1,
            var_home=home + 0.5,
            var_away=1.6,
            n_matches=30,
        )
        assert result["model_used"] == "NegBinomial+DixonColes"
        values.append(result["p_btts"]["yes"])
    assert values == sorted(values)


def test_final_btts_probability_is_frozen_separately_after_selector_policy():
    poisson = _selector_input(60.0)
    result = _select(
        poisson,
        match_league="Championship",
        home_xga_pm=0.2,
        away_xga_pm=0.2,
        home_btts_rate=0.4,
        away_btts_rate=0.4,
    )

    # The no-xGA form blend converts 60% to 52%, while the ensemble input is
    # intentionally retained for diagnosis.  Evaluation must consume 52/48.
    assert poisson["p_btts"] == {"yes": 60.0, "no": 40.0}
    production = poisson["p_btts_production"]
    assert production["yes"] == 52.0
    assert production["no"] == 48.0
    assert production["source"] == "market_selector_btts_v1"
    assert production["probability_policy_version"] == "btts_legacy_unknown"
    assert production["xga_probability_owner"] == "SHADOW_ONLY"
    assert production["xga_policy_effect"] == "NONE_ON_PROBABILITY"
    assert result["btts"]["model_pct"] == pytest.approx(52.0)
    normalized = normalize_probabilities(poisson)
    assert normalized["btts_yes"] == pytest.approx(0.52)


def test_post_fix_btts_economics_uses_frozen_canonical_production_probability():
    ensemble = _compute_ensemble_markets(4.0, 0.5, n_matches=0)
    poisson = _selector_input(ensemble["p_btts"]["yes"])
    poisson["p_btts"]["no"] = ensemble["p_btts"]["no"]
    poisson["btts_probability_policy_version"] = ensemble["btts_probability_policy_version"]
    selected_probability = (100.0 - ensemble["p_btts_score_matrix"]["yes"]) / 100.0
    odds = {
        "btts": {
            "home_odds": 2.0,
            "away_odds": 1.0 / selected_probability,
            "implied_yes": 0.5,
            "implied_no": selected_probability,
        },
        "fetched_at": "2026-08-14T00:00:00+00:00",
    }
    result = _select(poisson, market_odds=odds)
    production = poisson["p_btts_production"]

    assert production["yes"] == ensemble["p_btts_score_matrix"]["yes"]
    assert production["probability_policy_version"] == "btts_score_matrix_no_lambda_gap_no_xga_reblend_v3"
    # This fixture selects No.  At its exact fair price, the binary contract
    # must still have zero EV using the frozen production—not retired—probability.
    selected_probability = production["no"] / 100.0
    # Isolate economics from the unrelated historical BTTS Best Bet gate; this
    # test verifies the frozen binary probability, not market-ranking policy.
    result["bb_excluded_markets"] = [
        market for market in result.get("bb_excluded_markets", []) if market != "btts"
    ]
    economics = build_economic_shadow(
        result,
        odds,
    )
    candidate = next(row for row in economics["candidates"] if row["market"] == "btts")
    assert candidate["model_probability"] == pytest.approx(selected_probability)
    assert candidate["expected_value"] == pytest.approx(0.0, abs=1e-12)


def test_binary_btts_fair_odds_and_ev_are_settlement_correct():
    p_yes = 0.70
    fair_contract = BettingContract(
        market="btts", selection="Yes", contract_key="btts:yes:None",
        odds=1.0 / p_yes, probabilities=(p_yes, 1.0 - p_yes),
        profit_by_outcome=(1.0 / p_yes - 1.0, -1.0), quote_source="exact",
    )
    assert evaluate_contract(fair_contract, execution_cost_buffer=0.0, minimum_robust_ev=-1.0).expected_value == pytest.approx(0.0, abs=1e-12)

    negative_ev = BettingContract(
        market="btts", selection="Yes", contract_key="btts:yes:None",
        odds=1.30, probabilities=(0.70, 0.30), profit_by_outcome=(0.30, -1.0), quote_source="exact",
    )
    high_price = BettingContract(
        market="btts", selection="Yes", contract_key="btts:yes:None",
        odds=6.0, probabilities=(0.20, 0.80), profit_by_outcome=(5.0, -1.0), quote_source="exact",
    )
    assert evaluate_contract(negative_ev, execution_cost_buffer=0.0, minimum_robust_ev=-1.0).expected_value == pytest.approx(-0.09)
    assert evaluate_contract(high_price, execution_cost_buffer=0.0, minimum_robust_ev=-1.0).expected_value == pytest.approx(0.20)


def test_btts_best_bet_contract_requires_the_exact_selected_quote():
    result = {"btts": {"prediction": "Yes", "model_pct": 70.0, "gated": False}, "poisson_probs": {}}
    missing = build_economic_shadow(result, {})
    assert not [row for row in missing["candidates"] if row["market"] == "btts"]

    # A loose raw odds dict cannot backfill an execution identity after market
    # selection.  The selected market must bind its own exact quote first.
    assert not build_economic_shadow(
        result,
        {"btts": {"home_odds": 2.0, "away_odds": 2.0}, "fetched_at": "2026-08-14T00:00:00+00:00"},
    )["candidates"]

    exact_result = {
        "btts": {
            "prediction": "Yes", "model_pct": 70.0, "gated": False,
            "entry_odds": 2.0, "quote_source": "exact_btts", "execution_status": "EXECUTABLE",
        },
        "poisson_probs": {},
    }
    exact = build_economic_shadow(exact_result, {"fetched_at": "2026-08-14T00:00:00+00:00"})
    candidate = next(row for row in exact["candidates"] if row["market"] == "btts")
    assert candidate["selection"] == "Yes"
    assert candidate["quote_source"] == "exact_btts"
    assert candidate["expected_value"] == pytest.approx(0.40)


def _upstream_xga_ownership() -> dict:
    return {
        "home": {
            "xga_signal_available": True,
            "xga_signal_pit_valid": True,
            "xga_consumed_upstream_lambda": True,
            "xga_upstream_source": "team_stats.xga_home_pm@Test League",
            "xga_upstream_value": 2.0,
            "xga_affects_lambda": "away",
            "xga_same_signal_as_upstream": True,
        },
        "away": {
            "xga_signal_available": True,
            "xga_signal_pit_valid": True,
            "xga_consumed_upstream_lambda": True,
            "xga_upstream_source": "team_stats.xga_away_pm@Test League",
            "xga_upstream_value": 2.0,
            "xga_affects_lambda": "home",
            "xga_same_signal_as_upstream": True,
        },
    }


def test_duplicate_xga_reblend_is_suppressed_and_kept_as_counterfactual():
    poisson = _selector_input(40.0)
    poisson["xga_signal_ownership"] = _upstream_xga_ownership()
    _select(poisson, home_xga_pm=2.0, away_xga_pm=2.0)

    observation = poisson["btts_xga_ownership"]
    production = poisson["p_btts_production"]
    assert observation["xga_triggered"] is True
    assert observation["xga_probability_owner"] == "UPSTREAM_LAMBDA"
    assert observation["xga_policy_effect"] == "NONE_ON_PROBABILITY"
    assert observation["xga_signal_probability"] == pytest.approx(74.764, abs=0.01)
    assert observation["legacy_xga_probability_before"] == 40.0
    assert observation["legacy_xga_probability_after"] == pytest.approx(53.9)
    assert production["yes"] == 40.0
    assert production["no"] == 60.0
    assert production["yes"] + production["no"] == pytest.approx(100.0)


@pytest.mark.parametrize("home_xga,away_xga", ((1.1, 1.1), (1.3, 1.4), (1.8, 1.9)))
def test_frozen_lambda_is_invariant_to_downstream_xga_metadata(home_xga, away_xga):
    poisson = _selector_input(40.0)
    _select(poisson, home_xga_pm=home_xga, away_xga_pm=away_xga)
    assert poisson["p_btts_production"]["yes"] == 40.0
    assert poisson["p_btts_production"]["no"] == 60.0
    assert poisson["btts_xga_ownership"]["xga_probability_owner"] == "SHADOW_ONLY"


def test_xga_ownership_missing_upstream_lineage_fails_closed_to_shadow_only():
    poisson = _selector_input(40.0)
    _select(poisson, home_xga_pm=2.0, away_xga_pm=2.0)
    observation = poisson["btts_xga_ownership"]
    assert observation["xga_triggered"] is True
    assert observation["xga_consumed_upstream_lambda"] is False
    assert observation["xga_probability_owner"] == "SHADOW_ONLY"
    assert poisson["p_btts_production"]["yes"] == 40.0


def test_non_equivalent_xga_source_remains_shadow_only_even_if_lambda_used_xga():
    poisson = _selector_input(40.0)
    lineage = _upstream_xga_ownership()
    lineage["home"]["xga_same_signal_as_upstream"] = False
    lineage["away"]["xga_same_signal_as_upstream"] = False
    poisson["xga_signal_ownership"] = lineage
    _select(poisson, home_xga_pm=2.0, away_xga_pm=2.0)

    observation = poisson["btts_xga_ownership"]
    assert observation["xga_consumed_upstream_lambda"] is True
    assert observation["xga_same_signal_as_upstream"] is False
    assert observation["xga_probability_owner"] == "SHADOW_ONLY"
    assert observation["xga_policy_effect"] == "NONE_ON_PROBABILITY"
    assert poisson["p_btts_production"]["yes"] == 40.0


def test_xga_ownership_contract_and_production_decomposition_are_explicit():
    """New snapshots expose a complete, frozen xGA ownership record."""
    poisson = _selector_input(40.0)
    poisson["xga_signal_ownership"] = _upstream_xga_ownership()
    _select(poisson, home_xga_pm=2.0, away_xga_pm=2.0)

    ownership = poisson["btts_xga_ownership"]
    production = poisson["p_btts_production"]

    assert ownership["xga_available"] is True
    assert ownership["xga_pit_valid"] is True
    assert ownership["xga_consumed_upstream_lambda"] is True
    assert ownership["xga_upstream_lineage"] == {
        "home": "team_stats.xga_home_pm@Test League",
        "away": "team_stats.xga_away_pm@Test League",
    }
    assert ownership["xga_downstream_signal_available"] is True
    assert ownership["xga_probability_owner"] == "UPSTREAM_LAMBDA"
    assert ownership["xga_policy_effect"] == "NONE_ON_PROBABILITY"

    assert production["score_matrix_probability"] == 40.0
    assert production["xga_effect"] == 0.0
    assert production["cup_effect"] == 0.0
    assert production["form_effect"] == 0.0
    assert production["final_production_probability"] == 40.0


def test_legacy_xga_counterfactual_cannot_change_btts_economics_or_direction():
    """A triggering legacy blend is diagnostic-only at a fixed quote."""
    odds = {
        "btts": {
            "home_odds": 2.0, "away_odds": 2.0,
            "implied_yes": 0.5, "implied_no": 0.5,
        },
        "fetched_at": "2026-08-14T00:00:00+00:00",
    }

    # P(1-1) dipatok < 8% supaya konflik "BTTS Yes + Under 2.5" diselesaikan lewat
    # jalur flip (O/U → Over), BUKAN lewat cap narrow 0.57. Dengan fixture default
    # (p_1_1=10%) arm O/U memilih Under 2.5 → cap narrow menekan conf BTTS ke 0.57
    # → di bawah syarat BB-eligible (`conf >= 0.65`) → market tak pernah sampai ke
    # `build_economic_shadow`, jadi yang diuji di sini adalah cap cross-market,
    # bukan efek counterfactual xGA-nya.
    near_threshold = _selector_input(60.0)
    near_threshold["xga_signal_ownership"] = _upstream_xga_ownership()
    near_threshold["p_1_1_pct"] = 5.0
    near_result = _select(
        near_threshold, market_odds=odds, home_xga_pm=1.3, away_xga_pm=1.3,
    )
    strong = _selector_input(60.0)
    strong["xga_signal_ownership"] = _upstream_xga_ownership()
    strong["p_1_1_pct"] = 5.0
    strong_result = _select(
        strong, market_odds=odds, home_xga_pm=2.0, away_xga_pm=2.0,
    )

    assert near_threshold["btts_xga_ownership"]["legacy_xga_blend_triggered"] is False
    assert strong["btts_xga_ownership"]["legacy_xga_blend_triggered"] is True
    assert near_result["btts"]["prediction"] == strong_result["btts"]["prediction"] == "Yes"
    assert near_result["btts"]["model_pct"] == strong_result["btts"]["model_pct"] == 60.0
    assert near_threshold["p_btts_production"]["yes"] == strong["p_btts_production"]["yes"] == 60.0

    near_econ = next(row for row in build_economic_shadow(near_result, odds)["candidates"] if row["market"] == "btts")
    strong_econ = next(row for row in build_economic_shadow(strong_result, odds)["candidates"] if row["market"] == "btts")
    assert near_econ["fair_odds"] == strong_econ["fair_odds"]
    assert near_econ["expected_value"] == strong_econ["expected_value"]
    assert near_econ["robust_expected_value"] == strong_econ["robust_expected_value"]


def test_missing_xga_has_no_owner_and_no_downstream_fallback_mutation():
    poisson = _selector_input(60.0)
    _select(poisson, home_xga_pm=0.0, away_xga_pm=0.0)

    ownership = poisson["btts_xga_ownership"]
    assert ownership["xga_available"] is False
    assert ownership["xga_downstream_signal_available"] is False
    assert ownership["xga_probability_owner"] == "NONE"
    assert poisson["p_btts_production"]["yes"] == 60.0


def test_cup_and_form_policies_remain_isolated_from_xga_ownership_fix():
    cup_poisson = _selector_input(60.0)
    _select(
        cup_poisson,
        home_xga_pm=2.0,
        away_xga_pm=2.0,
        match_league="Champions League",
        cup_context={"first_leg": None, "single_match": False, "competition_type": "uefa"},
    )
    assert cup_poisson["p_btts_production"]["yes"] == pytest.approx(56.4)
    assert cup_poisson["p_btts_production"]["xga_effect"] == 0.0
    assert cup_poisson["p_btts_production"]["cup_effect"] == pytest.approx(-3.6)
    assert cup_poisson["p_btts_production"]["form_effect"] == 0.0

    form_poisson = _selector_input(60.0)
    _select(
        form_poisson,
        home_xga_pm=0.2,
        away_xga_pm=0.2,
        match_league="Championship",
        home_btts_rate=0.4,
        away_btts_rate=0.4,
    )
    assert form_poisson["p_btts_production"]["yes"] == pytest.approx(52.0)
    assert form_poisson["p_btts_production"]["xga_effect"] == 0.0
    assert form_poisson["p_btts_production"]["cup_effect"] == 0.0
    assert form_poisson["p_btts_production"]["form_effect"] == pytest.approx(-8.0)


def test_upstream_opponent_xga_still_changes_lambda_and_btts_probability():
    """Ownership removes only the second BTTS application, not λ's xGA input."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        db.add_all([
            TeamStats(team_name=name, league="Ownership League", season="2025-2026",
                      matches_played=20, xga_home_pm=home_xga, xga_away_pm=away_xga)
            for name, home_xga, away_xga in (
                ("Home", 1.0, 1.0), ("Away", 1.0, 0.8),
                ("League C", 1.1, 1.1), ("League D", 0.9, 1.1),
            )
        ])
        db.commit()
        service = PredictionService(db, read_season="2025-2026")
        home = {"xg_home_pm": 1.4, "xga_home_pm": 1.0}
        away_strong = {"xg_away_pm": 1.1, "xga_away_pm": 0.8}
        away_weak = {"xg_away_pm": 1.1, "xga_away_pm": 1.8}

        lambda_strong, _ = service._compute_adjusted_lambdas(home, away_strong, "Ownership League")
        lambda_weak, _ = service._compute_adjusted_lambdas(home, away_weak, "Ownership League")
        assert lambda_strong is not None and lambda_weak is not None
        assert lambda_weak > lambda_strong

        p_strong = _compute_ensemble_markets(lambda_strong, 1.1, n_matches=0)["p_btts"]["yes"]
        p_weak = _compute_ensemble_markets(lambda_weak, 1.1, n_matches=0)["p_btts"]["yes"]
        assert p_weak > p_strong
    finally:
        db.close()
