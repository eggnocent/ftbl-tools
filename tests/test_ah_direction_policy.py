"""Weak model advantages must not automatically bet the opposite team."""
import logging

import pytest
from tests.test_ah_exact_quote_snap import _poisson, FULL_TABLE
from backend.services.market_service import _python_select_markets


def select(margin, **kwargs):
    call = dict(
        poisson_data=_poisson(FULL_TABLE, margin),
        market_odds={'spreads_lines':[
            {'line':-.25,'home':2.2,'away':1.8,'implied_home':.45,'implied_away':.55},
            {'line':.25,'home':1.8,'away':2.2,'implied_home':.55,'implied_away':.45},
        ]},
        h2h=[],turn1_verdict='',home_team='H',away_team='A',
        match_league='Championship',n_home_matches=20,n_away_matches=20,
    )
    call.update(kwargs)
    return _python_select_markets(**call)


@pytest.mark.parametrize('margin,side',[(.271,'Home'),(.181,'Home'),(-.343,'Away'),(-.152,'Away'),(.4999,'Home'),(.5001,'Home'),(-.4999,'Away'),(-.5001,'Away')])
def test_direction_tracks_model_instead_of_reversing_at_half_goal(margin,side):
    result=select(margin)['asian_handicap']
    assert result['side']==side
    assert float(result['line'])<0
    assert result['entry_odds']==2.2


def test_exact_tie_is_gated_instead_of_arbitrary_underdog():
    result=select(0)
    ah=result['asian_handicap']
    assert ah['gated'] is True
    assert 'AH_NO_DIRECTIONAL_ADVANTAGE' in ah['best_bet_hard_exclusion_reasons']
    assert (result.get('best_bet') or {}).get('market')!='asian_handicap'


@pytest.mark.parametrize('margin',[None,float('nan'),float('inf'),-float('inf')])
def test_missing_or_nonfinite_margin_is_not_executable(margin):
    ah=select(margin)['asian_handicap']
    assert ah['gated'] and not ah['direction_available']
    assert 'AH_NO_DIRECTIONAL_ADVANTAGE' in ah['best_bet_hard_exclusion_reasons']


def test_legacy_counterfactual_requires_explicit_authorization():
    with pytest.raises(ValueError,match='AH_LEGACY_DIAGNOSTIC_NOT_AUTHORIZED'):
        select(.2,ah_direction_policy='legacy_underdog_diagnostic')
    assert select(.2,ah_direction_policy='legacy_underdog_diagnostic',legacy_diagnostic_authorized=True)['asian_handicap']['side']=='Away'


def test_llm_disagreement_does_not_restore_automatic_underdog():
    ah=select(.2,turn1_ah_side='Away',turn1_ah_conv='strong')['asian_handicap']
    assert ah['side']=='Home'
    assert ah['direction_policy_version']=='model_margin_direction_v1'


def test_ah_fwb_log_reports_ah_and_verdict_convictions_separately(caplog):
    """AH self-report must not be mislabeled as the overall 1X2 verdict proxy."""
    caplog.set_level(logging.INFO, logger="backend.services.market_service")

    select(
        .2,
        turn1_verdict="Home advantage",
        turn1_ah_side="Home",
        turn1_ah_conv="moderate",
    )

    messages = [
        record.getMessage() for record in caplog.records
        if "[AH-FwB] LLM+Margin AGREE" in record.getMessage()
    ]
    assert messages
    assert all("ah_conv=moderate" in message for message in messages)
    assert all("verdict_conv=strong" in message for message in messages)


def test_unknown_policy_fails_closed():
    with pytest.raises(ValueError,match='UNKNOWN_AH_DIRECTION_POLICY'):
        select(.2,ah_direction_policy='typo')
