from copy import deepcopy
import pytest
from tests.test_best_bet_aggressive_policy import fixture
from backend.services.best_bet_aggressive_service import build_candidates
from backend.services.deepseek_best_bet_service import select_validated_candidate


def test_vancouver_opposite_btts_cannot_be_best_bet():
    result, quotes, context = fixture()
    result['btts'].update(model_probability=.546, gated=False)
    quotes['exact_best_bet_quotes'] = [dict(quotes['exact_best_bet_quotes'][0], home=1.53, away=2.347)]
    before = deepcopy(result)
    diagnostic = build_candidates(result, quotes, context)
    assert not any(c['selection'] == 'No' for c in diagnostic['candidates'])
    assert diagnostic['best'] is None
    assert result == before


@pytest.mark.parametrize('market,pick,line,quote_market,quote_line', [
    ('over_under', 'Under', 3.5, 'totals', 2.5),
    ('asian_handicap', 'Home -0.75', None, 'spreads', -.25),
    ('1x2', 'Away', None, 'h2h', None),
    ('double_chance', 'X2', None, 'double_chance', None),
])
def test_candidate_matches_displayed_side_and_line(market,pick,line,quote_market,quote_line):
    result, quotes, context = fixture()
    result[market] = {'prediction':pick, 'line':line}
    quotes['exact_best_bet_quotes'] = [dict(quotes['exact_best_bet_quotes'][1], market=quote_market, line=quote_line)]
    candidates = build_candidates(result, quotes, context)['candidates']
    assert all(c['selection'] == pick for c in candidates)


def test_no_bet_card_is_not_eligible():
    result, quotes, context = fixture()
    candidates = build_candidates(result, quotes, context)['candidates']
    assert not any(c['market']=='btts' and c['eligible'] for c in candidates)


def test_selector_rejects_stale_candidate_after_card_changes():
    result, quotes, context = fixture()
    result['btts']['gated'] = False
    diagnostic = build_candidates(result, quotes, context)
    candidate = next(c for c in diagnostic['candidates'] if c['market']=='btts' and c['eligible'])
    result['btts']['prediction'] = 'No'
    with pytest.raises(ValueError):
        select_validated_candidate(result, diagnostic, chooser=lambda _: {'selected_candidate_id':candidate['market_candidate_id']})
    assert result.get('best_bet') is None


def test_api_suppresses_stored_best_bet_that_disagrees_with_cards():
    import json
    from backend.models.database import Match, Prediction
    from backend.api.routes import _match_to_dict
    match = Match(id=46500, home_team='Vancouver', away_team='St Louis', league='MLS',
                  best_bet=json.dumps({'market':'btts','selection':'No','entry_odds':2.347}))
    match.predictions = [Prediction(prediction_type='btts', prediction_value='Yes', is_gated=True)]
    payload = _match_to_dict(match)
    assert payload['best_bet'] is None
    assert payload['best_bet_suppressed']['blocking_reason_codes'] == ['OUTSIDE_DISPLAYED_MARKETS']
    assert json.loads(match.best_bet)['selection'] == 'No'  # immutable historical record


def test_api_preserves_matching_handicap_with_equivalent_number_format():
    import json
    from backend.models.database import Match, Prediction
    from backend.api.routes import _match_to_dict
    match = Match(id=1, home_team='H', away_team='A', league='MLS',
                  best_bet=json.dumps({'market':'asian_handicap','selection':'Home -0.5','entry_odds':1.9}))
    match.predictions = [Prediction(prediction_type='asian_handicap', prediction_value='Home -0.50', is_gated=False)]
    assert _match_to_dict(match)['best_bet']['selection'] == 'Home -0.5'
