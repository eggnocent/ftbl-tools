"""Regression tests for the Feb-2026 pipeline audit fixes.

Three independent defects, three focused regression suites:

1. ``lambda_computer.compute_legacy_lambda`` drifted from production because it
   replicated only the unguarded legacy DC blend while ``llm_service`` applies
   ``guard_dc_lambdas`` (DC_LEAGUE_GUARD_MODE=on) + the DC-NT adaptive weight.
2. The cross-market narrow cap (0.57) was not registered in
   ``_post_platt_market_caps``, so Platt stretched it back up.
3. ``_get_enriched_stats`` never mapped four Sofascore columns that the prompt
   formatter already reads, so thousands of scraped rows never reached the LLM.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.models.database import Base, TeamStats


# ── Fix #1: lambda_computer DC guard parity ────────────────────────────────────

def test_lambda_computer_applies_dc_guard_when_on(monkeypatch):
    """mode=on → compute_legacy_lambda must equal guard_dc_lambdas output."""
    import backend.core.math.dc_ratings as dc_ratings
    monkeypatch.setattr(dc_ratings, "DC_LEAGUE_GUARD_MODE", "on")
    from backend.core.prediction.lambda_computer import compute_legacy_lambda

    home = {"adj_lambda": 1.5, "dc_lambda": 2.0, "dc_blend_w": 0.5,
            "dc_source": "league", "dc_apps": 10}
    away = {"adj_lambda": 1.0, "dc_lambda": 0.7, "dc_blend_w": 0.5,
            "dc_source": "league", "dc_apps": 10}

    lam_h, lam_a, meta = compute_legacy_lambda(home, away, "Premier League")

    dc_step = next(s for s in meta["steps"] if s["name"] == "dc_ratings_blend")
    base_h, base_a = dc_step["home_before"], dc_step["away_before"]
    gh, ga, _ = dc_ratings.guard_dc_lambdas(base_h, base_a, 2.0, 0.7, 10, 10, 0.5)

    assert lam_h == pytest.approx(gh, abs=1e-3)
    assert lam_a == pytest.approx(ga, abs=1e-3)
    # Guard actually differs from the unguarded legacy blend for these inputs.
    legacy_h = round((1 - 0.5) * base_h + 0.5 * 2.0, 3)
    legacy_a = round((1 - 0.5) * base_a + 0.5 * 0.7, 3)
    assert (lam_h, lam_a) != (legacy_h, legacy_a)


def test_lambda_computer_shadow_mode_keeps_legacy_blend(monkeypatch):
    """mode=shadow (default) → legacy unguarded blend preserved (no fork)."""
    import backend.core.math.dc_ratings as dc_ratings
    monkeypatch.setattr(dc_ratings, "DC_LEAGUE_GUARD_MODE", "shadow")
    from backend.core.prediction.lambda_computer import compute_legacy_lambda

    home = {"adj_lambda": 1.5, "dc_lambda": 2.0, "dc_blend_w": 0.5,
            "dc_source": "league", "dc_apps": 10}
    away = {"adj_lambda": 1.0, "dc_lambda": 0.7, "dc_blend_w": 0.5,
            "dc_source": "league", "dc_apps": 10}

    lam_h, lam_a, meta = compute_legacy_lambda(home, away, "Premier League")
    dc_step = next(s for s in meta["steps"] if s["name"] == "dc_ratings_blend")
    base_h, base_a = dc_step["home_before"], dc_step["away_before"]

    assert lam_h == pytest.approx(round((1 - 0.5) * base_h + 0.5 * 2.0, 3), abs=1e-3)
    assert lam_a == pytest.approx(round((1 - 0.5) * base_a + 0.5 * 0.7, 3), abs=1e-3)


def test_lambda_computer_nt_adaptive_weight_extreme_gap():
    """dc_source=nt with extreme cross-confed gap → weight bumped (production parity)."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda

    # dc ratio = 3.0/0.6 = 5.0 → +0.15 weight (0.5 → 0.65).
    home = {"adj_lambda": 1.5, "dc_lambda": 3.0, "dc_blend_w": 0.5, "dc_source": "nt"}
    away = {"adj_lambda": 1.0, "dc_lambda": 0.6, "dc_blend_w": 0.5, "dc_source": "nt"}

    _, _, meta = compute_legacy_lambda(home, away, "FIFA World Cup")
    dc_step = next(s for s in meta["steps"] if s["name"] == "dc_ratings_blend")
    assert dc_step["dc_w"] == pytest.approx(0.65, abs=1e-3)


# ── Fix #3: _get_enriched_stats maps dormant Sofascore columns ────────────────

@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def test_enriched_stats_maps_extended_sofascore_columns(db):
    """Scraped sc_* columns must reach the stats dict consumed by the formatter."""
    from backend.services.prediction_service import PredictionService

    db.add(TeamStats(
        team_name="Test United",
        league="Championship",
        season="2025-2026",
        matches_played=30,
        avg_goals_for=1.4,
        avg_goals_against=1.2,
        xg_per_match=1.3,
        xga_per_match=1.2,
        sc_free_kicks_pm=3.5,
        sc_clearances_off_line=2,
        sc_last_man_tackles=4,
        sc_ground_duels_won_pct=55.0,
    ))
    db.commit()

    svc = PredictionService(db, model="test-model")
    d = svc._get_enriched_stats("Test United", "Championship")

    assert d["sc_free_kicks_pm"] == pytest.approx(3.5)
    assert d["sc_clearances_off_line"] == 2
    assert d["sc_last_man_tackles"] == 4
    assert d["sc_ground_duels_won_pct"] == pytest.approx(55.0)


# ── Fix #2: cross-market narrow cap survives Platt ────────────────────────────

def _cross_market_narrow_scenario():
    from backend.services.market_service import _python_select_markets

    return _python_select_markets(
        poisson_data={
            "p1x2": {"home": 45.0, "draw": 28.0, "away": 27.0},
            "p_btts": {"yes": 70.0},
            "ou_table": {"2.5": 50.0},   # only line → best_ou_line stays "2.5"
            "at_table": {}, "ah_table": {}, "eu_table": {},
            "lambda_home": 1.2, "lambda_away": 1.2,   # lam_sum 2.4 → Under
            "expected_margin": 0.1,
            "top_scores": [{"score": "1-1", "prob_pct": 12.0}],
            "p_1_1_pct": 12.0,
        },
        market_odds=None,
        h2h=[],
        turn1_verdict="",
        home_team="TeamA",
        away_team="TeamB",
        match_league="Championship",
        n_home_matches=30,
        n_away_matches=30,
        home_xga_pm=1.5,
        away_xga_pm=1.5,
        ou_probability_policy="legacy_diagnostic",
        ou_disabled_rules=("xga", "dci", "h2h", "gap", "pl_redirect"),
    )


def test_cross_market_narrow_cap_survives_platt():
    """BTTS Yes + Under 2.5 with P(1-1)>=8% → conf capped 0.57 even post-Platt."""
    res = _cross_market_narrow_scenario()
    ou = res["over_under"]
    btts = res["btts"]

    # Scenario must actually reach the narrow cap: BTTS=Yes, O/U=Under 2.5.
    assert btts["prediction"] == "Yes"
    assert ou["prediction"] == "Under"
    assert ou["line"] == "2.5"

    assert ou["confidence"] <= 0.57 + 1e-9, ou
    assert btts["confidence"] <= 0.57 + 1e-9, btts
