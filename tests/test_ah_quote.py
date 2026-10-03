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


# ── plafon devig refund-aware (audit 2026-09-29) ─────────────────────────────

def test_ceiling_for_half_line_is_still_one_over_odds():
    from backend.core.ah_quote import implied_cover_ceiling

    assert implied_cover_ceiling(3.0, -0.5) == 1.0 / 3.0
    assert implied_cover_ceiling(1.95, +0.5) == 1.0 / 1.95


def test_ceiling_for_quarter_line_admits_refund_effective_cover():
    from backend.core.ah_quote import implied_cover_ceiling

    # Contoh audit: odds 3,00 pada −0,25 → plafon > 35,42% > 1/3.
    ceiling = implied_cover_ceiling(3.0, -0.25)
    assert ceiling > 0.3542 > 1.0 / 3.0
    # Simetri: −0,25 dan +0,25 berbagi plafon yang sama.
    assert implied_cover_ceiling(3.0, +0.25) == ceiling


def test_ceiling_for_integer_line_admits_push_refund():
    from backend.core.ah_quote import implied_cover_ceiling

    assert implied_cover_ceiling(3.0, -1.0) > 1.0 / 3.0
    assert implied_cover_ceiling(3.0, +2.0) > 1.0 / 3.0


def test_ceiling_equals_one_over_odds_below_two():
    """Di bawah odds 2, `1/odds` sudah batas yang benar — tanpa headroom."""
    from backend.core.ah_quote import implied_cover_ceiling

    for odds in (1.5, 1.8, 1.95, 1.999):
        assert implied_cover_ceiling(odds, -0.25) == 1.0 / odds
        assert implied_cover_ceiling(odds, -1.0) == 1.0 / odds


def test_ceiling_never_reaches_one():
    from backend.core.ah_quote import implied_cover_ceiling

    for odds in (1.05, 1.1, 1.3, 2.0):
        assert implied_cover_ceiling(odds, -0.25) < 1.0


def _valid_quote_summary(odds, implied):
    return {
        "spreads": None,
        "spreads_lines": [
            {"line": -0.25, "home": odds, "away": 1.4, "implied_home": implied, "implied_away": round(1 - implied, 4)}
        ],
    }


def test_refund_effective_cover_is_published_not_rejected():
    """Nilai sah pada kontrak refund harus lolos (dulu ditolak `implied <= 1/odds`)."""
    from backend.services.ah_forward_evaluation_service import _exact_ah_quote

    out = _exact_ah_quote(_valid_quote_summary(3.0, 0.3542), "Home", -0.25)
    assert out is not None
    assert out["devig_implied"] == 0.3542


def test_impossible_effective_cover_is_still_rejected():
    from backend.services.ah_forward_evaluation_service import _exact_ah_quote

    # 0,99 mustahil sebagai effective cover di odds 3,00 (plafon 0,375).
    out = _exact_ah_quote(_valid_quote_summary(3.0, 0.99), "Home", -0.25)
    assert out is not None
    assert out["devig_implied"] is None

