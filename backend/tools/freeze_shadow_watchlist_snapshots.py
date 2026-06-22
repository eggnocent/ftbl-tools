"""
Freeze Shadow Watchlist Snapshots — Phase 11.

Freezes point-in-time shadow watchlist candidates (pre-kickoff) into the
shadow-only table graph_shadow_watchlist_snapshots, capturing raw odds, model
prob, edge, robustness, thesis grouping, and warnings at decision time so
results / closing odds / CLV can be filled in later.

SHADOW-ONLY — NEVER writes Prediction or Match.best_bet; never replaces
production market selection; no LLM; no auto bet placement. 1xBet only.
Only the PRIMARY candidate of each robust/sensitive thesis is frozen as
exposure; correlated secondaries are kept as metadata, not separate bets.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"
_FREEZE_TIERS = ("ROBUST_WATCHLIST", "SENSITIVE_WATCHLIST")
_DECISION_CONTRACT = "llm_free_shadow_v1"
_STAGES = (
    "kickoff_window",
    "graph_readiness",
    "odds_1xbet",
    "odds",
    "pit_lambda",
    "decision_contract",
    "selector",
    "thesis_grouping",
    "freeze",
)

POST_KICKOFF_BLOCKED = "POST_KICKOFF_BLOCKED"
FREEZE_WINDOW_TOO_CLOSE = "FREEZE_WINDOW_TOO_CLOSE"
FREEZE_WINDOW_TOO_EARLY = "FREEZE_WINDOW_TOO_EARLY"
NO_1XBET_ODDS = "NO_1XBET_ODDS"
ODDS_NOT_PRE_KICKOFF = "ODDS_NOT_PRE_KICKOFF"
ODDS_STALE = "ODDS_STALE"
ODDS_SNAPSHOT_AT_MISSING = "ODDS_SNAPSHOT_AT_MISSING"
GRAPH_NOT_READY = "GRAPH_NOT_READY"
NO_REAL_LEGACY_LAMBDA = "NO_REAL_LEGACY_LAMBDA"
PIT_LAMBDA_BLOCKED = "PIT_LAMBDA_BLOCKED"
PIT_FEATURE_CONTRACT_BLOCKED = "PIT_FEATURE_CONTRACT_BLOCKED"
NO_EDGE_UNDER_PIT_LAMBDA = "NO_EDGE_UNDER_PIT_LAMBDA"
NOT_EXECUTABLE = "NOT_EXECUTABLE"
NO_PRIMARY_THESIS_CANDIDATE = "NO_PRIMARY_THESIS_CANDIDATE"
DUPLICATE_SNAPSHOT = "DUPLICATE_SNAPSHOT"
UPSTREAM_BLOCKED = "UPSTREAM_BLOCKED"
INTERNAL_ERROR = "INTERNAL_ERROR"
FREEZE_ACCOUNTING_MISMATCH = "FREEZE_ACCOUNTING_MISMATCH"


def _parse_kickoff(match) -> datetime | None:
    return getattr(match, "match_date", None)


def _as_aware_utc(v) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, str):
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_post_kickoff(kickoff: datetime | None, now: datetime) -> bool:
    ko = _as_aware_utc(kickoff)
    if ko is None:
        return False
    return ko <= now


def _odds_before_kickoff(cand: dict, kickoff: datetime | None) -> bool:
    odds_dt = _as_aware_utc(cand.get("odds_snapshot_at"))
    ko = _as_aware_utc(kickoff)
    if odds_dt is None or ko is None:
        return False
    return odds_dt < ko


def _in_freeze_window(kickoff: datetime | None, now: datetime,
                      min_hours: float | None, max_hours: float | None) -> bool:
    ko = _as_aware_utc(kickoff)
    if ko is None:
        return True
    hours = (ko - now).total_seconds() / 3600.0
    if min_hours is not None and hours < min_hours:
        return False
    if max_hours is not None and hours > max_hours:
        return False
    return True


def _hours_to_kickoff(kickoff: datetime | None, now: datetime) -> float | None:
    ko = _as_aware_utc(kickoff)
    if ko is None:
        return None
    return round((ko - now).total_seconds() / 3600.0, 4)


def _sanitize_error(exc: Exception | str) -> str:
    text = str(exc).replace("\n", " ").replace("\r", " ")
    return text[:240]


def _stage(passed, reason: str | None = None) -> dict:
    return {"passed": passed, "reason": reason}


def _new_trace(pm: dict, match, now: datetime) -> dict:
    kickoff = _parse_kickoff(match) if match is not None else None
    fixture = pm.get("fixture")
    if fixture is None and match is not None:
        fixture = f"{getattr(match, 'home_team', '')} vs {getattr(match, 'away_team', '')}".strip()
    return {
        "match_id": pm.get("match_id"),
        "fixture": fixture,
        "kickoff_at": kickoff.isoformat() if kickoff else None,
        "hours_to_kickoff": _hours_to_kickoff(kickoff, now),
        "final_disposition": None,
        "final_reason": None,
        "error_message": None,
        "stages": {name: _stage(None, "NOT_REACHED") for name in _STAGES},
    }


def _set_stage(trace: dict, name: str, passed, reason: str | None = None) -> None:
    trace["stages"][name] = _stage(passed, reason)
    if name == "odds_1xbet":
        trace["stages"]["odds"] = _stage(passed, reason)


def _finalize_trace(trace: dict, disposition: str, reason: str,
                    stage_name: str = "freeze", error_message: str | None = None) -> None:
    trace["final_disposition"] = disposition
    trace["final_reason"] = reason
    if error_message:
        trace["error_message"] = error_message
    if stage_name in trace["stages"] and trace["stages"][stage_name]["passed"] is None:
        _set_stage(trace, stage_name, False, reason)
    if disposition == "SKIPPED" and trace["stages"]["freeze"]["passed"] is None:
        _set_stage(trace, "freeze", False, UPSTREAM_BLOCKED if stage_name != "freeze" else reason)


def _freeze_window_reason(kickoff: datetime | None, now: datetime,
                          min_hours: float | None, max_hours: float | None) -> str | None:
    ko = _as_aware_utc(kickoff)
    if ko is None:
        return None
    hours = (ko - now).total_seconds() / 3600.0
    if min_hours is not None and hours < min_hours:
        return FREEZE_WINDOW_TOO_CLOSE
    if max_hours is not None and hours > max_hours:
        return FREEZE_WINDOW_TOO_EARLY
    return None


def _odds_audit_from_timestamp(odds_snapshot_at, kickoff: datetime | None,
                               now: datetime, market_count: int | None = None) -> dict:
    from backend.core.prediction.forward_odds_status import resolve_forward_odds_status_from_rows

    class _SyntheticOdds:
        bookmaker = _BOOKMAKER

        def __init__(self, fetched_at):
            self.fetched_at = fetched_at

    rows = [] if odds_snapshot_at is None else [_SyntheticOdds(odds_snapshot_at)]
    status = resolve_forward_odds_status_from_rows(
        match_id=0,
        rows=rows,
        bookmaker=_BOOKMAKER,
        now=now,
        kickoff_at=kickoff,
        max_age_hours=24,
    )
    if odds_snapshot_at is None and market_count:
        status["status"] = ODDS_SNAPSHOT_AT_MISSING
        status["reason"] = ODDS_SNAPSHOT_AT_MISSING
        status["odds_available"] = True
        status["market_count"] = market_count
    return {
        **status,
        "market_count": market_count if market_count is not None else status.get("market_count"),
    }


def _odds_audit_for_match(db, match, now: datetime) -> dict:
    from backend.core.prediction.forward_odds_status import resolve_forward_odds_status_from_rows
    from backend.models.database import MatchOdds

    rows = (
        db.query(MatchOdds)
        .filter(MatchOdds.match_id == match.id, MatchOdds.bookmaker == _BOOKMAKER)
        .all()
    )
    return resolve_forward_odds_status_from_rows(
        match_id=int(match.id),
        rows=rows,
        bookmaker=_BOOKMAKER,
        now=now,
        kickoff_at=_parse_kickoff(match),
        max_age_hours=24,
    )


def _candidate_odds_audit(candidates: list[dict], match, now: datetime) -> dict | None:
    stamped = [c for c in candidates if c.get("bookmaker") == _BOOKMAKER and c.get("quote_bound") is True]
    if not stamped:
        return None
    latest = max(
        (_as_aware_utc(c.get("odds_snapshot_at")) for c in stamped if c.get("odds_snapshot_at")),
        default=None,
    )
    if latest is None:
        audit = _odds_audit_from_timestamp(None, _parse_kickoff(match), now, len(stamped))
        audit["odds_available"] = True
        return audit
    return _odds_audit_from_timestamp(latest, _parse_kickoff(match), now, len(stamped))


def _build_accounting_summary(
    *,
    dry_run: bool,
    matches_scanned: int = 0,
    skipped_reasons: dict | None = None,
    frozen_forward: int = 0,
    frozen_retrospective_debug: int = 0,
    would_freeze: int = 0,
    duplicates: int = 0,
    watchlist_candidates: int = 0,
    excluded_from_metrics: int = 0,
) -> dict:
    skipped_reasons = skipped_reasons or {}
    skipped_total = sum(skipped_reasons.values())
    accounting_total = frozen_forward + (would_freeze if dry_run else 0) + skipped_total + duplicates
    unaccounted = matches_scanned - accounting_total
    balanced = unaccounted == 0
    warnings = [] if balanced else [FREEZE_ACCOUNTING_MISMATCH]
    return {
        "dry_run": dry_run,
        "matches_scanned": matches_scanned,
        "watchlist_candidates": watchlist_candidates,
        "eligible_forward_samples": would_freeze if dry_run else frozen_forward,
        "would_freeze": would_freeze,
        "dry_run_would_freeze": would_freeze,
        "frozen_forward": frozen_forward,
        "frozen_retrospective_debug": frozen_retrospective_debug,
        "excluded_from_metrics": excluded_from_metrics,
        "skipped_total": skipped_total,
        "skipped_no_edge": skipped_reasons.get(NO_EDGE_UNDER_PIT_LAMBDA, 0),
        "skipped_not_executable": skipped_reasons.get(NOT_EXECUTABLE, 0),
        "skipped_post_kickoff": skipped_reasons.get(POST_KICKOFF_BLOCKED, 0),
        "skipped_pit_lambda_blocked": skipped_reasons.get(PIT_LAMBDA_BLOCKED, 0),
        "skipped_non_pit_edge_rejected": skipped_reasons.get("NON_PIT_EDGE_REJECTED", 0),
        "skipped_edge_fails_under_pit_lambda": skipped_reasons.get(NO_EDGE_UNDER_PIT_LAMBDA, 0),
        "skipped_outside_freeze_window": (
            skipped_reasons.get(FREEZE_WINDOW_TOO_CLOSE, 0)
            + skipped_reasons.get(FREEZE_WINDOW_TOO_EARLY, 0)
        ),
        "duplicates": duplicates,
        "skipped_reasons": skipped_reasons,
        "accounting": {"balanced": balanced, "unaccounted": unaccounted},
        "warnings": warnings,
    }


def _candidate_skip_reason(cand: dict, match, now: datetime,
                           allow_post_kickoff: bool,
                           freeze_window_min_hours: float | None,
                           freeze_window_max_hours: float | None) -> str | None:
    kickoff = _parse_kickoff(match)
    if not _is_post_kickoff(kickoff, now):
        snapshot_mode = "FORWARD"
    elif allow_post_kickoff:
        snapshot_mode = "RETROSPECTIVE_DEBUG"
    else:
        return POST_KICKOFF_BLOCKED

    if snapshot_mode != "FORWARD":
        return None
    window_reason = _freeze_window_reason(kickoff, now, freeze_window_min_hours, freeze_window_max_hours)
    if window_reason:
        return window_reason
    if cand.get("quote_bound") is not True:
        return NOT_EXECUTABLE
    if cand.get("bookmaker") != _BOOKMAKER:
        return NO_1XBET_ODDS
    if cand.get("uses_llm") is True:
        return "USES_LLM"
    if cand.get("production_allowed") is True or cand.get("production_candidate_allowed") is True:
        return "PRODUCTION_ALLOWED"
    if cand.get("used_for_final_prediction") is True:
        return "USED_FOR_FINAL_PREDICTION"
    if cand.get("thesis_role") not in ("primary", "standalone", None):
        return NO_PRIMARY_THESIS_CANDIDATE
    if not _odds_before_kickoff(cand, kickoff):
        return ODDS_NOT_PRE_KICKOFF
    return None


def _skip_key(reason: str) -> str:
    mapping = {
        POST_KICKOFF_BLOCKED: "skipped_post_kickoff",
        PIT_LAMBDA_BLOCKED: "skipped_pit_lambda_blocked",
        "NON_PIT_EDGE_REJECTED": "skipped_non_pit_edge_rejected",
        "EDGE_FAILS_UNDER_PIT_LAMBDA": "skipped_edge_fails_under_pit_lambda",
        NO_EDGE_UNDER_PIT_LAMBDA: "skipped_edge_fails_under_pit_lambda",
        FREEZE_WINDOW_TOO_CLOSE: "skipped_freeze_window_too_close",
        FREEZE_WINDOW_TOO_EARLY: "skipped_freeze_window_too_early",
    }
    return mapping.get(reason, f"skipped_{reason.lower()}")


def _pit_contract_candidate(db, match_id: int, decision_contract: str) -> dict:
    if decision_contract != _DECISION_CONTRACT:
        raise ValueError(f"unsupported decision_contract={decision_contract!r}")
    from backend.core.prediction.shadow_decision_contract import build_llm_free_shadow_decision
    return build_llm_free_shadow_decision(
        match_id=match_id,
        prob_engine="shadow_v2",
        selector="shadow_v2",
        bookmaker=_BOOKMAKER,
        use_pit_lambda=True,
        db=db,
    )


def _apply_pit_gate(cand: dict, contract: dict | None,
                    decision_contract: str) -> tuple[str | None, dict]:
    """Return (skip_reason, candidate_with_pit_fields)."""
    if not contract:
        return PIT_LAMBDA_BLOCKED, cand
    if contract.get("decision_contract") != decision_contract or contract.get("uses_llm") is not False:
        return "NON_PIT_EDGE_REJECTED", cand
    if (contract.get("promotion_gate") or {}).get("reason") == "PIT_LAMBDA_BLOCKED":
        return PIT_LAMBDA_BLOCKED, cand

    best = contract.get("best_shadow_bet") or {}
    if best.get("status") == "NOT_EXECUTABLE" and (
        (contract.get("promotion_gate") or {}).get("reason") == "PIT_LAMBDA_BLOCKED"
        or best.get("reason") == "PIT_LAMBDA_BLOCKED"
    ):
        return PIT_LAMBDA_BLOCKED, cand
    if not best.get("market") or best.get("status") in ("NO_EDGE", "NOT_EXECUTABLE"):
        return NO_EDGE_UNDER_PIT_LAMBDA, cand
    if best.get("market") != cand.get("market"):
        return NO_EDGE_UNDER_PIT_LAMBDA, cand

    pit = contract.get("pit_feature_contract") or {}
    if pit.get("critical_features_pit_safe") is not True:
        return PIT_FEATURE_CONTRACT_BLOCKED, cand

    out = dict(cand)
    for field in ("side", "line", "raw_odds", "model_prob", "edge", "tier"):
        if best.get(field) is not None:
            out[field] = best.get(field)
    out["decision_contract"] = decision_contract
    out["uses_llm"] = False
    out["use_pit_lambda"] = True
    out["pit_lambda_status"] = "READY"
    out["pit_feature_contract_status"] = pit.get("overall_status") or "READY"
    out["pit_feature_contract"] = pit
    out["model_core_status"] = (
        (contract.get("model_core_status") or {}).get("model_core_status")
    )
    out["production_candidate_allowed"] = False
    out["production_allowed"] = False
    out["used_for_final_prediction"] = False
    return None, out


def _freeze_candidate(db, snapshot_id: str, match, cand: dict, now: datetime,
                      allow_post_kickoff: bool, dry_run: bool = False,
                      freeze_window_min_hours: float | None = None,
                      freeze_window_max_hours: float | None = None) -> tuple[str, dict | None]:
    """Attempt to freeze one candidate. Returns (status, row_dict|None).

    status ∈ {frozen, duplicate, post_kickoff_blocked}.
    """
    from backend.models.database import GraphShadowWatchlistSnapshot

    kickoff = _parse_kickoff(match)
    is_pre_kickoff = not _is_post_kickoff(kickoff, now)
    if not is_pre_kickoff and not allow_post_kickoff:
        return "post_kickoff_blocked", None
    if is_pre_kickoff and not _in_freeze_window(
        kickoff, now, freeze_window_min_hours, freeze_window_max_hours
    ):
        return "outside_freeze_window", None

    odds_snapshot_at = cand.get("odds_snapshot_at")
    market = cand.get("market")

    # Duplicate guard (match_id, market, odds_snapshot_at)
    existing = (db.query(GraphShadowWatchlistSnapshot)
                  .filter(GraphShadowWatchlistSnapshot.match_id == match.id,
                          GraphShadowWatchlistSnapshot.market == market,
                          GraphShadowWatchlistSnapshot.odds_snapshot_at == odds_snapshot_at)
                  .first())
    if existing is not None:
        return "duplicate", None

    rb = cand.get("robustness") or {}
    warnings = cand.get("warnings") or (rb.get("warnings") if rb.get("available") else []) or []
    warnings = list(warnings)
    banner = list(cand.get("warning_banner") or [])
    if cand.get("exposure_banner"):
        banner = list(dict.fromkeys(banner + cand["exposure_banner"]))

    source_cutoff = "season_aggregate_no_explicit_cutoff"
    if "VARIANCE_SOURCE_NOT_POINT_IN_TIME" in warnings and "VARIANCE_SOURCE_NOT_POINT_IN_TIME" not in banner:
        banner.append("VARIANCE_SOURCE_NOT_POINT_IN_TIME")

    # ── PIT hygiene: post-kickoff freeze is RETROSPECTIVE_DEBUG, excluded from metrics ──
    if is_pre_kickoff:
        snapshot_mode = "FORWARD"
        is_retro = False
        excluded = False
        exclusion_reason = None
    else:
        snapshot_mode = "RETROSPECTIVE_DEBUG"
        is_retro = True
        excluded = True
        exclusion_reason = "POST_KICKOFF_DEBUG_FREEZE"
        if "RETROSPECTIVE_DEBUG_NOT_FORWARD_SAMPLE" not in warnings:
            warnings.append("RETROSPECTIVE_DEBUG_NOT_FORWARD_SAMPLE")

    pit = cand.get("pit_feature_contract") or {}
    forward_sample_eligible = bool(
        snapshot_mode == "FORWARD"
        and not excluded
        and cand.get("decision_contract") == _DECISION_CONTRACT
        and cand.get("uses_llm") is False
        and cand.get("use_pit_lambda") is True
        and cand.get("pit_lambda_status") == "READY"
        and (cand.get("pit_feature_contract_status") or pit.get("overall_status")) == "READY"
        and pit.get("critical_features_pit_safe") is True
        and cand.get("production_candidate_allowed") is False
        and cand.get("production_allowed") is False
        and cand.get("used_for_final_prediction") is False
    )

    row = GraphShadowWatchlistSnapshot(
        snapshot_id=snapshot_id,
        match_id=match.id,
        fixture=cand.get("fixture"),
        kickoff_at=kickoff,
        bookmaker=_BOOKMAKER,
        odds_snapshot_at=odds_snapshot_at,
        trace_version=cand.get("trace_version") or "v2",
        prob_engine=cand.get("prob_engine") or "shadow_probability_engine_v2",
        selector_version=cand.get("selector_version") or "shadow_market_selector_v2",
        thesis_id=cand.get("thesis_id"),
        thesis_role=cand.get("thesis_role"),
        market=market,
        side=cand.get("side"),
        line=cand.get("line"),
        raw_odds=cand.get("raw_odds"),
        raw_implied_prob=cand.get("raw_implied_prob"),
        devig_implied_prob=cand.get("devig_implied_prob"),
        model_prob=cand.get("model_prob"),
        edge=cand.get("edge"),
        score=cand.get("score"),
        tier=cand.get("tier"),
        robustness_classification=rb.get("classification") if rb.get("available") else None,
        robustness_pass_rate=rb.get("pass_rate") if rb.get("available") else None,
        min_edge=rb.get("min_edge") if rb.get("available") else None,
        median_edge=rb.get("median_edge") if rb.get("available") else None,
        warnings_json=json.dumps(warnings),
        banner_json=json.dumps(banner),
        correlated_with_json=json.dumps(cand.get("correlated_with") or []),
        used_for_final_prediction=False,
        production_allowed=False,
        frozen_at=now.replace(tzinfo=None),
        source_cutoff=source_cutoff,
        is_pre_kickoff=is_pre_kickoff,
        snapshot_mode=snapshot_mode,
        is_retrospective_debug=is_retro,
        excluded_from_metrics=excluded,
        exclusion_reason=exclusion_reason,
        decision_contract=cand.get("decision_contract"),
        uses_llm=bool(cand.get("uses_llm", False)),
        use_pit_lambda=bool(cand.get("use_pit_lambda", False)),
        pit_lambda_status=cand.get("pit_lambda_status"),
        pit_feature_contract_status=cand.get("pit_feature_contract_status") or pit.get("overall_status"),
        model_core_status=cand.get("model_core_status"),
        production_candidate_allowed=bool(cand.get("production_candidate_allowed", False)),
        forward_sample_eligible=forward_sample_eligible,
        result_status="pending",
    )
    if not dry_run:
        db.add(row)
        db.commit()

    pit_provenance = {
        "frozen_at":             now.isoformat(),
        "kickoff_at":            kickoff.isoformat() if kickoff else None,
        "odds_snapshot_at":      odds_snapshot_at,
        "source_cutoff":         source_cutoff,
        "is_pre_kickoff":        is_pre_kickoff,
        "snapshot_mode":         snapshot_mode,
        "excluded_from_metrics": excluded,
        "warnings":              warnings,
        "decision_contract":     cand.get("decision_contract"),
        "uses_llm":              bool(cand.get("uses_llm", False)),
        "use_pit_lambda":        bool(cand.get("use_pit_lambda", False)),
        "pit_lambda_status":     cand.get("pit_lambda_status"),
        "pit_feature_contract_status": cand.get("pit_feature_contract_status") or pit.get("overall_status"),
        "model_core_status":     cand.get("model_core_status"),
        "production_candidate_allowed": bool(cand.get("production_candidate_allowed", False)),
        "forward_sample_eligible": forward_sample_eligible,
    }

    status = ("would_freeze_forward" if dry_run and snapshot_mode == "FORWARD"
              else "would_freeze_retrospective_debug" if dry_run
              else "frozen_forward" if snapshot_mode == "FORWARD"
              else "frozen_retrospective_debug")
    return status, {
        "snapshot_id":   snapshot_id,
        "match_id":      match.id,
        "fixture":       cand.get("fixture"),
        "thesis_id":     cand.get("thesis_id"),
        "thesis_role":   cand.get("thesis_role"),
        "market":        market,
        "side":          cand.get("side"),
        "line":          cand.get("line"),
        "raw_odds":      cand.get("raw_odds"),
        "raw_implied_prob": cand.get("raw_implied_prob"),
        "devig_implied_prob": cand.get("devig_implied_prob"),
        "model_prob":    cand.get("model_prob"),
        "edge":          cand.get("edge"),
        "tier":          cand.get("tier"),
        "robustness":    rb,
        "warnings":      warnings,
        "warning_banner": banner,
        "correlated_with": cand.get("correlated_with") or [],
        "kickoff_at":    kickoff.isoformat() if kickoff else None,
        "odds_snapshot_at": odds_snapshot_at,
        "frozen_at":     now.isoformat(),
        "is_pre_kickoff": is_pre_kickoff,
        "source_cutoff": source_cutoff,
        "snapshot_mode": snapshot_mode,
        "is_retrospective_debug": is_retro,
        "excluded_from_metrics": excluded,
        "exclusion_reason": exclusion_reason,
        "pit_provenance": pit_provenance,
        "decision_contract": cand.get("decision_contract"),
        "uses_llm": bool(cand.get("uses_llm", False)),
        "use_pit_lambda": bool(cand.get("use_pit_lambda", False)),
        "pit_lambda_status": cand.get("pit_lambda_status"),
        "pit_feature_contract_status": cand.get("pit_feature_contract_status") or pit.get("overall_status"),
        "model_core_status": cand.get("model_core_status"),
        "production_candidate_allowed": bool(cand.get("production_candidate_allowed", False)),
        "forward_sample_eligible": forward_sample_eligible,
        "used_for_final_prediction": False,
        "production_allowed": False,
    }


def run(match_ids: list[int], snapshot_json: str | None = None,
        output_json: str | None = None, require_real_lambda: bool = False,
        trace_versions: list[str] | None = None,
        prob_engine: str = "shadow_v2", selector: str = "shadow_v2",
        include_robustness: bool = True, group_correlated_markets: bool = True,
        allow_post_kickoff: bool = False, use_pit_lambda: bool = False,
        decision_contract: str | None = None, dry_run: bool = False,
        freeze_window_min_hours: float | None = None,
        freeze_window_max_hours: float | None = None) -> dict:
    """Freeze pre-kickoff shadow watchlist candidates. Shadow-only."""
    if prob_engine != "shadow_v2":
        raise ValueError(f"freeze requires prob_engine=shadow_v2, got {prob_engine!r}")
    if selector != "shadow_v2":
        raise ValueError(f"freeze requires selector=shadow_v2, got {selector!r}")
    if use_pit_lambda and decision_contract != _DECISION_CONTRACT:
        raise ValueError("--use-pit-lambda requires --decision-contract llm_free_shadow_v1")

    from backend.models.database import SessionLocal, Match, init_db
    from backend.tools.build_shadow_watchlist import run as _watchlist_run

    init_db()  # ensure shadow table exists (idempotent)
    now = datetime.now(timezone.utc)
    snapshot_id = uuid.uuid4().hex

    def _empty_summary(matches_scanned: int = 0, skipped_reasons: dict | None = None,
                       frozen_forward: int = 0, frozen_retrospective_debug: int = 0,
                       would_freeze: int = 0, duplicates: int = 0,
                       watchlist_candidates: int = 0,
                       excluded_from_metrics: int = 0) -> dict:
        return _build_accounting_summary(
            dry_run=dry_run,
            matches_scanned=matches_scanned,
            skipped_reasons=skipped_reasons,
            frozen_forward=frozen_forward,
            frozen_retrospective_debug=frozen_retrospective_debug,
            would_freeze=would_freeze,
            duplicates=duplicates,
            watchlist_candidates=watchlist_candidates,
            excluded_from_metrics=excluded_from_metrics,
        )

    def _build_out(summary: dict, frozen_snapshots: list[dict],
                   eligibility_traces: list[dict]) -> dict:
        return {
            "tool": "freeze_shadow_watchlist_snapshots",
            "used_for_final_prediction": False,
            "production_write": False,
            "bookmaker": _BOOKMAKER,
            "dry_run": dry_run,
            "decision_contract": decision_contract,
            "use_pit_lambda": use_pit_lambda,
            "snapshot_id": snapshot_id,
            "summary": summary,
            "eligibility_traces": eligibility_traces,
            "frozen_snapshots": frozen_snapshots,
            # Phase 34 — model scope provenance (freeze tool is NT-only)
            "scope_provenance": {
                "model_scope":         "national_team",
                "model_family":        "national_team_v1",
                "scope_router_reason": "NT_COMPETITION_SCOPE_TOOL",
                "nt_guards_applicable":     True,
                "league_guards_applicable": False,
            },
        }

    db = SessionLocal()
    try:
        try:
            # Build the grouped watchlist (this is where tiers + thesis grouping come from).
            wl = _watchlist_run(
                match_ids=match_ids, snapshot_json=snapshot_json, output_json=None,
                require_real_lambda=require_real_lambda, trace_versions=trace_versions,
                prob_engine=prob_engine, selector=selector,
                include_robustness=include_robustness,
                group_correlated_markets=True,  # always group so we freeze only primaries
            )
        except Exception as exc:
            skipped_reasons = {INTERNAL_ERROR: len(match_ids)}
            traces = []
            for mid in match_ids:
                match = db.query(Match).filter(Match.id == int(mid)).first()
                trace = _new_trace({"match_id": int(mid)}, match, now)
                _set_stage(trace, "kickoff_window", True, None)
                _set_stage(trace, "graph_readiness", False, INTERNAL_ERROR)
                _finalize_trace(trace, "SKIPPED", INTERNAL_ERROR, "graph_readiness",
                                _sanitize_error(exc))
                traces.append(trace)
            summary = _empty_summary(matches_scanned=len(match_ids),
                                     skipped_reasons=skipped_reasons)
            out = _build_out(summary, [], traces)
            if output_json:
                Path(output_json).write_text(json.dumps(out, indent=2, default=str))
                logger.info(f"[freeze] Report written to {output_json}")
            return out

        candidates = wl.get("candidates", [])
        per_match = wl.get("per_match", [])

        # Freeze only ROBUST/SENSITIVE primaries (or standalone). Secondaries are metadata.
        to_freeze = [
            c for c in candidates
            if c.get("tier") in _FREEZE_TIERS
            and c.get("thesis_role") in ("primary", "standalone", None)
        ]

        candidates_by_match: dict[int, list[dict]] = {}
        for cand in candidates:
            if cand.get("match_id") is not None:
                candidates_by_match.setdefault(int(cand["match_id"]), []).append(cand)
        to_freeze_by_match: dict[int, list[dict]] = {}
        for cand in to_freeze:
            if cand.get("match_id") is not None:
                to_freeze_by_match.setdefault(int(cand["match_id"]), []).append(cand)

        frozen_snapshots: list[dict] = []
        eligibility_traces: list[dict] = []
        traces_by_match: dict[int, dict] = {}
        match_cache: dict[int, object] = {}
        pit_contract_cache: dict[int, dict] = {}

        for pm in per_match:
            mid = pm.get("match_id")
            if mid is None:
                continue
            mid = int(mid)
            if mid not in match_cache:
                match_cache[mid] = db.query(Match).filter(Match.id == mid).first()
            match = match_cache[mid]
            trace = _new_trace(pm, match, now)
            traces_by_match[mid] = trace
            eligibility_traces.append(trace)

            if match is None:
                _set_stage(trace, "kickoff_window", True, None)
                _set_stage(trace, "graph_readiness", False, GRAPH_NOT_READY)
                _finalize_trace(trace, "SKIPPED", GRAPH_NOT_READY, "graph_readiness")
                continue

            kickoff = _parse_kickoff(match)
            if _is_post_kickoff(kickoff, now) and not (allow_post_kickoff and not use_pit_lambda):
                _set_stage(trace, "kickoff_window", False, POST_KICKOFF_BLOCKED)
                _finalize_trace(trace, "SKIPPED", POST_KICKOFF_BLOCKED, "kickoff_window")
                continue
            window_reason = _freeze_window_reason(
                kickoff, now, freeze_window_min_hours, freeze_window_max_hours
            )
            if window_reason:
                _set_stage(trace, "kickoff_window", False, window_reason)
                _finalize_trace(trace, "SKIPPED", window_reason, "kickoff_window")
                continue
            _set_stage(trace, "kickoff_window", True, None)

            if pm.get("error"):
                _set_stage(trace, "graph_readiness", False, GRAPH_NOT_READY)
                _finalize_trace(trace, "SKIPPED", GRAPH_NOT_READY, "graph_readiness",
                                _sanitize_error(pm.get("error")))
                continue
            if pm.get("skipped"):
                reason = NO_REAL_LEGACY_LAMBDA if pm.get("reason") == "real_lambda_not_available" else GRAPH_NOT_READY
                _set_stage(trace, "graph_readiness", False, reason)
                _finalize_trace(trace, "SKIPPED", reason, "graph_readiness")
                continue
            _set_stage(trace, "graph_readiness", True, None)

            if _is_post_kickoff(kickoff, now) and allow_post_kickoff and not use_pit_lambda:
                trace["odds_audit"] = {
                    "odds_available": True,
                    "bookmaker": _BOOKMAKER,
                    "odds_snapshot_at": None,
                    "is_pre_kickoff": False,
                    "age_hours": None,
                    "market_count": len(candidates_by_match.get(mid, [])),
                    "status": "RETROSPECTIVE_DEBUG",
                }
                _set_stage(trace, "odds_1xbet", True, "RETROSPECTIVE_DEBUG")
            else:
                odds_audit = _odds_audit_for_match(db, match, now)
                trace["odds_audit"] = odds_audit
                if odds_audit["status"] != "OK":
                    _set_stage(trace, "odds_1xbet", False, odds_audit["status"])
                    _finalize_trace(trace, "SKIPPED", odds_audit["status"], "odds_1xbet")
                    continue
                _set_stage(trace, "odds_1xbet", True, None)

            headline = pm.get("headline_tier")
            if headline == "NO_EDGE":
                _set_stage(trace, "selector", False, NO_EDGE_UNDER_PIT_LAMBDA)
                _finalize_trace(trace, "SKIPPED", NO_EDGE_UNDER_PIT_LAMBDA, "selector")
                continue
            if headline in ("NOT_EXECUTABLE", "ELIGIBLE_PENDING_ROBUSTNESS", "ERROR"):
                _set_stage(trace, "selector", False, NOT_EXECUTABLE)
                _finalize_trace(trace, "SKIPPED", NOT_EXECUTABLE, "selector")
                continue
            _set_stage(trace, "selector", True, None)

            if not to_freeze_by_match.get(mid):
                _set_stage(trace, "thesis_grouping", False, NO_PRIMARY_THESIS_CANDIDATE)
                _finalize_trace(trace, "SKIPPED", NO_PRIMARY_THESIS_CANDIDATE, "thesis_grouping")
                continue
            _set_stage(trace, "thesis_grouping", True, None)

        for cand in to_freeze:
            mid = cand.get("match_id")
            if mid is None:
                continue
            mid = int(mid)
            trace = traces_by_match.get(mid)
            if trace is None or trace.get("final_reason") is not None:
                continue
            match = match_cache.get(mid)
            if match is None:
                continue
            try:
                basic_skip = _candidate_skip_reason(
                    cand, match, now, False if use_pit_lambda else allow_post_kickoff,
                    freeze_window_min_hours, freeze_window_max_hours,
                )
                if basic_skip:
                    _set_stage(trace, "freeze", False, basic_skip)
                    _finalize_trace(trace, "SKIPPED", basic_skip, "freeze")
                    continue

                if use_pit_lambda:
                    if mid not in pit_contract_cache:
                        pit_contract_cache[mid] = _pit_contract_candidate(db, int(mid), decision_contract)
                    pit_skip, cand = _apply_pit_gate(cand, pit_contract_cache[mid], decision_contract)
                    if pit_skip:
                        if pit_skip == PIT_LAMBDA_BLOCKED:
                            _set_stage(trace, "pit_lambda", False, pit_skip)
                        elif pit_skip == PIT_FEATURE_CONTRACT_BLOCKED:
                            _set_stage(trace, "pit_lambda", True, None)
                            _set_stage(trace, "decision_contract", False, pit_skip)
                        elif pit_skip == NO_EDGE_UNDER_PIT_LAMBDA:
                            _set_stage(trace, "pit_lambda", True, None)
                            _set_stage(trace, "decision_contract", True, None)
                            _set_stage(trace, "selector", False, pit_skip)
                        else:
                            _set_stage(trace, "decision_contract", False, pit_skip)
                        _finalize_trace(trace, "SKIPPED", pit_skip, "freeze")
                        continue
                    _set_stage(trace, "pit_lambda", True, None)
                    _set_stage(trace, "decision_contract", True, None)
                else:
                    _set_stage(trace, "pit_lambda", None, "NOT_REQUIRED")
                    _set_stage(trace, "decision_contract", None, "NOT_REQUIRED")

                status, row = _freeze_candidate(
                    db, snapshot_id, match, cand, now, False if use_pit_lambda else allow_post_kickoff,
                    dry_run=dry_run,
                    freeze_window_min_hours=freeze_window_min_hours,
                    freeze_window_max_hours=freeze_window_max_hours,
                )
            except Exception as exc:
                _set_stage(trace, "freeze", False, INTERNAL_ERROR)
                _finalize_trace(trace, "SKIPPED", INTERNAL_ERROR, "freeze",
                                _sanitize_error(exc))
                continue

            if status == "frozen_forward":
                frozen_snapshots.append(row)
                _set_stage(trace, "freeze", True, None)
                _finalize_trace(trace, "FROZEN", "FROZEN_FORWARD", "freeze")
            elif status == "frozen_retrospective_debug":
                frozen_snapshots.append(row)
                _set_stage(trace, "freeze", True, None)
                _finalize_trace(trace, "FROZEN", "FROZEN_RETROSPECTIVE_DEBUG", "freeze")
            elif status == "would_freeze_forward":
                frozen_snapshots.append(row)
                _set_stage(trace, "freeze", True, None)
                _finalize_trace(trace, "WOULD_FREEZE", "WOULD_FREEZE_FORWARD", "freeze")
            elif status == "would_freeze_retrospective_debug":
                frozen_snapshots.append(row)
                _set_stage(trace, "freeze", True, None)
                _finalize_trace(trace, "WOULD_FREEZE", "WOULD_FREEZE_RETROSPECTIVE_DEBUG", "freeze")
            elif status == "duplicate":
                _set_stage(trace, "freeze", False, DUPLICATE_SNAPSHOT)
                _finalize_trace(trace, "DUPLICATE", DUPLICATE_SNAPSHOT, "freeze")
            elif status == "post_kickoff_blocked":
                _set_stage(trace, "freeze", False, POST_KICKOFF_BLOCKED)
                _finalize_trace(trace, "SKIPPED", POST_KICKOFF_BLOCKED, "freeze")
            elif status == "outside_freeze_window":
                reason = _freeze_window_reason(_parse_kickoff(match), now, freeze_window_min_hours,
                                               freeze_window_max_hours) or FREEZE_WINDOW_TOO_EARLY
                _set_stage(trace, "freeze", False, reason)
                _finalize_trace(trace, "SKIPPED", reason, "freeze")

        for trace in eligibility_traces:
            if trace.get("final_reason") is None:
                _set_stage(trace, "freeze", False, INTERNAL_ERROR)
                _finalize_trace(trace, "SKIPPED", INTERNAL_ERROR, "freeze",
                                "trace_completed_without_disposition")

        skipped_reasons: dict[str, int] = {}
        for trace in eligibility_traces:
            if trace.get("final_disposition") == "SKIPPED":
                reason = trace.get("final_reason") or INTERNAL_ERROR
                skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1

        frozen_forward = sum(1 for t in eligibility_traces if t.get("final_reason") == "FROZEN_FORWARD")
        frozen_retrospective_debug = sum(
            1 for t in eligibility_traces if t.get("final_reason") == "FROZEN_RETROSPECTIVE_DEBUG"
        )
        would_freeze = sum(1 for t in eligibility_traces if t.get("final_reason") == "WOULD_FREEZE_FORWARD")
        duplicates = sum(1 for t in eligibility_traces if t.get("final_disposition") == "DUPLICATE")
        excluded_from_metrics = sum(1 for r in frozen_snapshots if r.get("excluded_from_metrics"))

        summary = _empty_summary(
            matches_scanned=len(eligibility_traces),
            skipped_reasons=skipped_reasons,
            frozen_forward=frozen_forward,
            frozen_retrospective_debug=frozen_retrospective_debug,
            would_freeze=would_freeze,
            duplicates=duplicates,
            watchlist_candidates=len(to_freeze),
            excluded_from_metrics=excluded_from_metrics,
        )
        # Backward-compatible headline counters from the watchlist report. The
        # accounting invariant itself is trace-based via skipped_reasons.
        summary["skipped_no_edge"] = max(
            summary["skipped_no_edge"],
            sum(1 for p in per_match if p.get("headline_tier") == "NO_EDGE"),
        )
        summary["skipped_not_executable"] = max(
            summary["skipped_not_executable"],
            sum(1 for p in per_match
                if p.get("headline_tier") in ("NOT_EXECUTABLE", "ELIGIBLE_PENDING_ROBUSTNESS")),
        )
        out = _build_out(summary, frozen_snapshots, eligibility_traces)
    finally:
        db.close()

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[freeze] Report written to {output_json}")

    return out


def _resolve_match_ids_from_window(from_now: bool, hours_ahead: float,
                                   freeze_window_min_hours: float | None,
                                   freeze_window_max_hours: float | None) -> list[int]:
    if not from_now:
        return []
    from backend.models.database import SessionLocal, Match

    now = datetime.now(timezone.utc)
    start = now
    end = now + timedelta(hours=hours_ahead)
    db = SessionLocal()
    try:
        rows = (
            db.query(Match)
            .filter(Match.match_date != None)  # noqa: E711
            .all()
        )
        ids: list[int] = []
        for m in rows:
            ko = _as_aware_utc(m.match_date)
            if ko is None or ko <= start or ko > end:
                continue
            if not _in_freeze_window(ko, now, freeze_window_min_hours, freeze_window_max_hours):
                continue
            ids.append(int(m.id))
        return ids
    finally:
        db.close()


def _print_report(out: dict) -> None:
    s = out["summary"]
    print(f"\n{'='*70}")
    print("Freeze Shadow Watchlist Snapshots — Phase 11")
    print(f"  SHADOW_ONLY | NOT_PRODUCTION | bookmaker=1xBet")
    print(f"  snapshot_id={out['snapshot_id']}")
    print(f"{'='*70}")
    print(f"  dry_run={s.get('dry_run', False)}  scanned={s['matches_scanned']}  "
          f"watchlist_candidates={s['watchlist_candidates']}")
    print(f"  frozen_forward={s['frozen_forward']}  "
          f"frozen_retrospective_debug={s['frozen_retrospective_debug']}  "
          f"would_freeze={s.get('would_freeze', 0)}  excluded_from_metrics={s['excluded_from_metrics']}")
    print(f"  skipped_no_edge={s['skipped_no_edge']}  "
          f"skipped_not_executable={s['skipped_not_executable']}  "
          f"skipped_post_kickoff={s['skipped_post_kickoff']}  "
          f"skipped_total={s.get('skipped_total', 0)}  duplicates={s['duplicates']}")
    acct = s.get("accounting") or {}
    print(f"  accounting_balanced={acct.get('balanced')}  "
          f"unaccounted={acct.get('unaccounted')}")
    if s.get("skipped_reasons"):
        print(f"  skipped_reasons={s['skipped_reasons']}")
    if out["frozen_snapshots"]:
        print(f"\n  Frozen:")
        for r in out["frozen_snapshots"]:
            print(f"    [{r['tier']} / {r['snapshot_mode']}] {r['match_id']} {r['fixture']} — "
                  f"{r['market']} @ {r['raw_odds']} (1xBet)  [{r['thesis_id']}:{r['thesis_role']}]")
            print(f"        model={r['model_prob']}  implied={r['devig_implied_prob']}  "
                  f"edge={r['edge']}  kickoff={r['kickoff_at']}  pre_kickoff={r['is_pre_kickoff']}")
            if r.get("excluded_from_metrics"):
                print(f"        ⚠ EXCLUDED_FROM_METRICS reason={r.get('exclusion_reason')}")
            print(f"        warnings={r['warnings']}")
            print(f"        production_allowed={r['production_allowed']}  "
                  f"used_for_final_prediction={r['used_for_final_prediction']}")
    else:
        print(f"\n  Nothing frozen.")
    print(f"{'='*70}\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Freeze Shadow Watchlist Snapshots (Phase 11)")
    ap.add_argument("--match-ids", default=None, help="Comma-separated match IDs")
    ap.add_argument("--from-now", action="store_true",
                    help="Resolve scheduled matches from now through --hours-ahead")
    ap.add_argument("--hours-ahead", type=float, default=72.0)
    ap.add_argument("--snapshot-json", default=None)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--require-real-legacy-lambda", action="store_true")
    ap.add_argument("--use-pit-lambda", action="store_true")
    ap.add_argument("--decision-contract", default=None)
    ap.add_argument("--trace-version", default="v2")
    ap.add_argument("--prob-engine", default="shadow_v2", help="Must be shadow_v2")
    ap.add_argument("--selector", default="shadow_v2", help="Must be shadow_v2")
    ap.add_argument("--odds-bookmaker", default="1xBet")
    ap.add_argument("--include-robustness", action="store_true")
    ap.add_argument("--group-correlated-markets", action="store_true")
    ap.add_argument("--allow-post-kickoff", action="store_true",
                    help="DEBUG ONLY: allow freezing matches already kicked off")
    ap.add_argument("--freeze-window-min-hours", type=float, default=None)
    ap.add_argument("--freeze-window-max-hours", type=float, default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if args.prob_engine != "shadow_v2":
        print("Error: --prob-engine must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.selector != "shadow_v2":
        print("Error: --selector must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    trace_versions = [v.strip() for v in args.trace_version.split(",") if v.strip()]
    ids = [int(x.strip()) for x in args.match_ids.split(",")] if args.match_ids else []
    if args.from_now:
        ids = _resolve_match_ids_from_window(
            True, args.hours_ahead, args.freeze_window_min_hours, args.freeze_window_max_hours
        )
    if not ids:
        summary = _build_accounting_summary(dry_run=args.dry_run)
        out = {
            "tool": "freeze_shadow_watchlist_snapshots",
            "used_for_final_prediction": False,
            "production_write": False,
            "bookmaker": _BOOKMAKER,
            "dry_run": args.dry_run,
            "decision_contract": args.decision_contract,
            "use_pit_lambda": args.use_pit_lambda,
            "snapshot_id": uuid.uuid4().hex,
            "summary": summary,
            "eligibility_traces": [],
            "frozen_snapshots": [],
        }
        if args.output_json:
            Path(args.output_json).write_text(json.dumps(out, indent=2, default=str))
        if not args.quiet:
            _print_report(out)
        return

    out = run(
        match_ids=ids, snapshot_json=args.snapshot_json, output_json=args.output_json,
        require_real_lambda=args.require_real_legacy_lambda,
        trace_versions=trace_versions, prob_engine=args.prob_engine,
        selector=args.selector, include_robustness=args.include_robustness,
        group_correlated_markets=args.group_correlated_markets,
        allow_post_kickoff=args.allow_post_kickoff,
        use_pit_lambda=args.use_pit_lambda,
        decision_contract=args.decision_contract,
        dry_run=args.dry_run,
        freeze_window_min_hours=args.freeze_window_min_hours,
        freeze_window_max_hours=args.freeze_window_max_hours,
    )
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
