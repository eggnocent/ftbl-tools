import pytest


def _margin_distribution():
    return {-1: 0.20, 0: 0.30, 1: 0.35, 2: 0.15}


def _odds():
    return {
        "fetched_at": "2026-08-08T10:00:00",
        "spreads_lines": [
            {
                "line": -0.25,
                "home": 2.10,
                "away": 1.75,
                "implied_home": 0.46,
                "implied_away": 0.54,
            },
            {
                "line": -0.50,
                "home": 2.40,
                "away": 1.55,
                "implied_home": 0.40,
                "implied_away": 0.60,
            },
        ],
    }


def test_margin_surface_preserves_mass_and_granular_quarter_settlement():
    from backend.core.prediction.ah_margin_surface import (
        build_margin_surface,
        settlement_probabilities,
    )

    result = settlement_probabilities(_margin_distribution(), "Home", -0.25)
    assert result == {
        "win": pytest.approx(0.50),
        "half_win": pytest.approx(0.0),
        "push": pytest.approx(0.0),
        "half_loss": pytest.approx(0.30),
        "loss": pytest.approx(0.20),
    }

    surface = build_margin_surface(_margin_distribution(), lines=[-0.25, -0.50])
    assert sum(_margin_distribution().values()) == pytest.approx(1.0)
    assert set(surface) == {"Home -0.25", "Home -0.50", "Away +0.25", "Away +0.50"}


@pytest.mark.parametrize(
    ("side", "line", "expected"),
    [
        ("Home", -0.75, 0.4125),
        ("Home", -0.25, 0.5750),
        ("Home", -0.50, 0.5000),
        ("Home", 0.00, 0.6500),
        ("Home", 0.25, 0.7250),
        ("Home", 0.75, 0.8500),
        ("Away", 0.25, 0.4250),
        ("Away", 0.00, 0.3500),
    ],
)
def test_effective_cover_probability_matches_ah_settlement_contract(side, line, expected):
    """Model surface must use the same effective-cover unit as AH odds."""
    from backend.core.prediction.ah_margin_surface import build_margin_surface

    # `build_margin_surface` receives home-perspective lines.
    home_line = line if side == "Home" else -line
    surface = build_margin_surface(_margin_distribution(), lines=[home_line])
    key = f"{side} {line:+.2f}" if line else f"{side} 0.00"
    assert surface[key]["model_probability"] == pytest.approx(expected)


def test_opposite_sides_of_one_contract_sum_to_one_effective_cover():
    from backend.core.prediction.ah_margin_surface import build_margin_surface

    surface = build_margin_surface(_margin_distribution(), lines=[-0.75, -0.25, 0.0, 0.25, 0.75])
    for home_line in (-0.75, -0.25, 0.0, 0.25, 0.75):
        home_key = f"Home {home_line:+.2f}" if home_line else "Home 0.00"
        away_line = -home_line
        away_key = f"Away {away_line:+.2f}" if away_line else "Away 0.00"
        assert (
            surface[home_key]["model_probability"] + surface[away_key]["model_probability"]
        ) == pytest.approx(1.0)


def test_margin_surface_matches_production_ah_table_for_every_line():
    from backend.core.math.ensemble import _compute_ensemble_markets
    from backend.core.prediction.ah_margin_surface import build_margin_surface

    poisson = _compute_ensemble_markets(1.242, 0.511)
    lines = [float(line) for line in poisson["ah_table"]]
    surface = build_margin_surface(poisson["margin_distribution"], lines=lines)

    for raw_line, pct in poisson["ah_table"].items():
        line = float(raw_line)
        home_key = f"Home {line:+.2f}" if line else "Home 0.00"
        assert surface[home_key]["model_probability"] == pytest.approx(float(pct) / 100.0, abs=0.001)


def test_price_aware_selector_uses_exact_quote_and_expected_profit():
    from backend.core.prediction.ah_margin_surface import select_price_aware_ah

    result = select_price_aware_ah(
        _margin_distribution(),
        _odds(),
        min_edge=0.0,
        min_expected_profit=0.0,
    )

    assert result["used_for_final_prediction"] is False
    assert result["production_write"] is False
    assert result["best_candidate"] is not None
    assert result["best_candidate"]["quote_bound"] is True
    assert result["best_candidate"]["raw_odds"] in {2.10, 1.75, 2.40, 1.55}
    assert all(candidate["quote_bound"] for candidate in result["candidates"])


def test_price_aware_selector_does_not_treat_interpolation_as_executable():
    from backend.core.prediction.ah_margin_surface import select_price_aware_ah

    result = select_price_aware_ah(
        _margin_distribution(),
        {
            "spreads": {"line": -0.25, "implied_home": 0.46, "implied_away": 0.54},
            "spreads_lines": [],
        },
        min_edge=0.0,
        min_expected_profit=-1.0,
    )

    assert result["best_candidate"] is None
    assert result["ineligible_reasons"] == {"RAW_ODDS_NOT_BOUND": 1}


def test_target_matched_selector_supports_deep_exact_ladder_lines():
    from backend.core.prediction.ah_margin_surface import select_target_matched_exact_ah

    result = select_target_matched_exact_ah(
        _margin_distribution(),
        {
            "spreads_lines": [
                {
                    "line": -2.25,
                    "home": 4.20,
                    "away": 1.24,
                    "implied_home": 0.23,
                    "implied_away": 0.77,
                }
            ]
        },
        side="Home",
        target_line=-2.25,
    )

    assert result["best_candidate"] is not None
    assert result["best_candidate"]["line"] == -2.25
    assert result["metadata"]["quote_policy"] == "exact_ladder_or_main_quote"


def test_target_matched_selector_uses_standalone_main_quote():
    from backend.core.prediction.ah_margin_surface import select_target_matched_exact_ah

    result = select_target_matched_exact_ah(
        _margin_distribution(),
        {
            "spreads": {
                "line": -0.25,
                "home": 2.10,
                "away": 1.75,
                "implied_home": 0.46,
                "implied_away": 0.54,
            },
            "spreads_lines": [],
        },
        side="Home",
        target_line=-0.25,
    )

    assert result["best_candidate"] is not None
    assert result["best_candidate"]["line"] == -0.25
    assert result["best_candidate"]["raw_odds"] == 2.10


def test_target_matched_selector_falls_back_only_to_shallower_same_sign_quote():
    """Quote availability must not deepen or reverse the production contract."""
    from backend.core.prediction.ah_margin_surface import select_target_matched_exact_ah

    result = select_target_matched_exact_ah(
        _margin_distribution(),
        {
            "spreads_lines": [
                {"line": -0.50, "home": 1.90, "away": 1.95, "implied_home": 0.51, "implied_away": 0.49},
                {"line": -1.25, "home": 2.30, "away": 1.60, "implied_home": 0.41, "implied_away": 0.59},
            ]
        },
        side="Home",
        target_line=-0.75,
        max_abs_line=0.75,
        require_target_sign=True,
        require_shallower_fallback=True,
    )

    assert result["best_candidate"]["line"] == -0.50
    assert result["selection_status"] == "FALLBACK_QUOTED"
    assert result["policy_rejections"] == {"OUTSIDE_DEPTH_CAP": 1}


def test_target_matched_selector_rejects_deeper_zero_and_disallowed_only_ladders():
    from backend.core.prediction.ah_margin_surface import select_target_matched_exact_ah

    deeper = select_target_matched_exact_ah(
        _margin_distribution(),
        {"spreads_lines": [{"line": -0.75, "home": 2.00, "away": 1.80, "implied_home": 0.47, "implied_away": 0.53}]},
        side="Home",
        target_line=-0.50,
        max_abs_line=0.75,
        require_target_sign=True,
        require_shallower_fallback=True,
    )
    zero = select_target_matched_exact_ah(
        _margin_distribution(),
        {"spreads_lines": [{"line": 0.0, "home": 1.85, "away": 2.05, "implied_home": 0.53, "implied_away": 0.47}]},
        side="Home",
        target_line=-0.25,
        max_abs_line=0.75,
        require_target_sign=True,
        require_shallower_fallback=True,
    )
    too_deep = select_target_matched_exact_ah(
        _margin_distribution(),
        {"spreads_lines": [{"line": -1.25, "home": 2.30, "away": 1.60, "implied_home": 0.41, "implied_away": 0.59}]},
        side="Home",
        target_line=-0.75,
        max_abs_line=0.75,
        require_target_sign=True,
        require_shallower_fallback=True,
    )

    assert deeper["best_candidate"] is None
    assert deeper["selection_status"] == "NO_ALLOWED_QUOTE"
    assert deeper["policy_rejections"] == {"DEEPER_THAN_TARGET": 1}
    assert zero["best_candidate"] is None
    assert zero["selection_status"] == "NO_ALLOWED_QUOTE"
    assert zero["policy_rejections"] == {"ZERO_LINE_FORBIDDEN": 1}
    assert too_deep["best_candidate"] is None
    assert too_deep["selection_status"] == "NO_ALLOWED_QUOTE"
    assert too_deep["policy_rejections"] == {"OUTSIDE_DEPTH_CAP": 1}


def test_target_matched_selector_allows_deep_nt_exception_cap():
    from backend.core.prediction.ah_margin_surface import select_target_matched_exact_ah

    result = select_target_matched_exact_ah(
        _margin_distribution(),
        {"spreads_lines": [{"line": -1.25, "home": 2.30, "away": 1.60, "implied_home": 0.41, "implied_away": 0.59}]},
        side="Home",
        target_line=-1.25,
        max_abs_line=2.75,
        require_target_sign=True,
        require_shallower_fallback=True,
    )

    assert result["best_candidate"]["line"] == -1.25
    assert result["selection_status"] == "TARGET_QUOTED"
    assert result["metadata"]["max_abs_line"] == 2.75


def test_shadow_probability_engine_exposes_full_margin_surface():
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2

    result = build_shadow_probabilities_v2(
        1.35,
        0.85,
        match_context={"is_nt": False, "is_cup": False, "league": "Test League"},
    )

    assert result["margin_distribution"]
    assert sum(result["margin_distribution"].values()) == pytest.approx(1.0, abs=0.015)
    assert result["metadata"]["margin_surface"] == "full_score_matrix"
