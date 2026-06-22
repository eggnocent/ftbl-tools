"""Tests for backend/core/prediction/model_family_contract.py (Phase 34)."""
from __future__ import annotations

import inspect
import pytest


def _contract(family: str) -> dict:
    from backend.core.prediction.model_family_contract import get_model_family_contract
    return get_model_family_contract(family)


def _for_scope(scope: str) -> dict:
    from backend.core.prediction.model_family_contract import get_contract_for_scope
    return get_contract_for_scope(scope)


# ── 1. NT V1 contract fields ─────────────────────────────────────────────────

def test_nt_v1_contract_fields():
    c = _contract("national_team_v1")
    assert c["candidate_id"] == "shadow_v2_pit_candidate_v1"
    assert c["scope"] == "national_team"
    assert c["uses_llm"] is False
    assert c["production_allowed"] is False
    assert c["probability_engine"] == "poisson_independent"
    assert c["bookmaker"] == "1xBet"


# ── 2. domestic_league_legacy contract fields ─────────────────────────────────

def test_domestic_league_legacy_fields():
    c = _contract("domestic_league_legacy")
    assert c["scope"] == "domestic_league"
    assert c["uses_llm"] is True   # existing production
    assert c["production_allowed"] is True
    assert c["candidate_id"] == "league_legacy_v1"


# ── 3. Unknown family raises KeyError ────────────────────────────────────────

def test_unknown_family_raises():
    with pytest.raises(KeyError, match="MODEL_SCOPE_REQUIRED"):
        _contract("nonexistent_family")


# ── 4. NT-specific features enabled only for NT ──────────────────────────────

def test_nt_features_nt_v1():
    c = _contract("national_team_v1")
    assert c["dc_nt_opponent_adjustment"] is True
    assert c["neutral_venue_blend"] is True
    assert c["fifa_ranking_allowed"] is True
    assert c["cross_confed_bias_guard"] is True


def test_nt_features_disabled_for_league():
    c = _contract("domestic_league_legacy")
    assert c["dc_nt_opponent_adjustment"] is False
    assert c["fifa_ranking_allowed"] is False
    assert c["cross_confed_bias_guard"] is False


# ── 5. League features enabled only for league ────────────────────────────────

def test_league_features_league_legacy():
    c = _contract("domestic_league_legacy")
    assert c["home_away_season_aggregate"] is True
    assert c["league_table_position"] is True
    assert c["domestic_venue_split"] is True


def test_league_features_disabled_for_nt():
    c = _contract("national_team_v1")
    assert c["home_away_season_aggregate"] is False
    assert c["league_table_position"] is False
    assert c["domestic_venue_split"] is False


# ── 6. get_contract_for_scope routing ────────────────────────────────────────

def test_scope_national_team():
    c = _for_scope("national_team")
    assert c["scope"] == "national_team"
    assert c["uses_llm"] is False


def test_scope_domestic_league():
    c = _for_scope("domestic_league")
    assert c["candidate_id"] == "league_legacy_v1"


def test_scope_continental_club():
    # Phase 34.5: continental_club → continental_club_legacy (not domestic_league_legacy)
    c = _for_scope("continental_club")
    assert c["candidate_id"] == "continental_club_legacy_existing_path"
    assert c["scope"] == "continental_club"
    assert c["implementation_reuses"] == "domestic_league_legacy"


def test_scope_domestic_cup():
    c = _for_scope("domestic_cup")
    assert c["candidate_id"] == "league_legacy_v1"


def test_scope_unknown_raises():
    with pytest.raises(ValueError, match="UNKNOWN_SCOPE_BLOCKED"):
        _for_scope("UNKNOWN_SCOPE_BLOCKED")


# ── 7. validate_scope_feature_access ─────────────────────────────────────────

def test_validate_ok():
    from backend.core.prediction.model_family_contract import validate_scope_feature_access
    ok, reason = validate_scope_feature_access("national_team", "fifa_ranking_allowed")
    assert ok is True
    assert reason == "OK"


def test_validate_nt_guard_denied_for_league():
    from backend.core.prediction.model_family_contract import validate_scope_feature_access
    ok, reason = validate_scope_feature_access("domestic_league", "cross_confed_bias_guard")
    assert ok is False
    assert "NT_GUARD_NOT_ALLOWED_FOR_LEAGUE" in reason


def test_validate_league_agg_denied_for_nt():
    from backend.core.prediction.model_family_contract import validate_scope_feature_access
    ok, reason = validate_scope_feature_access("national_team", "home_away_season_aggregate")
    assert ok is False
    assert "LEAGUE_SEASON_AGG_NOT_ALLOWED_FOR_NT_UNLESS_PIT_SAFE" in reason


def test_validate_league_agg_ok_for_league():
    from backend.core.prediction.model_family_contract import validate_scope_feature_access
    ok, reason = validate_scope_feature_access("domestic_league", "home_away_season_aggregate")
    assert ok is True


# ── 7b. continental_club_legacy contract (Phase 34.5) ────────────────────────

def test_continental_club_legacy_contract():
    c = _contract("continental_club_legacy")
    assert c["scope"] == "continental_club"
    assert c["candidate_id"] == "continental_club_legacy_existing_path"
    assert c["implementation_reuses"] == "domestic_league_legacy"
    # NT features off
    assert c["dc_nt_opponent_adjustment"] is False
    assert c["fifa_ranking_allowed"] is False
    assert c["cross_confed_bias_guard"] is False
    # uses_llm/production reused from league impl
    assert c["uses_llm"] is True
    assert c["production_allowed"] is True


def test_continental_club_scope_routing():
    c = _for_scope("continental_club")
    assert c["scope"] == "continental_club"
    assert c["candidate_id"] == "continental_club_legacy_existing_path"


# ── 8. Contract is a copy (mutation-safe) ────────────────────────────────────

def test_contract_is_copy():
    from backend.core.prediction.model_family_contract import (
        MODEL_FAMILY_CONTRACTS, get_model_family_contract)
    c = get_model_family_contract("national_team_v1")
    c["uses_llm"] = True  # mutate
    original = MODEL_FAMILY_CONTRACTS["national_team_v1"]
    assert original["uses_llm"] is False  # original unchanged


# ── 9. No DB writes, no LLM ──────────────────────────────────────────────────

def test_no_db_writes():
    import backend.core.prediction.model_family_contract as mod
    src = inspect.getsource(mod)
    for banned in ("db.add(", "db.commit(", ".best_bet ="):
        assert banned not in src, f"banned: {banned}"


def test_no_llm():
    import backend.core.prediction.model_family_contract as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "openai", "ollama"):
        assert banned not in src, f"banned: {banned}"
