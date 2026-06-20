"""Tests for prediction feature registry."""
import pytest
from backend.core.prediction.feature_registry import (
    ALL_PREDICTION_FEATURES,
    FEATURE_VERSION,
    MODEL_VERSION,
    TEAM_FEATURES,
    TEAM_METADATA_FEATURES,
    HISTORY_FEATURES,
    LINEUP_FEATURES,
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
    assert MODEL_VERSION == "legacy_plus_snapshot_v1"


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
