"""Executable Asian Handicap quote contract."""


def test_exact_home_line_returns_executable_quote():
    from backend.core.ah_quote import resolve_ah_quote

    quote = resolve_ah_quote(
        "Home",
        -0.25,
        None,
        [
            {
                "line": -0.25,
                "home": 1.95,
                "away": 1.95,
                "implied_home": 0.5128,
                "implied_away": 0.4872,
            }
        ],
    )

    assert quote == {
        "line": -0.25,
        "raw_odds": 1.95,
        "implied_prob": 0.5128,
        "source": "exact_ladder",
        "executable": True,
    }


def test_away_line_uses_mirrored_home_perspective_quote():
    from backend.core.ah_quote import resolve_ah_quote

    quote = resolve_ah_quote(
        "Away",
        +0.25,
        None,
        [
            {
                "line": -0.25,
                "home": 1.82,
                "away": 2.08,
                "implied_home": 0.54,
                "implied_away": 0.46,
            }
        ],
    )

    assert quote == {
        "line": -0.25,
        "raw_odds": 2.08,
        "implied_prob": 0.46,
        "source": "exact_ladder",
        "executable": True,
    }


def test_missing_exact_line_never_interpolates_or_clamps_into_execution():
    from backend.core.ah_quote import resolve_ah_quote

    quote = resolve_ah_quote(
        "Home",
        -0.25,
        None,
        [
            {"line": -0.5, "home": 1.80, "away": 2.10, "implied_home": 0.55, "implied_away": 0.45},
            {"line": 0.0, "home": 1.65, "away": 2.30, "implied_home": 0.60, "implied_away": 0.40},
        ],
    )

    assert quote == {
        "line": -0.25,
        "raw_odds": None,
        "implied_prob": None,
        "source": "missing",
        "executable": False,
    }


def test_exact_main_quote_is_executable_when_ladder_is_unavailable():
    from backend.core.ah_quote import resolve_ah_quote

    quote = resolve_ah_quote(
        "Home",
        -0.5,
        {
            "line": -0.5,
            "home": 1.90,
            "away": 2.00,
            "implied_home": 0.526,
            "implied_away": 0.474,
        },
        [],
    )

    assert quote == {
        "line": -0.5,
        "raw_odds": 1.90,
        "implied_prob": 0.526,
        "source": "exact_main",
        "executable": True,
    }


def test_float_artifact_on_a_quarter_line_is_still_the_same_contract():
    from backend.core.ah_quote import resolve_ah_quote

    quote = resolve_ah_quote(
        "Home",
        -0.25,
        None,
        [{"line": -0.2500000001, "home": 1.91, "away": 2.01, "implied_home": 0.526, "implied_away": 0.474}],
    )

    assert quote["executable"] is True
    assert quote["line"] == -0.25


def test_nearby_non_quarter_line_is_not_an_exact_ah_contract():
    from backend.core.ah_quote import resolve_ah_quote

    quote = resolve_ah_quote(
        "Home",
        -0.25,
        None,
        [{"line": -0.241, "home": 1.91, "away": 2.01, "implied_home": 0.526, "implied_away": 0.474}],
    )

    assert quote["executable"] is False
    assert quote["source"] == "missing"


def test_non_quarter_selection_is_not_executable():
    from backend.core.ah_quote import resolve_ah_quote

    quote = resolve_ah_quote(
        "Home",
        -0.24,
        None,
        [{"line": -0.25, "home": 1.91, "away": 2.01, "implied_home": 0.526, "implied_away": 0.474}],
    )

    assert quote["executable"] is False
    assert quote["line"] is None


def test_non_finite_odds_cannot_become_an_executable_quote():
    from backend.core.ah_quote import resolve_ah_quote

    quote = resolve_ah_quote(
        "Home",
        -0.25,
        None,
        [{"line": -0.25, "home": float("inf"), "away": 2.01, "implied_home": 0.526, "implied_away": 0.474}],
    )

    assert quote["executable"] is False
