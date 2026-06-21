"""
V1 Data Source Policy — Phase 30.

Single source of truth for which data sources are allowed / blocked / preferred
in the shadow_v2_pit_candidate_v1 decision path.

Rules:
  - Sofascore is BLOCKED from V1 decision path.
  - WhoScored PIT stats are preferred if cutoff-aware and SAFE.
  - Existing PIT data (goals-only from Match log) is the canonical fallback.
  - SAFE_UNAVAILABLE is a valid state — no fake values, no silent fallback.
  - production_allowed remains False until forward sample + calibration validated.

What "Sofascore" means here:
  A. MatchStatistics.home_xg/away_xg — populated by Sofascore scraper, per-match,
     PIT-safe when used with strict cutoff (pit_xg_adapter.py).  This is NOT
     blocked outright; it remains the pipeline source for per-match xG.
     It is LABELLED as "sofascore_match_level_xg" in provenance.
  B. TeamStats.sc_xg_per_match / sc_shots_* — Sofascore SEASON aggregates.
     These are NOT in the V1 decision path (pit_lambda_adapter overrides with PIT
     values in _pit_side()).  Explicitly blocked from decision-path use.
  C. TeamStats.sofascore_team_id — identity column, not a stats input.  OK.

What "WhoScored" means here:
  WhoScored PlayerStats rows (source='whoscored') provide player-level season
  aggregates: shots_pg, goals, key_passes_pg, rating.  Team-level stats can be
  derived by summing player contributions per season, but:
    - PlayerStats has no per-appearance match date → season-level only.
    - A completed prior season is PIT-safe; partial current season is NOT.
  WhoScored PIT adapter returns SAFE (completed prior season) or
  SAFE_UNAVAILABLE (current season / insufficient data).

Source priority for V1:
  1. WhoScored PIT (SAFE completed season) — team shots / goals proxy
  2. Existing PIT team stats / goals-only (build_team_stats_asof)
  3. Per-match xG from MatchStatistics (Sofascore-sourced, labelled, cutoff-applied)
  4. SAFE_UNAVAILABLE goals proxy — always available, always labelled

No source may be used if:
  - It is season-aggregate Sofascore (sc_xg_per_match, sc_shots_*)
  - It lacks a cutoff trace
  - It would produce sofascore_used=True in the decision path (for sc_ columns)
"""
from __future__ import annotations

# ── Policy constants ──────────────────────────────────────────────────────────

CANDIDATE_ID = "shadow_v2_pit_candidate_v1"

#: Primary source for team stats in V1
PRIMARY_TEAM_STATS_SOURCE = "whoscored_pit"

#: Fallback when WhoScored PIT unavailable
FALLBACK_TEAM_STATS_SOURCE = "existing_pit_team_stats"

#: xG source preference
XG_SOURCE = "whoscored_pit_if_available"

#: xG fallback (always PIT-safe)
XG_FALLBACK = "safe_unavailable_goals_proxy"

#: Sources whose SEASON AGGREGATE form is blocked from V1 decision path.
#: Per-match Sofascore xG (MatchStatistics) is PIT-safe and NOT blocked.
BLOCKED_SEASON_AGGREGATE_SOURCES: frozenset[str] = frozenset({
    "sofascore_season_aggregate",  # TeamStats.sc_xg_per_match, sc_shots_*, etc.
})

#: Sofascore per-match xG (from MatchStatistics) is PIT-safe but must be labelled.
SOFASCORE_PER_MATCH_XG_ALLOWED = True
SOFASCORE_PER_MATCH_XG_LABEL   = "sofascore_match_level_xg"

#: Season-aggregate Sofascore columns explicitly blocked from V1 decision path.
BLOCKED_SC_COLUMNS: tuple[str, ...] = (
    "sc_xg_per_match",
    "sc_xga_per_match",
    "sc_shots_per_match",
    "sc_shots_inside_box",
    "sc_shots_outside_box",
    "sc_shots_off_target_pm",
    "sc_blocked_shots_pm",
    "sc_big_chances_pm",
    "sc_possession_pm",
    "sc_possession_lost_pm",
    "sc_free_kick_shots",
)

ALLOW_SOFASCORE_IN_DECISION_PATH = False

PRODUCTION_ALLOWED = False  # shadow-only

POLICY_VERSION = "phase_30_v1"


# ── Policy dict (for contract embedding + audit) ──────────────────────────────

V1_DATA_SOURCE_POLICY: dict = {
    "candidate_id":                 CANDIDATE_ID,
    "policy_version":               POLICY_VERSION,
    "primary_team_stats_source":    PRIMARY_TEAM_STATS_SOURCE,
    "fallback_team_stats_source":   FALLBACK_TEAM_STATS_SOURCE,
    "xg_source":                    XG_SOURCE,
    "xg_fallback":                  XG_FALLBACK,
    "blocked_season_aggregate_sources": sorted(BLOCKED_SEASON_AGGREGATE_SOURCES),
    "blocked_sc_columns":           list(BLOCKED_SC_COLUMNS),
    "sofascore_per_match_xg_allowed": SOFASCORE_PER_MATCH_XG_ALLOWED,
    "sofascore_per_match_xg_label": SOFASCORE_PER_MATCH_XG_LABEL,
    "allow_sofascore_in_decision_path": ALLOW_SOFASCORE_IN_DECISION_PATH,
    "production_allowed":           PRODUCTION_ALLOWED,
}


# ── Validator ─────────────────────────────────────────────────────────────────

class V1DataSourcePolicyError(Exception):
    """Raised when V1 data source policy is violated."""


def validate_v1_source_provenance(provenance: dict) -> dict:
    """
    Validate a source-provenance dict from pit_lambda_adapter or freeze tool.

    Expected keys:
        team_stats_source:       str  ("WHOSCORED_PIT" | "EXISTING_PIT_TEAM_STATS" | ...)
        xg_source:               str  ("WHOSCORED_PIT" | "SOFASCORE_MATCH_LEVEL_XG" |
                                        "SAFE_UNAVAILABLE_GOALS_PROXY" | ...)
        sofascore_used:          bool (False = ALLOWED; True = BLOCKER)
        source_policy:           str  (must equal POLICY_VERSION or known alias)

    Returns {"valid": bool, "errors": [...], "warnings": [...]}.
    Errors are hard failures; warnings are advisory.
    """
    errors: list[str] = []
    warnings: list[str] = []

    # sofascore_used must be present and False
    sofa = provenance.get("sofascore_used")
    if sofa is None:
        errors.append("V1_DATA_SOURCE_POLICY_MISSING:sofascore_used_field_absent")
    elif sofa is True:
        errors.append("SOFASCORE_NOT_ALLOWED_IN_V1:sofascore_used=True")

    # source_policy must be present
    sp = provenance.get("source_policy")
    if not sp:
        errors.append("V1_DATA_SOURCE_POLICY_MISSING:source_policy_field_absent")

    # whoscored_fallback_explicit: must be explicitly declared
    wf = provenance.get("whoscored_fallback_explicit")
    if wf is None:
        errors.append("WHOSCORED_FALLBACK_NOT_EXPLICIT:whoscored_fallback_explicit_field_absent")

    # xg_source must be declared
    xs = provenance.get("xg_source")
    if not xs:
        errors.append("PIT_SOURCE_STATUS_UNKNOWN:xg_source_field_absent")

    # team_stats_source must be declared
    tss = provenance.get("team_stats_source")
    if not tss:
        errors.append("PIT_SOURCE_STATUS_UNKNOWN:team_stats_source_field_absent")

    # Advisory: note if fallback was used
    if provenance.get("existing_pit_fallback_used"):
        warnings.append("WHOSCORED_SAFE_UNAVAILABLE_GOALS_FALLBACK_USED")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
    }


def build_empty_provenance(
    *,
    sofascore_used: bool = False,
    team_stats_source: str = "EXISTING_PIT_TEAM_STATS",
    xg_source: str = "SAFE_UNAVAILABLE_GOALS_PROXY",
    whoscored_used: bool = False,
    whoscored_fallback_explicit: bool = True,
    existing_pit_fallback_used: bool = True,
    fallback_reason: str | None = None,
) -> dict:
    """Build a compliant source provenance dict."""
    return {
        "team_stats_source":         team_stats_source,
        "xg_source":                 xg_source,
        "sofascore_used":            sofascore_used,
        "whoscored_used":            whoscored_used,
        "whoscored_fallback_explicit": whoscored_fallback_explicit,
        "existing_pit_fallback_used": existing_pit_fallback_used,
        "fallback_reason":           fallback_reason,
        "source_policy":             POLICY_VERSION,
    }
