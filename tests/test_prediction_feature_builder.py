"""
Tests for PredictionFeatureBuilder (Phase 1 — snapshot only).

Tests are structured in two tiers:
  - Unit tests with mocked/minimal DB (fast, no real DB required)
  - Integration tests with real DB (labelled _real_db_*)
"""
from __future__ import annotations

import types
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest


# ── Helpers ───────────────────────────────────────────────────────────────────
def _make_mock_match(
    match_id=15796,
    home_team="Brazil",
    away_team="Haiti",
    league="FIFA World Cup",
    status="scheduled",
    home_canonical=None,
    away_canonical=None,
):
    match = MagicMock()
    match.id = match_id
    match.home_team = home_team
    match.away_team = away_team
    match.league = league
    match.status = status
    match.match_date = datetime(2026, 6, 22, 18, 0, tzinfo=timezone.utc)
    match.home_canonical_team_id = home_canonical
    match.away_canonical_team_id = away_canonical
    match.sofascore_id = "12345"
    match.whoscored_url = None
    return match


def _make_mock_db(match=None):
    """Build a minimal mock DB session that returns the given match."""
    db = MagicMock()
    mock_query = MagicMock()
    mock_filter = MagicMock()

    if match is not None:
        mock_filter.first.return_value = match
    else:
        mock_filter.first.return_value = None

    mock_filter.count.return_value = 0
    mock_filter.all.return_value = []
    mock_query.filter.return_value = mock_filter
    mock_filter.filter.return_value = mock_filter
    mock_filter.order_by.return_value = mock_filter
    mock_filter.limit.return_value = mock_filter
    mock_filter.in_.return_value = mock_filter

    db.query.return_value = mock_query
    return db


# ── Import builder ────────────────────────────────────────────────────────────
@pytest.fixture
def builder():
    from backend.core.prediction.feature_builder import build_prediction_features
    return build_prediction_features


# ── Test 1: match section present ────────────────────────────────────────────
def test_feature_builder_returns_match_section(builder):
    match = _make_mock_match()
    db = _make_mock_db(match)

    with patch("backend.core.prediction.feature_builder._query_team_stats", return_value=None), \
         patch("backend.core.prediction.feature_builder._build_history_context", return_value={"source": "db"}), \
         patch("backend.core.prediction.feature_builder._build_lineup_context", return_value={"lineup_available": False}), \
         patch("backend.core.prediction.feature_builder._build_player_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_manager_context", return_value={"home": {}, "away": {}}), \
         patch("backend.core.prediction.feature_builder._build_national_team_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_odds_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_data_quality", return_value={}):

        # Patch DB to return match
        db.query.return_value.filter.return_value.first.return_value = match

        feat = builder(db, 15796)

    assert "match" in feat
    assert feat["match"]["match_id"] == 15796
    assert feat["match"]["home_team"] == "Brazil"
    assert feat["match"]["away_team"] == "Haiti"


# ── Test 2: NT match flagged ──────────────────────────────────────────────────
def test_feature_builder_nt_match_flagged(builder):
    match = _make_mock_match(league="FIFA World Cup")
    db = _make_mock_db(match)
    db.query.return_value.filter.return_value.first.return_value = match

    with patch("backend.core.prediction.feature_builder._nt_competitions",
               return_value={"FIFA World Cup", "FIFA Friendlies"}), \
         patch("backend.core.prediction.feature_builder._query_team_stats", return_value=None), \
         patch("backend.core.prediction.feature_builder._build_history_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_lineup_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_player_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_manager_context", return_value={"home": {}, "away": {}}), \
         patch("backend.core.prediction.feature_builder._build_national_team_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_odds_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_data_quality", return_value={}):

        feat = builder(db, 15796)

    assert feat["match"]["is_national_team_match"] is True
    assert feat["match"]["is_neutral_or_tournament_context"] is True


# ── Test 3: team_strength keys present ───────────────────────────────────────
def test_feature_builder_team_strength_keys(builder):
    from backend.core.prediction.feature_builder import _build_team_strength

    result = _build_team_strength(None)
    required_keys = [
        "xg_per_match", "xga_per_match", "goals_per_match", "goals_against_per_match",
        "shots_per_match", "shots_on_target_per_match", "possession", "apps",
        "stats_source",
    ]
    for key in required_keys:
        assert key in result, f"Missing key: {key}"
    # All null when ts=None — no fake zeros
    assert all(v is None for k, v in result.items() if k not in ("stats_source",))


# ── Test 4: team_stats_condition has reason ───────────────────────────────────
def test_feature_builder_team_stats_condition_has_reason(builder):
    from backend.core.prediction.feature_builder import _build_team_stats_condition

    cond = _build_team_stats_condition(None, "Premier League", "home")
    assert "selected_condition" in cond
    assert "reason" in cond
    assert isinstance(cond["reason"], str) and len(cond["reason"]) > 0
    assert "overall_weight" in cond
    assert "home_weight" in cond
    assert "away_weight" in cond


# ── Test 5: lineup_context structure ─────────────────────────────────────────
def test_feature_builder_lineup_context_structure():
    from backend.core.prediction.feature_builder import _build_lineup_context

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []

    result = _build_lineup_context(db, 9999)
    assert "lineup_available" in result
    assert result["lineup_available"] is False
    assert "home_formation" in result
    assert "away_formation" in result
    assert result["source"] == "fotmob_lineup_graph"


# ── Test 6: player_context governance ────────────────────────────────────────
def test_feature_builder_player_context_governance():
    from backend.core.prediction.feature_builder import _build_player_context

    db = MagicMock()
    match = _make_mock_match()

    with patch("backend.core.prediction.snapshot_builder._fotmob_player_join_section") as mock_pj:
        mock_pj.return_value = {
            "player_stats_ui": {
                "display_allowed": True,
                "safe_as_prematch_candidate": True,
                "data_type": "player_profile_season_stats",
            },
            "player_stats_prediction": {
                "prediction_allowed": False,
                "shadow_allowed": True,
                "production_allowed": False,
                "reason": "heuristic_id_backfill_shadow_only",
                "joined_season_stats": 21,
                "joined_provider_exact": 0,
                "joined_heuristic_approved": 21,
                "joined_candidate": 0,
                "provider_exact_coverage": 0.0,
            },
        }
        result = _build_player_context(db, 15796, match)

    assert "ui_stats" in result
    assert "prediction_stats" in result
    preds = result["prediction_stats"]
    assert "shadow_allowed" in preds
    assert "production_allowed" in preds
    # shadow_allowed and production_allowed are separate gates
    assert isinstance(preds["shadow_allowed"], bool)
    assert isinstance(preds["production_allowed"], bool)


# ── Test 7: manager_context structure ────────────────────────────────────────
def test_feature_builder_manager_context_structure():
    from backend.core.prediction.feature_builder import _build_manager_context

    db = MagicMock()

    with patch("backend.services.fotmob_manager_profile_service.build_manager_context_summary") as mock_mgr:
        mock_mgr.return_value = {
            "status": "AVAILABLE",
            "home": {"manager_name": "Carlo Ancelotti", "fotmob_manager_id": "1234", "profile_available": True},
            "away": {"manager_name": "Test Coach", "fotmob_manager_id": "5678", "profile_available": False},
        }
        result = _build_manager_context(db, 15796)

    assert "home" in result
    assert "away" in result
    assert "manager_name" in result["home"]
    assert "manager_name" in result["away"]
    assert "source" in result["home"]
    assert "profile_available" in result["home"]


# ── Test 8: national_team_context for NT match ───────────────────────────────
def test_feature_builder_national_team_context_for_nt():
    from backend.core.prediction.snapshot_builder import _national_team_section

    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None

    with patch("backend.core.prediction.snapshot_builder._nt_competitions",
               return_value={"FIFA World Cup"}):
        result = _national_team_section(db, 15796, "FIFA World Cup")

    assert "is_national_team_match" in result
    assert result["is_national_team_match"] is True
    assert "home_fifa_rank" in result
    assert "away_fifa_rank" in result
    assert "fifa_rank_gap" in result
    assert "home_fifa_tier" in result
    assert "away_fifa_tier" in result


# ── Test 9: odds_context uses 1xBet only ─────────────────────────────────────
def test_feature_builder_odds_context_1xbet_only():
    from backend.core.prediction.feature_builder import _build_odds_context

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []

    result = _build_odds_context(db, 9999)
    assert result["bookmaker"] == "1xBet"
    # No "sharp" or "consensus" wording
    result_str = str(result)
    assert "sharp" not in result_str.lower()
    assert "consensus" not in result_str.lower()


# ── Test 10: data_quality section readiness fields ───────────────────────────
def test_feature_builder_data_quality_section():
    from backend.core.prediction.feature_builder import _build_data_quality

    db = MagicMock()
    odds_ctx = {"ready_for_market_selection": False, "ready_for_value_bet": False}

    # The audit call will fail gracefully (graph_integrity_service not in worktree)
    # We verify the fallback base structure is correct
    result = _build_data_quality(db, 15796, odds_ctx)

    required_keys = [
        "graph_audit_result", "failures_count", "warnings",
        "ready_for_ui", "ready_for_prematch_analysis",
        "ready_for_prediction_data_layer", "ready_for_prediction_production",
        "ready_for_probability_model", "ready_for_market_selection", "ready_for_value_bet",
    ]
    for key in required_keys:
        assert key in result, f"Missing key: {key}"

    # Verify market_selection and value_bet come from odds_ctx
    assert result["ready_for_market_selection"] == odds_ctx["ready_for_market_selection"]
    assert result["ready_for_value_bet"] == odds_ctx["ready_for_value_bet"]


# ── Test 11: no fake zeros in null fields ────────────────────────────────────
def test_feature_builder_no_fake_zeros():
    from backend.core.prediction.feature_builder import _build_team_strength

    result = _build_team_strength(None)
    float_keys = [
        "xg_per_match", "xga_per_match", "goals_per_match", "goals_against_per_match",
        "shots_per_match", "shots_on_target_per_match", "shots_against_per_match",
        "tackles", "interceptions", "clearances", "dribble_success_rate",
        "yellow_cards", "red_cards",
    ]
    for key in float_keys:
        assert result[key] is None, f"Expected None for {key}, got {result[key]}"


# ── Test 12: no DB commit after build ────────────────────────────────────────
def test_feature_builder_does_not_modify_db(builder):
    match = _make_mock_match()
    db = _make_mock_db(match)
    db.query.return_value.filter.return_value.first.return_value = match

    with patch("backend.core.prediction.feature_builder._query_team_stats", return_value=None), \
         patch("backend.core.prediction.feature_builder._build_history_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_lineup_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_player_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_manager_context", return_value={"home": {}, "away": {}}), \
         patch("backend.core.prediction.feature_builder._build_national_team_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_odds_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_data_quality", return_value={}):

        builder(db, 15796)

    # DB must not be committed
    db.commit.assert_not_called()
    db.add.assert_not_called()


# ── Test 13: real DB — Brazil vs Haiti ────────────────────────────────────────
@pytest.mark.integration
def test_feature_builder_real_db_15796():
    try:
        from backend.models.database import SessionLocal
        from backend.core.prediction.feature_builder import build_prediction_features
    except ImportError:
        pytest.skip("backend not importable in this environment")

    db = SessionLocal()
    try:
        feat = build_prediction_features(db, 15796, mode="snapshot")
    finally:
        db.close()

    if "error" in feat:
        pytest.skip(f"Match 15796 not in DB: {feat['error']}")

    assert feat["match"]["match_id"] == 15796
    assert "home_team" in feat["match"]
    assert "away_team" in feat["match"]
    assert "feature_meta" in feat
    assert "team_strength" in feat
    assert "home" in feat["team_strength"]
    assert "away" in feat["team_strength"]
    assert feat["match"]["is_national_team_match"] is True  # FIFA World Cup
    # No fake zeros — xg_per_match can be None or a positive float, never 0.0 palsu
    h_xg = feat["team_strength"]["home"]["xg_per_match"]
    assert h_xg is None or h_xg > 0


# ── Test 14: real DB — Portugal vs Congo DR ──────────────────────────────────
@pytest.mark.integration
def test_feature_builder_real_db_15786():
    try:
        from backend.models.database import SessionLocal
        from backend.core.prediction.feature_builder import build_prediction_features
    except ImportError:
        pytest.skip("backend not importable in this environment")

    db = SessionLocal()
    try:
        feat = build_prediction_features(db, 15786, mode="snapshot")
    finally:
        db.close()

    if "error" in feat:
        pytest.skip(f"Match 15786 not in DB: {feat['error']}")

    assert feat["match"]["match_id"] == 15786
    # Player context should have safe prematch check
    player_ctx = feat.get("player_context", {})
    pred_stats = player_ctx.get("prediction_stats", {})
    assert "shadow_allowed" in pred_stats
    assert "production_allowed" in pred_stats
    # production_allowed is always False in Phase 1 (no full mode)
    assert pred_stats["production_allowed"] is False


# ── Test 15: feature_meta version fields ─────────────────────────────────────
def test_feature_meta_version_fields(builder):
    match = _make_mock_match()
    db = _make_mock_db(match)
    db.query.return_value.filter.return_value.first.return_value = match

    with patch("backend.core.prediction.feature_builder._query_team_stats", return_value=None), \
         patch("backend.core.prediction.feature_builder._build_history_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_lineup_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_player_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_manager_context", return_value={"home": {}, "away": {}}), \
         patch("backend.core.prediction.feature_builder._build_national_team_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_odds_context", return_value={}), \
         patch("backend.core.prediction.feature_builder._build_data_quality", return_value={}):

        feat = builder(db, 15796)

    meta = feat["feature_meta"]
    assert meta["feature_version"] == "graph_v1"
    assert meta["feature_builder_version"] == "prediction_feature_builder_v1"
    assert "built_at" in meta
    assert meta["mode"] == "snapshot"
