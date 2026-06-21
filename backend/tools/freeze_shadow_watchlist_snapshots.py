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
        return "POST_KICKOFF_BLOCKED"

    if snapshot_mode != "FORWARD":
        return None
    if not _in_freeze_window(kickoff, now, freeze_window_min_hours, freeze_window_max_hours):
        return "OUTSIDE_FREEZE_WINDOW"
    if cand.get("quote_bound") is not True:
        return "QUOTE_NOT_BOUND"
    if cand.get("bookmaker") != _BOOKMAKER:
        return "BOOKMAKER_NOT_1XBET"
    if cand.get("uses_llm") is True:
        return "USES_LLM"
    if cand.get("production_allowed") is True or cand.get("production_candidate_allowed") is True:
        return "PRODUCTION_ALLOWED"
    if cand.get("used_for_final_prediction") is True:
        return "USED_FOR_FINAL_PREDICTION"
    if cand.get("thesis_role") not in ("primary", "standalone", None):
        return "SECONDARY_CORRELATED"
    if not _odds_before_kickoff(cand, kickoff):
        return "ODDS_NOT_PRE_KICKOFF"
    return None


def _skip_key(reason: str) -> str:
    mapping = {
        "POST_KICKOFF_BLOCKED": "skipped_post_kickoff",
        "PIT_LAMBDA_BLOCKED": "skipped_pit_lambda_blocked",
        "NON_PIT_EDGE_REJECTED": "skipped_non_pit_edge_rejected",
        "EDGE_FAILS_UNDER_PIT_LAMBDA": "skipped_edge_fails_under_pit_lambda",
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
        return "PIT_LAMBDA_BLOCKED", cand
    if contract.get("decision_contract") != decision_contract or contract.get("uses_llm") is not False:
        return "NON_PIT_EDGE_REJECTED", cand
    if (contract.get("promotion_gate") or {}).get("reason") == "PIT_LAMBDA_BLOCKED":
        return "PIT_LAMBDA_BLOCKED", cand

    best = contract.get("best_shadow_bet") or {}
    if best.get("status") == "NOT_EXECUTABLE" and (
        (contract.get("promotion_gate") or {}).get("reason") == "PIT_LAMBDA_BLOCKED"
        or best.get("reason") == "PIT_LAMBDA_BLOCKED"
    ):
        return "PIT_LAMBDA_BLOCKED", cand
    if not best.get("market") or best.get("status") in ("NO_EDGE", "NOT_EXECUTABLE"):
        return "EDGE_FAILS_UNDER_PIT_LAMBDA", cand
    if best.get("market") != cand.get("market"):
        return "NON_PIT_EDGE_REJECTED", cand

    pit = contract.get("pit_feature_contract") or {}
    if pit.get("critical_features_pit_safe") is not True:
        return "PIT_LAMBDA_BLOCKED", cand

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

    # Build the grouped watchlist (this is where tiers + thesis grouping come from)
    wl = _watchlist_run(
        match_ids=match_ids, snapshot_json=snapshot_json, output_json=None,
        require_real_lambda=require_real_lambda, trace_versions=trace_versions,
        prob_engine=prob_engine, selector=selector,
        include_robustness=include_robustness,
        group_correlated_markets=True,  # always group so we freeze only primaries
    )

    candidates = wl.get("candidates", [])
    per_match = wl.get("per_match", [])

    # Freeze only ROBUST/SENSITIVE primaries (or standalone). Secondaries are metadata.
    to_freeze = [
        c for c in candidates
        if c.get("tier") in _FREEZE_TIERS
        and c.get("thesis_role") in ("primary", "standalone", None)
    ]

    now = datetime.now(timezone.utc)
    snapshot_id = uuid.uuid4().hex

    frozen_snapshots: list[dict] = []
    counts = {
        "frozen_forward": 0, "frozen_retrospective_debug": 0,
        "would_freeze_forward": 0, "would_freeze_retrospective_debug": 0,
        "duplicates": 0, "skipped_post_kickoff": 0,
        "skipped_pit_lambda_blocked": 0,
        "skipped_non_pit_edge_rejected": 0,
        "skipped_edge_fails_under_pit_lambda": 0,
        "skipped_outside_freeze_window": 0,
    }
    skipped_reasons: dict[str, int] = {}

    db = SessionLocal()
    try:
        match_cache: dict[int, object] = {}
        pit_contract_cache: dict[int, dict] = {}
        for cand in to_freeze:
            mid = cand.get("match_id")
            if mid not in match_cache:
                match_cache[mid] = db.query(Match).filter(Match.id == mid).first()
            match = match_cache[mid]
            if match is None:
                continue
            basic_skip = _candidate_skip_reason(
                cand, match, now, False if use_pit_lambda else allow_post_kickoff,
                freeze_window_min_hours, freeze_window_max_hours,
            )
            if basic_skip:
                key = _skip_key(basic_skip)
                counts[key] = counts.get(key, 0) + 1
                skipped_reasons[basic_skip] = skipped_reasons.get(basic_skip, 0) + 1
                continue

            if use_pit_lambda:
                if mid not in pit_contract_cache:
                    pit_contract_cache[mid] = _pit_contract_candidate(db, int(mid), decision_contract)
                pit_skip, cand = _apply_pit_gate(cand, pit_contract_cache[mid], decision_contract)
                if pit_skip:
                    key = _skip_key(pit_skip)
                    counts[key] = counts.get(key, 0) + 1
                    skipped_reasons[pit_skip] = skipped_reasons.get(pit_skip, 0) + 1
                    continue

            status, row = _freeze_candidate(
                db, snapshot_id, match, cand, now, False if use_pit_lambda else allow_post_kickoff,
                dry_run=dry_run,
                freeze_window_min_hours=freeze_window_min_hours,
                freeze_window_max_hours=freeze_window_max_hours,
            )
            if status == "frozen_forward":
                counts["frozen_forward"] += 1
                frozen_snapshots.append(row)
            elif status == "frozen_retrospective_debug":
                counts["frozen_retrospective_debug"] += 1
                frozen_snapshots.append(row)
            elif status == "would_freeze_forward":
                counts["would_freeze_forward"] += 1
                frozen_snapshots.append(row)
            elif status == "would_freeze_retrospective_debug":
                counts["would_freeze_retrospective_debug"] += 1
                frozen_snapshots.append(row)
            elif status == "duplicate":
                counts["duplicates"] += 1
            elif status == "post_kickoff_blocked":
                counts["skipped_post_kickoff"] += 1
            elif status == "outside_freeze_window":
                counts["skipped_outside_freeze_window"] += 1
    finally:
        db.close()

    # Per-match headline skip reasons (no_edge / not_executable)
    skipped_no_edge = sum(1 for p in per_match if p.get("headline_tier") == "NO_EDGE")
    skipped_not_exec = sum(1 for p in per_match
                           if p.get("headline_tier") in ("NOT_EXECUTABLE", "ELIGIBLE_PENDING_ROBUSTNESS"))

    excluded_from_metrics = sum(1 for r in frozen_snapshots if r.get("excluded_from_metrics"))

    summary = {
        "dry_run":                dry_run,
        "matches_scanned":        len([p for p in per_match if not p.get("skipped")]),
        "watchlist_candidates":   len(to_freeze),
        "eligible_forward_samples": counts["would_freeze_forward"] if dry_run else counts["frozen_forward"],
        "would_freeze":           counts["would_freeze_forward"] + counts["would_freeze_retrospective_debug"],
        "frozen_forward":         counts["frozen_forward"],
        "frozen_retrospective_debug": counts["frozen_retrospective_debug"],
        "excluded_from_metrics":  excluded_from_metrics,
        "skipped_no_edge":        skipped_no_edge,
        "skipped_not_executable": skipped_not_exec,
        "skipped_post_kickoff":   counts["skipped_post_kickoff"],
        "skipped_pit_lambda_blocked": counts["skipped_pit_lambda_blocked"],
        "skipped_non_pit_edge_rejected": counts["skipped_non_pit_edge_rejected"],
        "skipped_edge_fails_under_pit_lambda": counts["skipped_edge_fails_under_pit_lambda"],
        "skipped_outside_freeze_window": counts["skipped_outside_freeze_window"],
        "duplicates":             counts["duplicates"],
        "skipped_reasons":         skipped_reasons,
    }

    out = {
        "tool":     "freeze_shadow_watchlist_snapshots",
        "used_for_final_prediction": False,
        "production_write": False,   # shadow-only table; NOT a production write
        "bookmaker": _BOOKMAKER,
        "dry_run": dry_run,
        "decision_contract": decision_contract,
        "use_pit_lambda": use_pit_lambda,
        "snapshot_id": snapshot_id,
        "summary":  summary,
        "frozen_snapshots": frozen_snapshots,
    }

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
          f"skipped_post_kickoff={s['skipped_post_kickoff']}  duplicates={s['duplicates']}")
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
        out = {
            "tool": "freeze_shadow_watchlist_snapshots",
            "used_for_final_prediction": False,
            "production_write": False,
            "bookmaker": _BOOKMAKER,
            "dry_run": args.dry_run,
            "decision_contract": args.decision_contract,
            "use_pit_lambda": args.use_pit_lambda,
            "snapshot_id": uuid.uuid4().hex,
            "summary": {
                "dry_run": args.dry_run,
                "matches_scanned": 0,
                "watchlist_candidates": 0,
                "eligible_forward_samples": 0,
                "would_freeze": 0,
                "frozen_forward": 0,
                "frozen_retrospective_debug": 0,
                "excluded_from_metrics": 0,
                "skipped_no_edge": 0,
                "skipped_not_executable": 0,
                "skipped_post_kickoff": 0,
                "skipped_pit_lambda_blocked": 0,
                "skipped_non_pit_edge_rejected": 0,
                "skipped_edge_fails_under_pit_lambda": 0,
                "skipped_outside_freeze_window": 0,
                "duplicates": 0,
                "skipped_reasons": {},
            },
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
