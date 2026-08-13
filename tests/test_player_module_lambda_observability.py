from backend.services.prediction_service import _player_module_lambda_skip_reasons


def test_active_player_module_reports_missing_lambda_carrier():
    assert _player_module_lambda_skip_reasons(
        apply_enabled=True, status="ACTIVE", has_adj_lambda=False,
    ) == ["adj_lambda_missing"]


def test_player_module_skip_reasons_are_per_condition():
    assert _player_module_lambda_skip_reasons(
        apply_enabled=False, status="PARTIAL", has_adj_lambda=False,
    ) == ["mode_or_killswitch", "status=PARTIAL", "adj_lambda_missing"]
