"""VALUE badges must follow the final executable Best Bet decision."""

import json
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.models.database import Base, Match, MatchOdds, Prediction
from backend.services.odds_service import detect_value_bets
from backend.api.routes import _match_to_dict, _prediction_to_dict, get_match_odds, get_value_bets


def test_value_badges_require_final_best_bet_and_matching_market():
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        match = Match(id=1, home_team='H', away_team='A', league='Test')
        db.add(match)
        db.add_all([
            MatchOdds(match_id=1, source='test', bookmaker='1xBet', market='h2h',
                      home_odds=2.0, draw_odds=3.0, away_odds=4.0,
                      fetched_at=datetime(2026, 9, 28)),
            MatchOdds(match_id=1, source='test', bookmaker='1xBet', market='btts',
                      home_odds=2.0, away_odds=2.0,
                      fetched_at=datetime(2026, 9, 28)),
            Prediction(match_id=1, prediction_type='1x2', prediction_value='Home',
                       reasoning='model=80%', is_gated=False),
            Prediction(match_id=1, prediction_type='btts', prediction_value='Yes',
                       reasoning='model=80%', is_gated=False),
        ])
        db.commit()

        assert detect_value_bets(1, db) == []
        preds = {p.prediction_type: p for p in db.query(Prediction).all()}
        assert all(not p.is_value_bet for p in preds.values())
        assert all(p.value_bet_edge > .07 for p in preds.values())
        # Read paths mask stale historic flags without rewriting the database.
        preds['1x2'].is_value_bet = True
        assert _prediction_to_dict(preds['1x2'], None)['is_value_bet'] is False
        preds['1x2'].is_value_bet = False
        assert get_match_odds(1, db)['value_bets'] == []
        assert get_value_bets(db=db)['items'] == []

        match.best_bet = json.dumps({
            'market': 'btts', 'selection': 'Yes', 'policy_version': 'displayed_markets_net_ev_v3',
            'best_bet_eligible': True, 'entry_odds': 2.0,
        })
        db.commit()
        bets = detect_value_bets(1, db)
        assert [row['prediction_type'] for row in bets] == ['btts']
        db.refresh(preds['1x2'])
        assert preds['1x2'].is_value_bet is False
        assert _prediction_to_dict(preds['1x2'], json.loads(match.best_bet))['is_value_bet'] is False
        assert _prediction_to_dict(preds['btts'], json.loads(match.best_bet))['is_value_bet'] is True
        assert [row['type'] for row in get_match_odds(1, db)['value_bets']] == ['btts']
        assert [row['type'] for row in get_value_bets(db=db)['items']] == ['btts']


def test_existing_binary_best_bet_risk_text_is_corrected_on_read():
    match = Match(id=2, home_team='H', away_team='A', league='Test', best_bet=json.dumps({
        'market': 'over_under', 'selection': 'Under 2.5', 'line': 2.5,
        'policy_version': 'displayed_markets_net_ev_v3',
        'deepseek_risk_summary': 'Under 2.5 can half-lose.',
        'settlement_contract': {
            'probabilities': [.83, 0, 0, 0, .17],
            'profit_by_outcome': [.705, .3525, 0, -.5, -1],
        },
    }))
    match.predictions = [Prediction(prediction_type='over_under',
                                    prediction_value='Under 2.5', is_gated=False)]
    assert _match_to_dict(match)['best_bet']['deepseek_risk_summary'] == (
        'Possible settlements: full win, full loss.'
    )


def test_existing_scheduled_extreme_edge_best_bet_is_suppressed_on_read():
    original = {
        'market': 'over_under', 'selection': 'Under 2.5', 'line': 2.5,
        'policy_version': 'displayed_markets_net_ev_v3',
        'reference_edge_pp': 26.6, 'best_bet_eligible': True,
    }
    match = Match(id=3, home_team='H', away_team='A', league='Test',
                  status='scheduled', best_bet=json.dumps(original))
    match.predictions = [Prediction(prediction_type='over_under',
                                    prediction_value='Under 2.5', is_gated=False)]
    payload = _match_to_dict(match)
    assert payload['best_bet'] is None
    assert payload['best_bet_suppressed']['blocking_reason_codes'] == ['EXTREME_REFERENCE_EDGE']
    assert json.loads(match.best_bet) == original
