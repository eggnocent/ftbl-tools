from backend.services.prediction_service import _player_module_lambda_skip_reasons
import pytest


def test_player_module_applies_on_venue_fallback_without_faking_opponent_adjustment():
    from backend.services.prediction_service import _apply_player_module_lambda
    from backend.services.llm_service import predict_match
    from copy import deepcopy
    stats = {'xg_home_pm': 1.2, 'xg_per_match': 1.2, 'avg_goals_for': 1.44}
    kwargs = dict(home_team='H', away_team='A', home_stats=deepcopy(stats),
                  away_stats={'xg_away_pm':1.3,'xg_per_match':1.3},
                  h2h=[],match_league='MLS',ou_math_only=True,use_llm_turn1=False)
    control = predict_match(**deepcopy(kwargs))['poisson_data']
    outcome = _apply_player_module_lambda(stats, 'home', 1.05, apply_enabled=True, status='ACTIVE')
    assert outcome['applied'] and outcome['source'] == 'xg_home_pm'
    assert 'adj_lambda' not in stats
    assert stats['xg_home_pm'] == 1.2
    kwargs['home_stats'] = stats
    changed = predict_match(**deepcopy(kwargs))['poisson_data']
    assert changed['total_distribution'] != control['total_distribution']
    assert changed['offeff_pit_v1']['post_offeff_lambda_home'] == pytest.approx(1.512)
    assert changed['offeff_pit_v1']['home']['current_factor_applied'] is True
    assert predict_match(**deepcopy(kwargs))['poisson_data'] == changed


@pytest.mark.parametrize('enabled,status', [(False,'ACTIVE'), (True,'PROMPT_ONLY')])
def test_player_module_fallback_respects_gates(enabled, status):
    from backend.services.prediction_service import _apply_player_module_lambda
    stats = {'xg_home_pm':1.2}
    assert not _apply_player_module_lambda(stats,'home',1.05,apply_enabled=enabled,status=status)['applied']
    assert stats == {'xg_home_pm':1.2}


def test_player_module_existing_adjustment_is_not_applied_twice_downstream():
    from backend.services.prediction_service import _apply_player_module_lambda
    from backend.services.llm_service import predict_match
    stats = {'adj_lambda':1.4, 'xg_home_pm':1.2,'xg_per_match':1.2,'avg_goals_for':1.44}
    outcome = _apply_player_module_lambda(stats,'home',1.05,apply_enabled=True,status='ACTIVE')
    assert outcome['source'] == 'adj_lambda'
    result = predict_match(home_team='H',away_team='A',home_stats=stats,
        away_stats={'xg_away_pm':1.3,'xg_per_match':1.3},h2h=[],match_league='MLS',
        ou_math_only=True,use_llm_turn1=False)['poisson_data']
    assert result['lambda_home'] == pytest.approx(1.47)
    assert result['offeff_pit_v1']['home']['current_factor_applied'] is False


def test_active_player_module_reports_missing_lambda_carrier():
    assert _player_module_lambda_skip_reasons(
        apply_enabled=True, status="ACTIVE", has_adj_lambda=False,
    ) == ["adj_lambda_missing"]


def test_player_module_skip_reasons_are_per_condition():
    assert _player_module_lambda_skip_reasons(
        apply_enabled=False, status="PARTIAL", has_adj_lambda=False,
    ) == ["mode_or_killswitch", "status=PARTIAL", "adj_lambda_missing"]
