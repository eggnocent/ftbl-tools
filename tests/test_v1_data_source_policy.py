"""Tests for V1 data source policy (Phase 30).

Covers v1_data_source_policy.py and Phase 30 additions to shadow_candidate_contract.py.
"""
from __future__ import annotations

import pytest


# ── Policy module ────────────────────────────────────────────────────────────

def test_policy_blocks_sofascore():
    from backend.core.prediction.v1_data_source_policy import ALLOW_SOFASCORE_IN_DECISION_PATH
    assert ALLOW_SOFASCORE_IN_DECISION_PATH is False


def test_policy_candidate_id():
    from backend.core.prediction.v1_data_source_policy import CANDIDATE_ID
    assert CANDIDATE_ID == "shadow_v2_pit_candidate_v1"


def test_policy_dict_has_required_keys():
    from backend.core.prediction.v1_data_source_policy import V1_DATA_SOURCE_POLICY
    for key in ("candidate_id", "primary_team_stats_source", "fallback_team_stats_source",
                "xg_source", "xg_fallback", "blocked_season_aggregate_sources",
                "blocked_sc_columns", "allow_sofascore_in_decision_path",
                "production_allowed"):
        assert key in V1_DATA_SOURCE_POLICY, f"Missing key: {key}"


def test_policy_production_not_allowed():
    from backend.core.prediction.v1_data_source_policy import V1_DATA_SOURCE_POLICY
    assert V1_DATA_SOURCE_POLICY["production_allowed"] is False


def test_sofascore_season_aggregate_blocked():
    from backend.core.prediction.v1_data_source_policy import BLOCKED_SEASON_AGGREGATE_SOURCES
    assert "sofascore_season_aggregate" in BLOCKED_SEASON_AGGREGATE_SOURCES


def test_sc_columns_listed():
    from backend.core.prediction.v1_data_source_policy import BLOCKED_SC_COLUMNS
    assert "sc_xg_per_match" in BLOCKED_SC_COLUMNS
    assert "sc_shots_inside_box" in BLOCKED_SC_COLUMNS


# ── Provenance validator ─────────────────────────────────────────────────────

def test_valid_provenance_passes():
    from backend.core.prediction.v1_data_source_policy import validate_v1_source_provenance
    prov = {
        "team_stats_source": "EXISTING_PIT_TEAM_STATS",
        "xg_source": "SAFE_UNAVAILABLE_GOALS_PROXY",
        "sofascore_used": False,
        "whoscored_fallback_explicit": True,
        "source_policy": "phase_30_v1",
    }
    result = validate_v1_source_provenance(prov)
    assert result["valid"] is True
    assert not result["errors"]


def test_sofascore_used_true_is_error():
    from backend.core.prediction.v1_data_source_policy import validate_v1_source_provenance
    prov = {
        "team_stats_source": "sofascore",
        "xg_source": "sc_xg_per_match",
        "sofascore_used": True,  # ← violation
        "whoscored_fallback_explicit": True,
        "source_policy": "phase_30_v1",
    }
    result = validate_v1_source_provenance(prov)
    assert result["valid"] is False
    assert any("SOFASCORE_NOT_ALLOWED_IN_V1" in e for e in result["errors"])


def test_missing_sofascore_used_field_is_error():
    from backend.core.prediction.v1_data_source_policy import validate_v1_source_provenance
    prov = {
        "team_stats_source": "EXISTING_PIT_TEAM_STATS",
        "xg_source": "GOALS_PROXY",
        "whoscored_fallback_explicit": True,
        "source_policy": "phase_30_v1",
    }
    result = validate_v1_source_provenance(prov)
    assert result["valid"] is False
    assert any("sofascore_used" in e for e in result["errors"])


def test_missing_source_policy_is_error():
    from backend.core.prediction.v1_data_source_policy import validate_v1_source_provenance
    prov = {
        "team_stats_source": "EXISTING_PIT_TEAM_STATS",
        "xg_source": "GOALS_PROXY",
        "sofascore_used": False,
        "whoscored_fallback_explicit": True,
        # no source_policy
    }
    result = validate_v1_source_provenance(prov)
    assert result["valid"] is False


def test_missing_whoscored_fallback_explicit_is_error():
    from backend.core.prediction.v1_data_source_policy import validate_v1_source_provenance
    prov = {
        "team_stats_source": "EXISTING_PIT_TEAM_STATS",
        "xg_source": "GOALS_PROXY",
        "sofascore_used": False,
        "source_policy": "phase_30_v1",
        # no whoscored_fallback_explicit
    }
    result = validate_v1_source_provenance(prov)
    assert result["valid"] is False
    assert any("WHOSCORED_FALLBACK_NOT_EXPLICIT" in e for e in result["errors"])


# ── Candidate contract Phase 30 additions ────────────────────────────────────

def test_contract_has_data_source_policy():
    from backend.core.prediction.shadow_candidate_contract import SHADOW_V2_PIT_CANDIDATE_V1
    assert "data_source_policy" in SHADOW_V2_PIT_CANDIDATE_V1
    assert SHADOW_V2_PIT_CANDIDATE_V1["data_source_policy"] == "v1_whoscored_existing_pit_only"


def test_contract_has_blocked_sources():
    from backend.core.prediction.shadow_candidate_contract import SHADOW_V2_PIT_CANDIDATE_V1
    assert "blocked_sources" in SHADOW_V2_PIT_CANDIDATE_V1
    assert "sofascore_season_aggregate" in SHADOW_V2_PIT_CANDIDATE_V1["blocked_sources"]


def test_contract_allow_sofascore_false():
    from backend.core.prediction.shadow_candidate_contract import SHADOW_V2_PIT_CANDIDATE_V1
    assert SHADOW_V2_PIT_CANDIDATE_V1["allow_sofascore"] is False


def test_validator_rejects_allow_sofascore_true():
    from backend.core.prediction.shadow_candidate_contract import (
        SHADOW_V2_PIT_CANDIDATE_V1, validate_shadow_candidate_contract)
    bad = dict(SHADOW_V2_PIT_CANDIDATE_V1)
    bad["allow_sofascore"] = True
    result = validate_shadow_candidate_contract(bad)
    assert result["valid"] is False
    assert any("SOFASCORE_NOT_ALLOWED_IN_V1" in e for e in result["errors"])


def test_validator_rejects_missing_data_source_policy():
    from backend.core.prediction.shadow_candidate_contract import (
        SHADOW_V2_PIT_CANDIDATE_V1, validate_shadow_candidate_contract)
    bad = dict(SHADOW_V2_PIT_CANDIDATE_V1)
    del bad["data_source_policy"]
    result = validate_shadow_candidate_contract(bad)
    assert result["valid"] is False
    assert any("V1_DATA_SOURCE_POLICY_MISSING" in e
               or "data_source_policy" in e for e in result["errors"])


def test_v1_contract_validates_fully():
    from backend.core.prediction.shadow_candidate_contract import (
        SHADOW_V2_PIT_CANDIDATE_V1, validate_shadow_candidate_contract)
    result = validate_shadow_candidate_contract(SHADOW_V2_PIT_CANDIDATE_V1)
    assert result["valid"] is True, f"Contract invalid: {result['errors']}"


# ── build_empty_provenance ────────────────────────────────────────────────────

def test_build_empty_provenance_defaults():
    from backend.core.prediction.v1_data_source_policy import build_empty_provenance
    prov = build_empty_provenance()
    assert prov["sofascore_used"] is False
    assert prov["whoscored_fallback_explicit"] is True
    assert prov["source_policy"] == "phase_30_v1"
