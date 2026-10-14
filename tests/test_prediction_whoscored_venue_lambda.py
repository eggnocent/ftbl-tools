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


def test_venue_gate_keeps_splits_with_enough_samples():
    from backend.services.prediction_service import gate_whoscored_venue_by_sample

    pair, dropped = gate_whoscored_venue_by_sample(1.8, 1.2, 0.9, 1.3, 12, 11, 3)

    assert pair == (1.8, 1.2, 0.9, 1.3)
    assert dropped == []


def test_venue_gate_drops_thin_side_and_keeps_the_other():
    from backend.services.prediction_service import gate_whoscored_venue_by_sample

    pair, dropped = gate_whoscored_venue_by_sample(1.8, 1.2, 0.9, 1.3, 2, 11, 3)

    assert pair == (None, 1.2, None, 1.3)
    assert dropped == ["home"]


def test_venue_gate_drops_both_thin_sides():
    from backend.services.prediction_service import gate_whoscored_venue_by_sample

    pair, dropped = gate_whoscored_venue_by_sample(1.8, 1.2, 0.9, 1.3, 2, 1, 3)

    assert pair == (None, None, None, None)
    assert dropped == ["home", "away"]


def test_venue_gate_treats_missing_sample_counter_as_zero():
    """Penghitung sampel hilang diperlakukan konservatif (venue tak diterbitkan)."""
    from backend.services.prediction_service import gate_whoscored_venue_by_sample

    pair, dropped = gate_whoscored_venue_by_sample(1.8, 1.2, 0.9, 1.3, None, None, 3)

    assert pair == (None, None, None, None)
    assert dropped == ["home", "away"]


def test_venue_gate_reports_only_sides_that_actually_had_a_split():
    from backend.services.prediction_service import gate_whoscored_venue_by_sample

    pair, dropped = gate_whoscored_venue_by_sample(None, None, None, None, 1, 1, 3)

    assert pair == (None, None, None, None)
    assert dropped == []


def test_gated_thin_venue_chain_falls_back_to_overall():
    """Venue yang ditahan tetap punya nilai: baseline overall per sisi."""
    from backend.services.prediction_service import (
        gate_whoscored_venue_by_sample,
        resolve_whoscored_lambda_pair,
    )

    (h, a, ha, aa), _ = gate_whoscored_venue_by_sample(1.8, 1.2, 0.9, 1.3, 2, 11, 3)

    assert resolve_whoscored_lambda_pair(1.5, 1.1, h, a, ha, aa) == (1.5, 1.2, 1.1, 1.3)
