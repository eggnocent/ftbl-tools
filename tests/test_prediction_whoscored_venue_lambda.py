"""Mapping pasangan WhoScored overall + venue split → kunci λ."""


def test_lambda_pair_uses_real_venue_split():
    from backend.services.prediction_service import resolve_whoscored_lambda_pair

    assert resolve_whoscored_lambda_pair(1.5, 1.1, 1.8, 1.2, 0.9, 1.3) == (1.8, 1.2, 0.9, 1.3)


def test_lambda_pair_falls_back_to_neutral_overall():
    from backend.services.prediction_service import resolve_whoscored_lambda_pair

    assert resolve_whoscored_lambda_pair(1.5, 1.1, None, None, None, None) == (1.5, 1.5, 1.1, 1.1)


def test_lambda_pair_partial_split_falls_back_per_side():
    from backend.services.prediction_service import resolve_whoscored_lambda_pair

    assert resolve_whoscored_lambda_pair(1.5, 1.1, 1.8, None, 0.9, None) == (1.8, 1.5, 0.9, 1.1)
