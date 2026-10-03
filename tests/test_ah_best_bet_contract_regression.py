"""AH Best Bet must use the same side/line shape as the live market card."""

from copy import deepcopy
from datetime import datetime

import pytest

from backend.services.best_bet_aggressive_service import (
    build_candidates,
    matches_displayed_contract,
    validate_published,
)
from backend.services.deepseek_best_bet_service import select_validated_candidate


def _live_ah_input():
    result = {
        'poisson_probs': {
            'margin_distribution': {'1': .55, '0': .25, '-1': .20},
        },
        'asian_handicap': {
            'side': 'Home', 'line': -.25, 'confidence': .65,
            'edge': 8.0, 'gated': False,
        },
    }
    quotes = {'exact_best_bet_quotes': [{
        'market': 'spreads', 'line': -.25, 'home': 2.0, 'away': 1.9,
        'bookmaker': '1xBet', 'observed_at': '2026-09-06T09:58:00',
    }]}
    context = {
        'kickoff_wib': '2026-09-06T19:00:00',
        'captured_at': '2026-09-06T10:00:00',
        'input_eligible': True, 'analysis_only': False,
    }
    return result, quotes, context


def test_live_ah_card_enters_candidate_pool_and_can_be_published():
    result, quotes, context = _live_ah_input()
    result['_best_bet_context'] = context

    diagnostic = build_candidates(result, quotes, context)
    assert [row['selection'] for row in diagnostic['candidates']] == ['Home -0.25']
    candidate = diagnostic['candidates'][0]
    assert candidate['eligible'] is True
    assert diagnostic['best']['market_candidate_id'] == candidate['market_candidate_id']
    assert candidate['settlement_contract']['probabilities'][3] > 0  # quarter-ball half loss
    assert candidate['expected_value'] == pytest.approx(.225)  # exact odds 2.0, half-loss on draw
    assert candidate['net_expected_value'] == pytest.approx(.22)

    select_validated_candidate(
        result, diagnostic,
        chooser=lambda _: {'selected_candidate_id': candidate['market_candidate_id']},
    )
    assert result['best_bet']['market'] == 'asian_handicap'
    assert result['best_bet']['selection'] == 'Home -0.25'
    assert result['best_bet']['entry_odds'] == 2.0

    validate_published(result, quotes, now=datetime.fromisoformat('2026-09-06T10:00:00'))
    assert result['best_bet']['market_candidate_id'] == candidate['market_candidate_id']


def test_live_ah_contract_rejects_other_side_line_and_gate():
    result, quotes, context = _live_ah_input()
    assert not matches_displayed_contract(result, {
        'market': 'asian_handicap', 'selection': 'Away +0.25', 'line': .25,
    })
    assert not matches_displayed_contract(result, {
        'market': 'asian_handicap', 'selection': 'Home -0.5', 'line': -.5,
    })
    assert not matches_displayed_contract(result, {
        'market': 'asian_handicap', 'selection': 'Home -0.25', 'line': -.5,
    })

    result['asian_handicap']['gated'] = True
    result['asian_handicap']['gate_reason'] = 'AH_DEPTH_CAP'
    diagnostic = build_candidates(result, quotes, context)
    assert len(diagnostic['candidates']) == 1
    assert diagnostic['candidates'][0]['eligible'] is False
    assert 'DISPLAYED_MARKET_GATED' in diagnostic['candidates'][0]['reasons']
    assert 'AH_DEPTH_CAP' in diagnostic['candidates'][0]['preference_advisories']

    result['asian_handicap']['gated'] = False
    result['bb_excluded_markets'] = ['asian_handicap']
    excluded = build_candidates(result, quotes, context)
    assert len(excluded['candidates']) == 1
    assert excluded['candidates'][0]['eligible'] is False
    assert 'BEST_BET_EXCLUDED_FOR_MATCH' in excluded['candidates'][0]['reasons']


def test_live_ah_contract_does_not_mutate_market_card():
    result, quotes, context = _live_ah_input()
    before = deepcopy(result)
    build_candidates(result, quotes, context)
    assert result == before


def test_published_ah_is_suppressed_when_displayed_side_changes():
    result, quotes, context = _live_ah_input()
    result['_best_bet_context'] = context
    diagnostic = build_candidates(result, quotes, context)
    candidate = diagnostic['best']
    select_validated_candidate(
        result, diagnostic,
        chooser=lambda _: {'selected_candidate_id': candidate['market_candidate_id']},
    )

    result['asian_handicap']['side'] = 'Away'
    validate_published(result, quotes, now=datetime.fromisoformat('2026-09-06T10:00:00'))
    assert result['best_bet'] is None
    assert result['best_bet_suppressed']['blocking_reason_codes'] == [
        'FINAL_CONTRACT_NOT_EXECUTABLE'
    ]


def test_api_card_shape_from_prediction_value_is_accepted():
    """Jalur API membangun cards dari `prediction_value` TANPA key `side`.

    `_stored_best_bet_blocking_reason` menyusun `{'prediction': ..., 'gated': ...}`,
    sedangkan kartu AH live membawa `side`+`line`. Keduanya harus diakui identitas
    kontrak yang sama, jika tidak AH tersembunyi di `/matches` meski tersimpan.
    """
    from backend.services.best_bet_aggressive_service import displayed_contract_allowed

    cards = {'asian_handicap': {'prediction': 'Home -0.25', 'gated': False}}
    candidate = {
        'market': 'asian_handicap', 'selection': 'Home -0.25', 'line': -0.25, 'side': 'Home',
    }
    assert displayed_contract_allowed(cards, candidate)

    cards['asian_handicap']['gated'] = True
    assert not displayed_contract_allowed(cards, candidate)
