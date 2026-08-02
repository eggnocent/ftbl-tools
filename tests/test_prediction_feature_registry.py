"""Tests for prediction feature registry."""
import pytest
from backend.core.prediction.feature_registry import (
    ALL_PREDICTION_FEATURES,
    ALL_GOVERNANCE_FIELDS,
    FEATURE_VERSION,
    MODEL_VERSION,
    TEAM_FEATURES,
    TEAM_METADATA_FEATURES,
    HISTORY_FEATURES,
    LINEUP_FEATURES,
    PLAYER_GOVERNANCE_FIELDS,
    MANAGER_FEATURES,
    NATIONAL_TEAM_FEATURES,
    ODDS_FEATURES,
    UI_ONLY_FIELDS,
    DEBUG_ONLY_FIELDS,
    FUTURE_MODEL_FIELDS,
    is_prediction_eligible,
    field_category,
)


def test_feature_version_defined():
    assert FEATURE_VERSION == "graph_v1"


def test_model_version_defined():
    assert MODEL_VERSION == "legacy_plus_snapshot_v2_ou_integrity"


def test_all_prediction_features_non_empty():
    assert len(ALL_PREDICTION_FEATURES) > 0


def test_team_features_are_prediction_eligible():
    for f in TEAM_FEATURES:
        assert is_prediction_eligible(f), f"'{f}' should be eligible"


def test_national_team_features_eligible():
    for f in NATIONAL_TEAM_FEATURES:
        assert is_prediction_eligible(f), f"'{f}' should be eligible"


def test_ui_only_fields_not_eligible():
    for f in UI_ONLY_FIELDS:
        assert not is_prediction_eligible(f), f"'{f}' should NOT be eligible (ui_only)"


def test_debug_only_fields_not_eligible():
    for f in DEBUG_ONLY_FIELDS:
        assert not is_prediction_eligible(f), f"'{f}' should NOT be eligible (debug_only)"


def test_no_overlap_between_eligible_and_ui_only():
    overlap = ALL_PREDICTION_FEATURES & set(UI_ONLY_FIELDS)
    assert not overlap, f"Fields in both prediction and ui_only: {overlap}"


def test_no_overlap_between_eligible_and_debug():
    overlap = ALL_PREDICTION_FEATURES & set(DEBUG_ONLY_FIELDS)
    assert not overlap, f"Fields in both prediction and debug_only: {overlap}"


def test_field_category_team():
    assert field_category("xg_per_match") == "team"


def test_field_category_history():
    assert field_category("previous_meetings_count") == "history"


def test_field_category_manager():
    assert field_category("home_manager_id") == "manager"


def test_field_category_national_team():
    assert field_category("home_fifa_rank") == "national_team"


def test_field_category_odds():
    assert field_category("implied_home") == "odds"


def test_field_category_ui_only():
    assert field_category("react_reasoning") == "ui_only"


def test_field_category_unknown():
    assert field_category("__does_not_exist_xyz__") == "unknown"


def test_apps_in_metadata():
    assert "apps" in TEAM_METADATA_FEATURES


def test_provider_confidence_in_metadata():
    assert "provider_confidence" in TEAM_METADATA_FEATURES


def test_fifa_rank_gap_in_national():
    assert "fifa_rank_gap" in NATIONAL_TEAM_FEATURES


def test_1xbet_bookmaker_in_odds():
    assert "bookmaker" in ODDS_FEATURES


def test_player_join_mode_in_lineup():
    assert "player_join_mode" in LINEUP_FEATURES


def test_player_prediction_features_available_in_lineup():
    assert "player_prediction_features_available" in LINEUP_FEATURES


def test_fotmob_match_stats_not_prediction_eligible():
    """FotMobMatchPlayerStats event fields must NOT be prediction-eligible."""
    match_event_fields = [
        "match_rating", "goals_scored_match", "assists_match",
        "minutes_played_match", "xg_match", "xa_match", "shots_match",
    ]
    for f in match_event_fields:
        assert not is_prediction_eligible(f), f"'{f}' must NOT be prediction-eligible (match event)"


def test_fotmob_match_stats_are_ui_only():
    """FotMobMatchPlayerStats event fields must be in UI_ONLY_FIELDS."""
    match_event_fields = [
        "match_rating", "goals_scored_match", "assists_match", "minutes_played_match",
    ]
    for f in match_event_fields:
        assert f in UI_ONLY_FIELDS, f"'{f}' must be in UI_ONLY_FIELDS"


def test_joined_season_stats_is_prediction_eligible():
    """joined_season_stats (PlayerStats by fotmob_player_id) is a prediction feature."""
    assert "joined_season_stats" in LINEUP_FEATURES
    assert is_prediction_eligible("joined_season_stats")


def test_legacy_player_join_in_governance():
    assert "legacy_player_join_mode" in PLAYER_GOVERNANCE_FIELDS


def test_governance_fields_not_in_prediction():
    overlap = ALL_PREDICTION_FEATURES & ALL_GOVERNANCE_FIELDS
    assert not overlap, f"Governance fields leaked into prediction: {overlap}"


def test_joined_match_stats_is_governance_only():
    """joined_match_stats (FotMobMatchPlayerStats count) is governance, not prediction."""
    assert "joined_match_stats" in PLAYER_GOVERNANCE_FIELDS
    assert not is_prediction_eligible("joined_match_stats")
