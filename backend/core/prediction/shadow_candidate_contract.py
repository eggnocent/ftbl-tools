"""
Shadow Candidate Contract — Phase 24.  Updated Phase 30 (data source policy).

Single source of truth for the shadow_v2_pit_candidate_v1 model configuration.
All replay/audit/readiness tools MUST import from here — no hardcoded config elsewhere.

Rules:
  - production_allowed is always False for shadow candidates.
  - uses_llm must be False.
  - calibration must be "none" until forward sample + Platt fit are validated.
  - bookmaker must be "1xBet" (only source with coverage in scope).
  - lambda_source must be canonical PIT adapter.
  - probability_engine default: poisson_independent (Phase 23: best 1x2 logloss on 100 NT).
  - NB engine available for diagnostic but NOT in v1 (trade-off: NB hurts 1x2, lacks calibration).

Phase 30 additions:
  - data_source_policy: "v1_whoscored_existing_pit_only"
  - blocked_sources: ["sofascore_season_aggregate"] — season-level Sofascore (sc_* columns)
  - allow_sofascore: False — sc_* columns must not enter V1 decision path
  - Note: per-match MatchStatistics.home_xg (Sofascore-populated) is PIT-safe and labelled
    separately as "sofascore_match_level_xg"; it is allowed but must appear in provenance.
"""
from __future__ import annotations

# ── Allowed value sets (for validator) ────────────────────────────────────────

_ALLOWED_PROBABILITY_ENGINES = frozenset({
    "poisson_independent",
    "negative_binomial_pit_variance",
    "shadow_v2_current",
    "production_compatible_current",
    "dixon_coles_pit",
})

_ALLOWED_MARKET_SELECTORS = frozenset({
    "shadow_v2",
})

_ALLOWED_DECISION_CONTRACTS = frozenset({
    "llm_free_shadow_v1",
})

_ALLOWED_SCOPES = frozenset({
    "national_team",
    "domestic_league",  # reserved — not yet validated
})

_REQUIRED_KEYS = frozenset({
    "candidate_id",
    "scope",
    "bookmaker",
    "lambda_mode",
    "lambda_source",
    "dc_applied",
    "opponent_adjustment_applied",
    "probability_engine",
    "market_selector",
    "decision_contract",
    "use_pit_lambda",
    "uses_llm",
    "calibration",
    "production_allowed",
    "reason",
    # Phase 30 — data source policy
    "data_source_policy",
    "blocked_sources",
    "allow_sofascore",
})

# Phase 30 — error codes emitted by validator for data-source policy violations
V1_DATA_SOURCE_ERROR_CODES = frozenset({
    "V1_DATA_SOURCE_POLICY_MISSING",
    "SOFASCORE_NOT_ALLOWED_IN_V1",
    "WHOSCORED_FALLBACK_NOT_EXPLICIT",
    "PIT_SOURCE_STATUS_UNKNOWN",
})

# ── Canonical contract v1 ─────────────────────────────────────────────────────

SHADOW_V2_PIT_CANDIDATE_V1: dict = {
    "candidate_id":                  "shadow_v2_pit_candidate_v1",
    "scope":                         "national_team",
    "bookmaker":                     "1xBet",
    "lambda_mode":                   "canonical_pit",
    "lambda_source":                 "compute_production_compatible_lambda_pit",
    "dc_applied":                    True,
    "opponent_adjustment_applied":   True,
    "probability_engine":            "poisson_independent",
    "market_selector":               "shadow_v2",
    "decision_contract":             "llm_free_shadow_v1",
    "use_pit_lambda":                True,
    "uses_llm":                      False,
    "calibration":                   "none",
    "production_allowed":            False,
    "reason":                        "NO_FORWARD_SAMPLE_NO_CALIBRATION_NO_CANARY",
    # Data source policy — Phase 30
    "data_source_policy":            "v1_whoscored_existing_pit_only",
    "blocked_sources":               ["sofascore_season_aggregate"],
    "allow_sofascore":               False,
    # Audit metadata
    "phase_frozen":                  24,
    "phase_validated_replay":        21,
    "phase_validated_feature":       22,
    "phase_validated_engine":        23,
    "phase_data_source_migration":   30,
    "nb_engine_diagnostic_only":     True,
    "nb_engine_excluded_reason":     "NB_HURTS_1X2_LOGLOSS_NO_CALIBRATION_EVIDENCE",
}

# ── Registry (by candidate_id) ────────────────────────────────────────────────

_REGISTRY: dict[str, dict] = {
    "shadow_v2_pit_candidate_v1": SHADOW_V2_PIT_CANDIDATE_V1,
}


def get_candidate_contract(candidate_id: str) -> dict:
    """Return the frozen contract for the given candidate_id. Raises KeyError if unknown."""
    if candidate_id not in _REGISTRY:
        raise KeyError(
            f"Unknown candidate_id {candidate_id!r}. Available: {sorted(_REGISTRY)}"
        )
    return dict(_REGISTRY[candidate_id])  # return copy


# ── Validator ─────────────────────────────────────────────────────────────────

def validate_shadow_candidate_contract(contract: dict) -> dict:
    """
    Validate a shadow candidate contract dict.

    Returns {"valid": bool, "errors": [...], "warnings": [...]}.
    Errors are hard failures; warnings are advisory.
    """
    errors: list[str] = []
    warnings: list[str] = []

    # 1. Required keys
    missing = _REQUIRED_KEYS - set(contract.keys())
    for k in sorted(missing):
        errors.append(f"MISSING_REQUIRED_KEY:{k}")

    # Early exit if critical keys absent
    if "candidate_id" not in contract or "production_allowed" not in contract:
        return {"valid": False, "errors": errors, "warnings": warnings}

    # 2. candidate_id must be non-empty string
    if not isinstance(contract.get("candidate_id"), str) or not contract["candidate_id"].strip():
        errors.append("CANDIDATE_ID_EMPTY_OR_INVALID")

    # 3. scope
    scope = contract.get("scope")
    if scope not in _ALLOWED_SCOPES:
        errors.append(f"SCOPE_NOT_ALLOWED:{scope}")

    # 4. bookmaker must be 1xBet
    bk = contract.get("bookmaker")
    if bk != "1xBet":
        errors.append(f"BOOKMAKER_MUST_BE_1XBET_GOT:{bk}")

    # 5. lambda_source must be canonical PIT adapter
    ls = contract.get("lambda_source")
    if ls != "compute_production_compatible_lambda_pit":
        errors.append(
            f"LAMBDA_SOURCE_MUST_BE_CANONICAL_PIT_ADAPTER_GOT:{ls}"
        )

    # 6. use_pit_lambda must be True
    if not contract.get("use_pit_lambda"):
        errors.append("USE_PIT_LAMBDA_MUST_BE_TRUE")

    # 7. uses_llm must be False
    if contract.get("uses_llm"):
        errors.append("USES_LLM_MUST_BE_FALSE_FOR_SHADOW_CANDIDATE")

    # 8. calibration must be "none"
    cal = contract.get("calibration")
    if cal != "none":
        errors.append(f"CALIBRATION_MUST_BE_NONE_FOR_V1_GOT:{cal}")

    # 9. production_allowed must be False
    if contract.get("production_allowed"):
        errors.append("PRODUCTION_FLAG_NOT_ALLOWED_FOR_SHADOW_CANDIDATE")

    # 10. probability_engine in allowed list
    pe = contract.get("probability_engine")
    if pe not in _ALLOWED_PROBABILITY_ENGINES:
        errors.append(f"PROBABILITY_ENGINE_NOT_ALLOWED:{pe}")

    # 11. market_selector
    ms = contract.get("market_selector")
    if ms not in _ALLOWED_MARKET_SELECTORS:
        errors.append(f"MARKET_SELECTOR_NOT_ALLOWED:{ms}")

    # 12. decision_contract
    dc = contract.get("decision_contract")
    if dc not in _ALLOWED_DECISION_CONTRACTS:
        errors.append(f"DECISION_CONTRACT_NOT_ALLOWED:{dc}")

    # 13. dc_applied should be True (advisory)
    if not contract.get("dc_applied"):
        warnings.append("DC_APPLIED_FALSE_OPPONENT_ADJUSTMENT_DISABLED")

    # 14. reason must be non-empty
    reason = contract.get("reason", "")
    if not reason or not str(reason).strip():
        warnings.append("REASON_FIELD_EMPTY")

    # 15. Phase 30 — data source policy
    dsp = contract.get("data_source_policy")
    if not dsp:
        errors.append("V1_DATA_SOURCE_POLICY_MISSING")

    blocked = contract.get("blocked_sources")
    if blocked is None:
        errors.append("MISSING_REQUIRED_KEY:blocked_sources")
    elif not isinstance(blocked, (list, tuple, set, frozenset)):
        errors.append("BLOCKED_SOURCES_MUST_BE_LIST")

    # 16. Phase 30 — allow_sofascore must be False
    allow_sofa = contract.get("allow_sofascore")
    if allow_sofa is None:
        errors.append("MISSING_REQUIRED_KEY:allow_sofascore")
    elif allow_sofa is True:
        errors.append("SOFASCORE_NOT_ALLOWED_IN_V1")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
    }
