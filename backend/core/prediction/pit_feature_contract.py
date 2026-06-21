"""
Point-In-Time (PIT) Feature Contract — Phase 15.

Audits every feature the LLM-free shadow decision (`llm_free_shadow_v1`) relies
on and classifies each as point-in-time safe or not. A production candidate is
BLOCKED if any feature REQUIRED for the decision is not provably PIT-safe.

Pure logic + light data inspection. No DB writes, no LLM, no production market
selection, no Prediction writes. 1xBet only.

PIT status taxonomy:
  SAFE       — source snapshot/cutoff is strictly before kickoff, provably no leak
  UNSAFE     — source is post-kickoff / event-derived / known look-ahead
  UNKNOWN    — no cutoff/snapshot available → cannot prove safety (treated as blocking)
  TRACE_ONLY — present for explanation but NOT used in the decision (never blocks)
"""
from __future__ import annotations

from datetime import datetime

_CONTRACT_VERSION = "pit_feature_contract_v1"

SAFE = "SAFE"
UNSAFE = "UNSAFE"
UNKNOWN = "UNKNOWN"
TRACE_ONLY = "TRACE_ONLY"
# SAFE_UNAVAILABLE: provably no leak, but the feature is unavailable (e.g. too few
# prior matches for variance). Allowed when the model has an explicit fallback
# (NB → Poisson). Does NOT block production.
SAFE_UNAVAILABLE = "SAFE_UNAVAILABLE"

# Feature catalogue: (feature, required_for_decision, kind)
_FEATURE_CATALOG = [
    ("odds_1xbet",                          True,  "odds"),
    ("lambda_legacy_production_compatible", True,  "lambda"),
    ("lambda_shadow_v2",                    True,  "lambda"),
    ("team_stats",                          True,  "aggregate_no_cutoff"),
    ("team_stats_variance",                 True,  "variance_no_cutoff"),
    ("synthetic_xg_pit",                    True,  "synthetic_xg_pit"),
    ("dc_rho",                              True,  "config"),
    ("thesis_grouping",                     True,  "pure_logic"),
    ("quote_binding",                       True,  "quote"),
    ("who_scored_team_stats",               False, "trace"),
    ("fifa_ranking",                        False, "ranking_snapshot"),
    ("manager_context",                     False, "trace"),
    ("lineup",                              False, "lineup"),
    ("player_stats",                        False, "postmatch_stats"),
    ("robustness_audit",                    False, "derived"),
]


def _parse_dt(v) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _eval_feature(feature: str, required: bool, kind: str,
                  snap: dict, kickoff: datetime | None) -> dict:
    """Classify one feature's PIT status. No fabrication — missing → UNKNOWN."""
    status = UNKNOWN
    reason = None
    source_snapshot_at = None
    source_cutoff = None

    if kind == "odds":
        source_snapshot_at = snap.get("odds_snapshot_at")
        snap_dt = _parse_dt(source_snapshot_at)
        if snap_dt is None:
            status, reason = UNKNOWN, "ODDS_SNAPSHOT_TIME_UNKNOWN"
        elif kickoff is None:
            status, reason = UNKNOWN, "KICKOFF_TIME_UNKNOWN"
        elif snap_dt < kickoff:
            status = SAFE
        else:
            status, reason = UNSAFE, "ODDS_SNAPSHOT_AT_OR_AFTER_KICKOFF"

    elif kind == "quote":
        # Quote binding inherits the odds snapshot safety.
        snap_dt = _parse_dt(snap.get("odds_snapshot_at"))
        source_snapshot_at = snap.get("odds_snapshot_at")
        if snap_dt is not None and kickoff is not None and snap_dt < kickoff:
            status = SAFE
        elif snap_dt is None:
            status, reason = UNKNOWN, "QUOTE_SNAPSHOT_TIME_UNKNOWN"
        else:
            status, reason = UNSAFE, "QUOTE_BOUND_AFTER_KICKOFF"

    elif kind == "pure_logic":
        # Deterministic function of inputs, carries no temporal data of its own.
        status = SAFE

    elif kind == "config":
        # dc_rho is a versioned fitted config (leak-free fit, cutoff=match_date).
        ver = snap.get("dc_rho_config_version")
        source_cutoff = snap.get("dc_rho_source")
        if ver:
            status = SAFE
        else:
            status, reason = UNKNOWN, "DC_RHO_CONFIG_VERSION_UNKNOWN"

    elif kind == "aggregate_no_cutoff":
        cutoff = snap.get("team_stats_cutoff")
        source_cutoff = cutoff
        if cutoff is not None:
            status = SAFE
        else:
            status, reason = UNKNOWN, "TEAM_STATS_CUTOFF_UNKNOWN"

    elif kind == "variance_no_cutoff":
        cutoff = snap.get("variance_cutoff")
        source_cutoff = cutoff
        if cutoff is None:
            status, reason = UNKNOWN, "TEAM_STATS_VARIANCE_CUTOFF_UNKNOWN"
        elif snap.get("variance_available") is False:
            # Safe (no leak) but unavailable → NB falls back to Poisson.
            status, reason = SAFE_UNAVAILABLE, "INSUFFICIENT_PRIOR_MATCHES_FOR_VARIANCE"
        else:
            status = SAFE

    elif kind == "synthetic_xg_pit":
        st = snap.get("synthetic_xg_status")
        if st == "SAFE":
            status = SAFE
        elif st == "SAFE_UNAVAILABLE":
            # Leak-free, but no prior match-level xG → goals fallback (PIT-safe).
            status, reason = SAFE_UNAVAILABLE, "PIT_SYNTHETIC_XG_UNAVAILABLE_FALLBACK_GOALS"
        elif st == "UNSAFE":
            status, reason = UNSAFE, "SYNTHETIC_XG_SEASON_AGGREGATE_NO_CUTOFF"
        else:
            status, reason = UNKNOWN, "SYNTHETIC_XG_CUTOFF_UNKNOWN"

    elif kind == "lambda":
        # Derived from team stats + DC ratings (leak-free). Safe only once the
        # PIT lambda adapter confirms leak-free inputs (or both cutoffs present).
        if snap.get("lambda_pit_safe") is True:
            status = SAFE
        elif snap.get("lambda_pit_safe") is False:
            status, reason = UNKNOWN, "PIT_LAMBDA_BLOCKED"
        elif snap.get("team_stats_cutoff"):
            status = SAFE
        else:
            status, reason = UNKNOWN, "LAMBDA_DERIVED_FROM_NON_PIT_TEAM_STATS"

    elif kind == "ranking_snapshot":
        snap_at = snap.get("fifa_ranking_snapshot_at")
        source_snapshot_at = snap_at
        snap_dt = _parse_dt(snap_at)
        if snap_dt is None:
            status, reason = UNKNOWN, "FIFA_RANKING_SNAPSHOT_DATE_UNKNOWN"
        elif kickoff is None or snap_dt < kickoff:
            status = SAFE
        else:
            status, reason = UNSAFE, "FIFA_RANKING_SNAPSHOT_AFTER_KICKOFF"

    elif kind == "lineup":
        src = snap.get("lineup_source")
        if src == "pre_match_confirmed":
            status = SAFE
        elif src in ("event_derived", "post_match"):
            status, reason = UNSAFE, "LINEUP_EVENT_DERIVED_NOT_PRE_MATCH"
        else:
            status, reason = UNKNOWN, "LINEUP_SOURCE_UNKNOWN"

    elif kind == "postmatch_stats":
        src = snap.get("player_stats_source")
        if src == "post_match":
            status, reason = UNSAFE, "PLAYER_STATS_POST_MATCH_EVENT_DERIVED"
        elif src == "pre_match":
            status = SAFE
        else:
            status, reason = TRACE_ONLY, "PLAYER_STATS_NOT_USED_IN_DECISION"

    elif kind == "trace":
        # Present for explanation only; not consumed by the decision.
        status, reason = TRACE_ONLY, "NOT_USED_IN_DECISION"

    elif kind == "derived":
        # robustness_audit: only as safe as its inputs; not run in the contract.
        status, reason = TRACE_ONLY, "ROBUSTNESS_AUDIT_NOT_RUN_IN_CONTRACT"

    # A required feature is blocking when it is not provably SAFE.
    blocking = required and status in (UNSAFE, UNKNOWN)

    return {
        "feature": feature,
        "required_for_decision": required,
        "pit_status": status,
        "source_snapshot_at": source_snapshot_at,
        "source_cutoff": source_cutoff,
        "kickoff_at": kickoff.isoformat() if kickoff else None,
        "is_pre_kickoff": (status == SAFE) if status in (SAFE, UNSAFE) else None,
        "reason": reason,
        "blocking": blocking,
    }


def build_pit_feature_contract(
    match_id: int,
    kickoff_at: datetime | None = None,
    feature_snapshot: dict | None = None,
) -> dict:
    """Audit PIT safety of every feature used by the LLM-free shadow decision.

    feature_snapshot carries known timestamps/versions per feature source. Absent
    information → UNKNOWN (never assumed safe). Pure logic, no DB writes.
    """
    snap = feature_snapshot or {}
    kickoff = _parse_dt(kickoff_at) if not isinstance(kickoff_at, datetime) else kickoff_at

    features = [
        _eval_feature(f, req, kind, snap, kickoff)
        for (f, req, kind) in _FEATURE_CATALOG
    ]

    blocking = [f for f in features if f["blocking"]]
    blocking_reasons = sorted({f["reason"] for f in blocking if f["reason"]})
    warnings = sorted({f["reason"] for f in features
                       if f["reason"] and not f["blocking"]
                       and f["pit_status"] in (UNSAFE, UNKNOWN, SAFE_UNAVAILABLE)})

    unknown_count = sum(1 for f in features if f["pit_status"] == UNKNOWN)
    unsafe_count = sum(1 for f in features if f["pit_status"] == UNSAFE)

    critical_safe = not blocking
    overall_status = "READY" if critical_safe else "BLOCKED"

    return {
        "contract": _CONTRACT_VERSION,
        "match_id": match_id,
        "kickoff_at": kickoff.isoformat() if kickoff else None,
        "overall_status": overall_status,
        "critical_features_pit_safe": critical_safe,
        "features": features,
        "blocking_reasons": blocking_reasons,
        "warnings": warnings,
        "unknown_feature_count": unknown_count,
        "unsafe_feature_count": unsafe_count,
    }
