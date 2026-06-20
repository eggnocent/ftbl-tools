"""Tests for graph shadow lambda integration (Phase 2).

Verifies that:
- shadow lambda computation does not affect the legacy production path
- shadow lambda is never applied to final predictions
- all components behave correctly across NT and club match scenarios
"""
import pytest
from unittest.mock import patch


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_full_graph_features(
    is_nt=True,
    home_rank=6, away_rank=83,
    home_xg=None, away_xg=None,
    home_xga=None, away_xga=None,
    condition="neutral_blend",
    shadow_allowed=True,
    production_allowed=False,
):
    return {
        "match": {"is_national_team_match": is_nt, "is_neutral_or_tournament_context": is_nt},
        "team_strength": {
            "home": {"xg_per_match": home_xg, "xga_per_match": home_xga, "apps": 10, "provider_confidence": 0.8},
            "away": {"xg_per_match": away_xg, "xga_per_match": away_xga, "apps": 10, "provider_confidence": 0.8},
        },
        "team_stats_condition": {
            "home": {"selected_condition": condition, "apps_available_venue": 8 if condition == "home" else None},
            "away": {"selected_condition": "away" if condition == "home" else condition,
                     "apps_available_venue": 7 if condition == "home" else None},
        },
        "national_team_context": {
            "is_national_team_match": is_nt,
            "home_fifa_rank": home_rank if is_nt else None,
            "away_fifa_rank": away_rank if is_nt else None,
            "fifa_rank_gap": (home_rank - away_rank) if is_nt else None,
            "home_fifa_tier": "top10",
            "away_fifa_tier": "51-100",
        },
        "manager_context": {
            "home": {"manager_name": "Manager A", "profile_available": False},
            "away": {"manager_name": "Manager B", "profile_available": False},
        },
        "player_context": {
            "prediction_stats": {
                "shadow_allowed": shadow_allowed,
                "production_allowed": production_allowed,
                "joined_season_stats": 21,
                "provider_exact_coverage": 0.0,
                "heuristic_coverage": 1.0,
            }
        },
        "odds_context": {"bookmaker": "1xBet"},
    }


# ── Prediction math protection ────────────────────────────────────────────────

def test_shadow_lambda_not_in_production_path():
    """build_lambda_trace must never be called from production prediction math."""
    from backend.core.prediction import lambda_trace as lt_module
    import backend.core.math.ensemble as ens
    import inspect
    # ensemble.py should not import lambda_trace
    src = inspect.getsource(ens)
    assert "lambda_trace" not in src, "lambda_trace must not be imported in ensemble.py"


def test_shadow_lambda_not_in_market_service():
    """market_service.py must not import lambda_trace."""
    import backend.services.market_service as ms
    import inspect
    src = inspect.getsource(ms)
    assert "lambda_trace" not in src


def test_shadow_lambda_not_in_llm_service():
    """llm_service.py must not import lambda_trace (shadow runs after)."""
    import backend.services.llm_service as ls
    import inspect
    src = inspect.getsource(ls)
    assert "lambda_trace" not in src


def test_graph_shadow_not_used_for_final():
    """graph_shadow.used_for_final_prediction must always be False."""
    from backend.core.prediction.lambda_trace import build_lambda_trace
    gf = _make_full_graph_features()
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=1.5,
        legacy_lambda_away=1.0,
        graph_features=gf,
    )
    assert trace["used_for_final_prediction"] is False
    assert trace["graph_shadow"]["used_for_final_prediction"] is False


# ── NT match scenarios ─────────────────────────────────────────────────────────

def test_nt_neutral_blend_no_venue_boost():
    from backend.core.prediction.lambda_trace import build_lambda_trace, _venue_condition_component
    gf = _make_full_graph_features(is_nt=True)
    comp = _venue_condition_component(gf)
    assert comp["reason"] == "neutral_blend_no_venue_boost"
    assert comp["home_adjustment_pct"] == 0.0
    assert comp["away_adjustment_pct"] == 0.0


def test_nt_fifa_rank_enabled():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    gf = _make_full_graph_features(is_nt=True, home_rank=1, away_rank=100)
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=1.3,
        legacy_lambda_away=1.3,
        graph_features=gf,
    )
    fifa = next(c for c in trace["components"] if c["name"] == "fifa_ranking_signal")
    assert fifa["enabled"] is True
    assert fifa["home_adjustment_pct"] > 0  # home rank much stronger


def test_nt_xg_null_disables_team_strength():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    gf = _make_full_graph_features(is_nt=True, home_xg=None, away_xg=None)
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=1.3,
        legacy_lambda_away=1.3,
        graph_features=gf,
    )
    ts = next(c for c in trace["components"] if c["name"] == "team_strength_signal")
    assert ts["enabled"] is False


def test_nt_manager_trace_only():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    gf = _make_full_graph_features(is_nt=True)
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=1.3,
        legacy_lambda_away=1.3,
        graph_features=gf,
    )
    mgr = next(c for c in trace["components"] if c["name"] == "manager_context_signal")
    assert mgr["enabled"] is False
    assert mgr["home_adjustment_pct"] == 0.0


def test_nt_player_shadow_no_lambda_change():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    gf = _make_full_graph_features(is_nt=True, shadow_allowed=True, production_allowed=False)
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=1.3,
        legacy_lambda_away=1.3,
        graph_features=gf,
    )
    pl = next(c for c in trace["components"] if c["name"] == "player_shadow_signal")
    assert pl["enabled"] is False
    assert pl["home_adjustment_pct"] == 0.0
    assert pl["production_allowed"] is False


# ── Club match scenarios ───────────────────────────────────────────────────────

def test_club_fifa_disabled():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    gf = _make_full_graph_features(is_nt=False)
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=1.5,
        legacy_lambda_away=1.2,
        graph_features=gf,
    )
    fifa = next(c for c in trace["components"] if c["name"] == "fifa_ranking_signal")
    assert fifa["enabled"] is False
    assert fifa["reason"] == "not_national_team_match"


def test_club_team_strength_with_xg():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    gf = _make_full_graph_features(
        is_nt=False, condition="home",
        home_xg=1.9, home_xga=0.9,
        away_xg=1.1, away_xga=1.5,
    )
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=1.5,
        legacy_lambda_away=1.1,
        graph_features=gf,
    )
    ts = next(c for c in trace["components"] if c["name"] == "team_strength_signal")
    assert ts["enabled"] is True
    # Home has strong attack vs away's weak defense → positive home adjustment
    assert ts["home_adjustment_pct"] >= 0.0


# ── Post-kickoff player guard ─────────────────────────────────────────────────

def test_post_kickoff_player_blocked():
    """When production_allowed=False, player shadow must not adjust λ regardless."""
    from backend.core.prediction.lambda_trace import _player_shadow_component
    gf = _make_full_graph_features(shadow_allowed=False, production_allowed=False)
    comp = _player_shadow_component(gf)
    assert comp["enabled"] is False
    assert comp["home_adjustment_pct"] == 0.0
    assert comp["production_allowed"] is False


# ── Odds staleness does not block trace ───────────────────────────────────────

def test_stale_odds_does_not_block_lambda_trace():
    """Lambda trace should work even when odds are stale."""
    from backend.core.prediction.lambda_trace import build_lambda_trace
    gf = _make_full_graph_features()
    gf["odds_context"] = {"bookmaker": "1xBet", "is_stale": True, "ready_for_market_selection": False}
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=1.3,
        legacy_lambda_away=1.3,
        graph_features=gf,
    )
    assert "mode" in trace
    assert trace["used_for_final_prediction"] is False


# ── Shadow probability sanity ─────────────────────────────────────────────────

def test_shadow_probabilities_plausible():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    gf = _make_full_graph_features(is_nt=True, home_rank=1, away_rank=100)
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=2.0,
        legacy_lambda_away=0.8,
        graph_features=gf,
        include_shadow_probabilities=True,
    )
    sprobs = trace["graph_shadow_probabilities"]
    lprobs = trace["legacy_probabilities"]
    # Strong home advantage → home win most likely
    assert sprobs["home_win"] > sprobs["away_win"]
    assert lprobs["home_win"] > lprobs["away_win"]
    # Delta is small (FIFA cap)
    pd = trace["probability_delta"]
    assert abs(pd["home_win"]) < 0.15
    assert abs(pd["away_win"]) < 0.15


# ── Real DB integration ────────────────────────────────────────────────────────

@pytest.mark.integration
def test_real_db_shadow_lambda_four_matches():
    """Run shadow lambda for 4 WC matches."""
    from backend.models.database import SessionLocal
    from backend.core.prediction.feature_builder import build_prediction_features
    from backend.core.prediction.lambda_trace import build_lambda_trace

    db = SessionLocal()
    cases = [
        (15796, "Brazil", "Haiti",       1.40, 0.90),
        (15789, "Uzbekistan", "Colombia", 1.10, 1.25),
        (15786, "Portugal", "Congo DR",  1.60, 0.85),
        (15787, "England", "Croatia",    1.35, 1.10),
    ]
    try:
        for mid, home, away, lam_h, lam_a in cases:
            gf = build_prediction_features(db, mid, mode="snapshot")
            trace = build_lambda_trace(
                match_id=mid,
                legacy_lambda_home=lam_h,
                legacy_lambda_away=lam_a,
                graph_features=gf,
                include_shadow_probabilities=True,
            )
            assert trace["mode"] == "shadow"
            assert trace["used_for_final_prediction"] is False
            assert trace["legacy"]["lambda_home"] == lam_h
            # Shadow within ±15%
            sh = trace["graph_shadow"]["lambda_home"]
            sa = trace["graph_shadow"]["lambda_away"]
            assert abs(sh - lam_h) / lam_h <= 0.15 + 1e-6
            assert abs(sa - lam_a) / lam_a <= 0.15 + 1e-6
            # 5 components
            assert len(trace["components"]) == 5
            # FIFA enabled (NT)
            fifa = next(c for c in trace["components"] if c["name"] == "fifa_ranking_signal")
            assert fifa["enabled"] is True
            # Player trace only
            pl = next(c for c in trace["components"] if c["name"] == "player_shadow_signal")
            assert pl["home_adjustment_pct"] == 0.0
    finally:
        db.close()
