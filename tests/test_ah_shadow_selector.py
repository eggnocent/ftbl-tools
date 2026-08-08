def test_shadow_selector_wraps_price_aware_surface_and_remains_non_production():
    from backend.core.prediction.ah_shadow_selector import select_shadow_ah

    result = select_shadow_ah(
        {
            "engine": "shadow_probability_engine_v2",
            "margin_distribution": {"-1": 0.15, "0": 0.25, "1": 0.40, "2": 0.20},
            "metadata": {"margin_surface": "full_score_matrix"},
        },
        {
            "fetched_at": "2026-08-08T10:00:00",
            "spreads_lines": [
                {"line": -0.25, "home": 2.2, "away": 1.7, "implied_home": 0.45, "implied_away": 0.55}
            ],
        },
        calibration_context={"uncertainty_haircut": 0.01},
    )

    assert result["selector"] == "ah_price_aware_selector_v1"
    assert result["used_for_final_prediction"] is False
    assert result["production_write"] is False
    assert result["metadata"]["probability_engine"] == "shadow_probability_engine_v2"
    assert result["metadata"]["uncertainty_haircut"] == 0.01


def test_target_matched_shadow_selector_chooses_nearest_exact_line_only():
    from backend.core.prediction.ah_shadow_selector import select_target_matched_shadow_ah

    result = select_target_matched_shadow_ah(
        {
            "engine": "production_ensemble_margin_distribution",
            "margin_distribution": {"-1": 0.15, "0": 0.25, "1": 0.40, "2": 0.20},
        },
        {
            "spreads_lines": [
                {"line": -0.5, "home": 2.05, "away": 1.80, "implied_home": 0.49, "implied_away": 0.51},
                {"line": 0.0, "home": 1.70, "away": 2.25, "implied_home": 0.58, "implied_away": 0.42},
            ],
        },
        target={"side": "Home", "line": "-0.25"},
    )

    assert result["selector"] == "ah_target_matched_exact_selector_v1"
    assert result["used_for_final_prediction"] is False
    assert result["best_candidate"]["side"] == "Home"
    assert result["best_candidate"]["line"] == 0.0
    assert result["best_candidate"]["raw_odds"] == 1.70
