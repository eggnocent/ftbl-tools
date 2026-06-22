"""
Model Family Contracts — Phase 34.

Single source of truth for which model family applies to which scope, and what
its configuration is. This wraps existing production behavior (domestic_league_legacy)
and the validated shadow candidate (national_team_v1) with explicit provenance.

Phase 34 scope: separation / wrapping only.
  - domestic_league_legacy: no logic change — wraps existing prediction_service behavior.
  - national_team_v1: shadow-only wrapper for shadow_v2_pit_candidate_v1.

Guardrails (enforced by get_model_family_contract):
  - NT V1 is never production_allowed.
  - domestic_league_legacy uses existing LLM + ensemble path (production_allowed=True).
  - Cross-contamination: NT logic (FIFA ranking, DC-NT, cross-confed bias) must NOT be
    applied to domestic_league_legacy scope.
  - League logic (season aggregate, PPDA, league table) must NOT be applied to NT V1
    without PIT-safe flag.
"""
from __future__ import annotations

# ── Contract registry ──────────────────────────────────────────────────────────

MODEL_FAMILY_CONTRACTS: dict[str, dict] = {
    "national_team_v1": {
        "candidate_id":              "shadow_v2_pit_candidate_v1",
        "scope":                     "national_team",
        "lambda_source":             "compute_production_compatible_lambda_pit",
        "probability_engine":        "poisson_independent",
        "market_selector":           "shadow_v2",
        "decision_contract":         "llm_free_shadow_v1",
        "uses_llm":                  False,
        "calibration":               "none",
        "bookmaker":                 "1xBet",
        "production_allowed":        False,
        # NT-specific features enabled
        "dc_nt_opponent_adjustment": True,
        "neutral_venue_blend":       True,
        "fifa_ranking_allowed":      True,
        "cross_confed_bias_guard":   True,
        # League features disabled for NT
        "home_away_season_aggregate": False,
        "league_table_position":      False,
        "domestic_venue_split":       False,
        "reason": "SHADOW_ONLY_NT_CANDIDATE_V1",
    },
    "continental_club_legacy": {
        # Phase 34.5: continental club has its own provenance even though the
        # implementation currently reuses domestic_league_legacy logic.
        # This prevents continental_club matches from being mislabelled as domestic_league
        # in provenance/reporting while we wait for a dedicated club model.
        "candidate_id":               "continental_club_legacy_existing_path",
        "scope":                      "continental_club",
        "lambda_source":              "existing_league_logic",
        "probability_engine":         "existing_production_engine",
        "market_selector":            "existing_league_selector",
        "decision_contract":          "existing_llm_react_path",
        "uses_llm":                   True,   # inherits from domestic_league_legacy
        "calibration":                "platt_scaling",
        "bookmaker":                  "1xBet",
        "production_allowed":         True,   # existing production path
        "implementation_reuses":      "domestic_league_legacy",
        # NT features off
        "dc_nt_opponent_adjustment":  False,
        "neutral_venue_blend":        False,
        "fifa_ranking_allowed":       False,
        "cross_confed_bias_guard":    False,
        # League-like features on (UCL etc. have home/away, standings)
        "home_away_season_aggregate": True,
        "league_table_position":      False,  # no league table for continental cups
        "domestic_venue_split":       False,  # continent-wide → no domestic split
        "reason": "CONTINENTAL_CLUB_LEGACY_REUSES_LEAGUE_IMPLEMENTATION",
    },
    "domestic_league_legacy": {
        "candidate_id":              "league_legacy_v1",
        "scope":                     "domestic_league",
        "lambda_source":             "existing_league_logic",
        "probability_engine":        "existing_production_engine",
        "market_selector":           "existing_league_selector",
        "decision_contract":         "existing_llm_react_path",
        "uses_llm":                  True,   # existing production behavior
        "calibration":               "platt_scaling",
        "bookmaker":                 "1xBet",
        "production_allowed":        True,   # existing production path
        # League features enabled
        "home_away_season_aggregate": True,
        "league_table_position":      True,
        "domestic_venue_split":       True,
        # NT features disabled for league
        "dc_nt_opponent_adjustment":  False,
        "neutral_venue_blend":        False,
        "fifa_ranking_allowed":       False,
        "cross_confed_bias_guard":    False,
        "reason": "EXISTING_PRODUCTION_LEAGUE_PATH_UNCHANGED",
    },
}

# Scopes that map to domestic_league_legacy for Phase 34
# (continental_club and domestic_cup use league logic until separate model validated)
_LEGACY_SCOPES: frozenset[str] = frozenset({
    "domestic_league",
    "domestic_cup",
    "continental_club",
})


def get_model_family_contract(model_family: str) -> dict:
    """
    Return the contract for a model family. Raises KeyError for unknown families.
    Never writes to DB, never calls LLM.
    """
    if model_family not in MODEL_FAMILY_CONTRACTS:
        raise KeyError(
            f"MODEL_SCOPE_REQUIRED: unknown model_family '{model_family}'. "
            f"Valid families: {sorted(MODEL_FAMILY_CONTRACTS)}"
        )
    return dict(MODEL_FAMILY_CONTRACTS[model_family])


def get_contract_for_scope(scope: str) -> dict:
    """
    Convenience: return the appropriate contract for a given scope string.
    Phase 34.5 routing:
      national_team    → national_team_v1
      continental_club → continental_club_legacy (correct provenance, reuses league impl)
      domestic_cup     → domestic_league_legacy
      domestic_league  → domestic_league_legacy
      UNKNOWN_*        → raises ValueError with UNKNOWN_SCOPE_BLOCKED
    """
    if scope == "national_team":
        return get_model_family_contract("national_team_v1")
    if scope == "continental_club":
        return get_model_family_contract("continental_club_legacy")
    if scope in _LEGACY_SCOPES:
        return get_model_family_contract("domestic_league_legacy")
    if "UNKNOWN" in scope or not scope:
        raise ValueError(
            f"UNKNOWN_SCOPE_BLOCKED: cannot route scope='{scope}' to any model family. "
            "Check match.league against known competition sets in model_scope_router."
        )
    raise ValueError(
        f"MODEL_SCOPE_REQUIRED: unrecognised scope '{scope}'. "
        "Add to _LEGACY_SCOPES or add a dedicated model family contract."
    )


def validate_scope_feature_access(scope: str, feature: str) -> tuple[bool, str]:
    """
    Guard: check whether a feature is allowed for a given scope.
    Returns (allowed: bool, reason: str).

    Call before applying NT-only or league-only features to ensure
    cross-contamination is prevented.

    Examples:
      validate_scope_feature_access("domestic_league", "cross_confed_bias_guard")
      → (False, "NT_GUARD_NOT_ALLOWED_FOR_LEAGUE")

      validate_scope_feature_access("national_team", "home_away_season_aggregate")
      → (False, "LEAGUE_SEASON_AGG_NOT_ALLOWED_FOR_NT_UNLESS_PIT_SAFE")

      validate_scope_feature_access("national_team", "fifa_ranking_allowed")
      → (True, "OK")
    """
    try:
        contract = get_contract_for_scope(scope)
    except (KeyError, ValueError) as exc:
        return False, str(exc)

    feature_val = contract.get(feature)
    if feature_val is True:
        return True, "OK"
    if feature_val is False:
        # Produce a meaningful error code
        if feature in ("cross_confed_bias_guard", "dc_nt_opponent_adjustment",
                       "neutral_venue_blend", "fifa_ranking_allowed",
                       "confederation_mapping"):
            return False, "NT_GUARD_NOT_ALLOWED_FOR_LEAGUE"
        if feature in ("home_away_season_aggregate", "league_table_position",
                       "domestic_venue_split", "league_ppda_stat",
                       "league_standing_form"):
            return False, "LEAGUE_SEASON_AGG_NOT_ALLOWED_FOR_NT_UNLESS_PIT_SAFE"
        return False, f"FEATURE_DISABLED_FOR_SCOPE:{scope}"
    # Feature not in contract — treat as undefined/blocked
    return False, f"FEATURE_NOT_IN_CONTRACT:{feature}"
