"""Tests for build_lambda_trace (Phase 2 — shadow only)."""
import pytest
from backend.core.prediction.lambda_trace import (
    build_lambda_trace,
    _team_strength_component,
    _venue_condition_component,
    _fifa_ranking_component,
    _manager_context_component,
    _player_shadow_component,
    _shadow_probabilities,
    _CAP_TOTAL,
)


# ── Fixtures ──────────────────────────────────────────────────────────────────

def _nt_graph_features(home_rank=6, away_rank=83):
    """Graph features for a neutral NT match (WC)."""
    return {
        "match": {
            "is_national_team_match": True,
            "is_neutral_or_tournament_context": True,
        },
        "team_strength": {
            "home": {"xg_per_match": None, "xga_per_match": None, "apps": None, "provider_confidence": None},
            "away": {"xg_per_match": None, "xga_per_match": None, "apps": None, "provider_confidence": None},
        },
        "team_stats_condition": {
            "home": {"selected_condition": "neutral_blend", "reason": "FULLY_NEUTRAL_TOURNAMENT", "apps_available_venue": None},
            "away": {"selected_condition": "neutral_blend", "reason": "FULLY_NEUTRAL_TOURNAMENT", "apps_available_venue": None},
        },
        "national_team_context": {
            "is_national_team_match": True,
            "home_fifa_rank": home_rank,
            "away_fifa_rank": away_rank,
            "fifa_rank_gap": home_rank - away_rank,
            "home_fifa_tier": "top10",
            "away_fifa_tier": "51-100",
        },
        "manager_context": {
            "home": {"manager_name": "Carlo Ancelotti", "profile_available": False},
            "away": {"manager_name": "Sebastien Migné", "profile_available": False},
        },
        "player_context": {
            "prediction_stats": {
                "shadow_allowed": True,
                "production_allowed": False,
                "joined_season_stats": 21,
                "provider_exact_coverage": 0.0,
                "heuristic_coverage": 1.0,
            }
        },
        "odds_context": {"bookmaker": "1xBet"},
    }


def _club_graph_features_with_xg():
    return {
        "match": {"is_national_team_match": False},
        "team_strength": {
            "home": {"xg_per_match": 1.8, "xga_per_match": 1.0, "apps": 15, "provider_confidence": 0.9},
            "away": {"xg_per_match": 1.2, "xga_per_match": 1.4, "apps": 15, "provider_confidence": 0.85},
        },
        "team_stats_condition": {
            "home": {"selected_condition": "home", "apps_available_venue": 8},
            "away": {"selected_condition": "away", "apps_available_venue": 7},
        },
        "national_team_context": {"is_national_team_match": False},
        "manager_context": {
            "home": {"manager_name": "Pep Guardiola", "profile_available": False},
            "away": {"manager_name": "Mikel Arteta", "profile_available": False},
        },
        "player_context": {
            "prediction_stats": {
                "shadow_allowed": True,
                "production_allowed": False,
                "joined_season_stats": 18,
                "provider_exact_coverage": 0.0,
                "heuristic_coverage": 0.9,
            }
        },
        "odds_context": {"bookmaker": "1xBet"},
    }


# ── Core structure tests ───────────────────────────────────────────────────────

def test_lambda_trace_returns_required_keys():
    gf = _nt_graph_features()
    trace = build_lambda_trace(
        match_id=15796,
        legacy_lambda_home=1.42,
        legacy_lambda_away=0.91,
        graph_features=gf,
    )
    assert "mode" in trace
    assert "legacy" in trace
    assert "graph_shadow" in trace
    assert "delta" in trace
    assert "components" in trace
    assert "warnings" in trace


def test_lambda_trace_mode_is_shadow():
    gf = _nt_graph_features()
    trace = build_lambda_trace(
        match_id=15796,
        legacy_lambda_home=1.42,
        legacy_lambda_away=0.91,
        graph_features=gf,
    )
    assert trace["mode"] == "shadow"
    assert trace["used_for_final_prediction"] is False


def test_legacy_lambda_preserved():
    """Legacy lambda must pass through unchanged."""
    gf = _nt_graph_features()
    trace = build_lambda_trace(
        match_id=15796,
        legacy_lambda_home=1.42,
        legacy_lambda_away=0.91,
        graph_features=gf,
    )
    assert trace["legacy"]["lambda_home"] == 1.42
    assert trace["legacy"]["lambda_away"] == 0.91
    assert trace["legacy"]["source"] == "legacy_pipeline"
    assert trace["legacy"]["has_legacy"] is True


def test_graph_shadow_not_used_for_final():
    gf = _nt_graph_features()
    trace = build_lambda_trace(
        match_id=15796,
        legacy_lambda_home=1.42,
        legacy_lambda_away=0.91,
        graph_features=gf,
    )
    assert trace["graph_shadow"]["used_for_final_prediction"] is False


def test_five_components_present():
    gf = _nt_graph_features()
    trace = build_lambda_trace(
        match_id=15796,
        legacy_lambda_home=1.42,
        legacy_lambda_away=0.91,
        graph_features=gf,
    )
    names = {c["name"] for c in trace["components"]}
    assert "team_strength_signal" in names
    assert "venue_condition_signal" in names
    assert "fifa_ranking_signal" in names
    assert "manager_context_signal" in names
    assert "player_shadow_signal" in names


# ── Team strength component ───────────────────────────────────────────────────

def test_team_strength_disabled_when_no_xg():
    comp = _team_strength_component({"team_strength": {
        "home": {"xg_per_match": None, "xga_per_match": None},
        "away": {"xg_per_match": None, "xga_per_match": None},
    }})
    assert comp["enabled"] is False
    assert comp["reason"] == "insufficient_team_strength_fields"
    assert comp["home_adjustment_pct"] == 0.0
    assert comp["away_adjustment_pct"] == 0.0


def test_team_strength_enabled_with_xg():
    comp = _team_strength_component(_club_graph_features_with_xg())
    assert comp["enabled"] is True
    assert abs(comp["home_adjustment_pct"]) <= 0.05
    assert abs(comp["away_adjustment_pct"]) <= 0.05


def test_team_strength_cap_applied():
    """Even extreme xG delta should not exceed ±5%."""
    gf = {"team_strength": {
        "home": {"xg_per_match": 5.0, "xga_per_match": 0.1},
        "away": {"xg_per_match": 0.1, "xga_per_match": 5.0},
    }}
    comp = _team_strength_component(gf)
    assert abs(comp["home_adjustment_pct"]) <= 0.05 + 1e-9
    assert abs(comp["away_adjustment_pct"]) <= 0.05 + 1e-9


# ── Venue condition component ──────────────────────────────────────────────────

def test_venue_condition_neutral_blend_no_boost():
    gf = _nt_graph_features()
    comp = _venue_condition_component(gf)
    assert comp["home_adjustment_pct"] == 0.0
    assert comp["away_adjustment_pct"] == 0.0
    assert comp["reason"] == "neutral_blend_no_venue_boost"


def test_venue_condition_club_home_with_split():
    gf = _club_graph_features_with_xg()
    comp = _venue_condition_component(gf)
    assert abs(comp["home_adjustment_pct"]) <= 0.03
    assert abs(comp["away_adjustment_pct"]) <= 0.03


# ── FIFA ranking component ─────────────────────────────────────────────────────

def test_fifa_ranking_enabled_for_nt():
    gf = _nt_graph_features(home_rank=6, away_rank=83)
    comp = _fifa_ranking_component(gf)
    assert comp["enabled"] is True
    assert comp["name"] == "fifa_ranking_signal"
    # home stronger → home_adj should be positive (home advantage from rank gap)
    assert comp["home_adjustment_pct"] >= 0.0
    assert comp["away_adjustment_pct"] <= 0.0


def test_fifa_ranking_disabled_for_club():
    gf = _club_graph_features_with_xg()
    comp = _fifa_ranking_component(gf)
    assert comp["enabled"] is False
    assert comp["reason"] == "not_national_team_match"
    assert comp["home_adjustment_pct"] == 0.0


def test_fifa_ranking_disabled_when_rank_missing():
    gf = _nt_graph_features()
    gf["national_team_context"]["home_fifa_rank"] = None
    comp = _fifa_ranking_component(gf)
    assert comp["enabled"] is False
    assert comp["reason"] == "fifa_rank_missing"


def test_fifa_ranking_cap():
    """Even extreme rank gap should not exceed ±4%."""
    gf = _nt_graph_features(home_rank=1, away_rank=200)
    comp = _fifa_ranking_component(gf)
    assert abs(comp["home_adjustment_pct"]) <= 0.04 + 1e-9
    assert abs(comp["away_adjustment_pct"]) <= 0.04 + 1e-9


# ── Manager context component ──────────────────────────────────────────────────

def test_manager_context_trace_only():
    gf = _nt_graph_features()
    comp = _manager_context_component(gf)
    assert comp["enabled"] is False
    assert comp["reason"] == "manager_profile_context_trace_only"
    assert comp["home_adjustment_pct"] == 0.0
    assert comp["away_adjustment_pct"] == 0.0
    assert comp["home_manager"] == "Carlo Ancelotti"


# ── Player shadow component ────────────────────────────────────────────────────

def test_player_shadow_no_lambda_adjustment():
    gf = _nt_graph_features()
    comp = _player_shadow_component(gf)
    assert comp["enabled"] is False
    assert comp["reason"] == "player_features_shadow_only"
    assert comp["home_adjustment_pct"] == 0.0
    assert comp["away_adjustment_pct"] == 0.0
    assert comp["shadow_allowed"] is True
    assert comp["production_allowed"] is False


def test_player_shadow_blocked_production_stays_zero():
    """Even if production_allowed=False, component must not adjust λ."""
    gf = _nt_graph_features()
    gf["player_context"]["prediction_stats"]["production_allowed"] = False
    comp = _player_shadow_component(gf)
    assert comp["home_adjustment_pct"] == 0.0
    assert comp["away_adjustment_pct"] == 0.0


# ── Delta + total cap ─────────────────────────────────────────────────────────

def test_delta_direction():
    """Delta should reflect shadow − legacy."""
    gf = _nt_graph_features(home_rank=1, away_rank=200)
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=1.5,
        legacy_lambda_away=1.5,
        graph_features=gf,
    )
    # shadow_home >= legacy because home rank favoured
    assert trace["delta"]["home_abs"] >= -0.001  # allow tiny float rounding
    assert trace["delta"]["away_abs"] <= 0.001


def test_total_delta_capped():
    """Shadow lambda must not exceed ±15% of legacy."""
    gf = _nt_graph_features(home_rank=1, away_rank=200)
    lam = 1.5
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=lam,
        legacy_lambda_away=lam,
        graph_features=gf,
    )
    sh = trace["graph_shadow"]["lambda_home"]
    sa = trace["graph_shadow"]["lambda_away"]
    assert sh >= lam * (1 - _CAP_TOTAL) - 1e-6
    assert sh <= lam * (1 + _CAP_TOTAL) + 1e-6
    assert sa >= lam * (1 - _CAP_TOTAL) - 1e-6
    assert sa <= lam * (1 + _CAP_TOTAL) + 1e-6


# ── Shadow probabilities ───────────────────────────────────────────────────────

def test_shadow_probabilities_sum_to_one():
    probs = _shadow_probabilities(1.5, 1.2)
    total = probs["home_win"] + probs["draw"] + probs["away_win"]
    assert abs(total - 1.0) < 0.01


def test_shadow_probabilities_in_output():
    gf = _nt_graph_features()
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=1.5,
        legacy_lambda_away=1.0,
        graph_features=gf,
        include_shadow_probabilities=True,
    )
    assert "graph_shadow_probabilities" in trace
    assert "legacy_probabilities" in trace
    assert "probability_delta" in trace


def test_shadow_probabilities_skippable():
    gf = _nt_graph_features()
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=1.5,
        legacy_lambda_away=1.0,
        graph_features=gf,
        include_shadow_probabilities=False,
    )
    assert "graph_shadow_probabilities" not in trace
    assert "legacy_probabilities" not in trace


# ── Null / missing data ───────────────────────────────────────────────────────

def test_none_legacy_lambda_uses_default():
    gf = _nt_graph_features()
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=None,
        legacy_lambda_away=None,
        graph_features=gf,
    )
    assert trace["legacy"]["has_legacy"] is False
    # Should still produce shadow (from default 1.3)
    assert trace["graph_shadow"]["lambda_home"] is not None


def test_empty_graph_features():
    trace = build_lambda_trace(
        match_id=1,
        legacy_lambda_home=1.3,
        legacy_lambda_away=1.3,
        graph_features={},
    )
    assert trace["legacy"]["lambda_home"] == 1.3
    assert trace["graph_shadow"]["lambda_home"] is not None


# ── Real DB integration ────────────────────────────────────────────────────────

@pytest.mark.integration
def test_real_db_15796_lambda_trace():
    """Run lambda trace on match 15796 (Brazil vs Haiti) with real DB."""
    from backend.models.database import SessionLocal
    from backend.core.prediction.feature_builder import build_prediction_features
    db = SessionLocal()
    try:
        gf = build_prediction_features(db, 15796, mode="snapshot")
        trace = build_lambda_trace(
            match_id=15796,
            legacy_lambda_home=1.4,   # placeholder (no stored prediction in test env)
            legacy_lambda_away=0.9,
            graph_features=gf,
            include_shadow_probabilities=True,
        )
        assert trace["mode"] == "shadow"
        assert trace["used_for_final_prediction"] is False
        assert trace["legacy"]["lambda_home"] == 1.4
        # FIFA signal should be enabled (rank 6 vs 83)
        fifa_comp = next((c for c in trace["components"] if c["name"] == "fifa_ranking_signal"), None)
        assert fifa_comp is not None
        assert fifa_comp["enabled"] is True
        # Manager trace only
        mgr_comp = next((c for c in trace["components"] if c["name"] == "manager_context_signal"), None)
        assert mgr_comp["enabled"] is False
        # Player shadow no adjustment
        pl_comp = next((c for c in trace["components"] if c["name"] == "player_shadow_signal"), None)
        assert pl_comp["home_adjustment_pct"] == 0.0
        # Probabilities present
        assert "graph_shadow_probabilities" in trace
    finally:
        db.close()
