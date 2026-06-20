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
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"
_FREEZE_TIERS = ("ROBUST_WATCHLIST", "SENSITIVE_WATCHLIST")


def _parse_kickoff(match) -> datetime | None:
    return getattr(match, "match_date", None)


def _is_post_kickoff(kickoff: datetime | None, now: datetime) -> bool:
    if kickoff is None:
        return False
    ko = kickoff
    if ko.tzinfo is None:
        ko = ko.replace(tzinfo=timezone.utc)
    return ko <= now


def _freeze_candidate(db, snapshot_id: str, match, cand: dict, now: datetime,
                      allow_post_kickoff: bool) -> tuple[str, dict | None]:
    """Attempt to freeze one candidate. Returns (status, row_dict|None).

    status ∈ {frozen, duplicate, post_kickoff_blocked}.
    """
    from backend.models.database import GraphShadowWatchlistSnapshot

    kickoff = _parse_kickoff(match)
    is_pre_kickoff = not _is_post_kickoff(kickoff, now)
    if not is_pre_kickoff and not allow_post_kickoff:
        return "post_kickoff_blocked", None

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
        result_status="pending",
    )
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
    }

    status = "frozen_forward" if snapshot_mode == "FORWARD" else "frozen_retrospective_debug"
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
        "used_for_final_prediction": False,
        "production_allowed": False,
    }


def run(match_ids: list[int], snapshot_json: str | None = None,
        output_json: str | None = None, require_real_lambda: bool = False,
        trace_versions: list[str] | None = None,
        prob_engine: str = "shadow_v2", selector: str = "shadow_v2",
        include_robustness: bool = True, group_correlated_markets: bool = True,
        allow_post_kickoff: bool = False) -> dict:
    """Freeze pre-kickoff shadow watchlist candidates. Shadow-only."""
    if prob_engine != "shadow_v2":
        raise ValueError(f"freeze requires prob_engine=shadow_v2, got {prob_engine!r}")
    if selector != "shadow_v2":
        raise ValueError(f"freeze requires selector=shadow_v2, got {selector!r}")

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
    counts = {"frozen_forward": 0, "frozen_retrospective_debug": 0,
              "duplicates": 0, "skipped_post_kickoff": 0}

    db = SessionLocal()
    try:
        match_cache: dict[int, object] = {}
        for cand in to_freeze:
            mid = cand.get("match_id")
            if mid not in match_cache:
                match_cache[mid] = db.query(Match).filter(Match.id == mid).first()
            match = match_cache[mid]
            if match is None:
                continue
            status, row = _freeze_candidate(db, snapshot_id, match, cand, now, allow_post_kickoff)
            if status == "frozen_forward":
                counts["frozen_forward"] += 1
                frozen_snapshots.append(row)
            elif status == "frozen_retrospective_debug":
                counts["frozen_retrospective_debug"] += 1
                frozen_snapshots.append(row)
            elif status == "duplicate":
                counts["duplicates"] += 1
            elif status == "post_kickoff_blocked":
                counts["skipped_post_kickoff"] += 1
    finally:
        db.close()

    # Per-match headline skip reasons (no_edge / not_executable)
    skipped_no_edge = sum(1 for p in per_match if p.get("headline_tier") == "NO_EDGE")
    skipped_not_exec = sum(1 for p in per_match
                           if p.get("headline_tier") in ("NOT_EXECUTABLE", "ELIGIBLE_PENDING_ROBUSTNESS"))

    excluded_from_metrics = sum(1 for r in frozen_snapshots if r.get("excluded_from_metrics"))

    summary = {
        "matches_scanned":        len([p for p in per_match if not p.get("skipped")]),
        "watchlist_candidates":   len(to_freeze),
        "frozen_forward":         counts["frozen_forward"],
        "frozen_retrospective_debug": counts["frozen_retrospective_debug"],
        "excluded_from_metrics":  excluded_from_metrics,
        "skipped_no_edge":        skipped_no_edge,
        "skipped_not_executable": skipped_not_exec,
        "skipped_post_kickoff":   counts["skipped_post_kickoff"],
        "duplicates":             counts["duplicates"],
    }

    out = {
        "tool":     "freeze_shadow_watchlist_snapshots",
        "used_for_final_prediction": False,
        "production_write": False,   # shadow-only table; NOT a production write
        "bookmaker": _BOOKMAKER,
        "snapshot_id": snapshot_id,
        "summary":  summary,
        "frozen_snapshots": frozen_snapshots,
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[freeze] Report written to {output_json}")

    return out


def _print_report(out: dict) -> None:
    s = out["summary"]
    print(f"\n{'='*70}")
    print("Freeze Shadow Watchlist Snapshots — Phase 11")
    print(f"  SHADOW_ONLY | NOT_PRODUCTION | bookmaker=1xBet")
    print(f"  snapshot_id={out['snapshot_id']}")
    print(f"{'='*70}")
    print(f"  scanned={s['matches_scanned']}  watchlist_candidates={s['watchlist_candidates']}")
    print(f"  frozen_forward={s['frozen_forward']}  "
          f"frozen_retrospective_debug={s['frozen_retrospective_debug']}  "
          f"excluded_from_metrics={s['excluded_from_metrics']}")
    print(f"  skipped_no_edge={s['skipped_no_edge']}  "
          f"skipped_not_executable={s['skipped_not_executable']}  "
          f"skipped_post_kickoff={s['skipped_post_kickoff']}  duplicates={s['duplicates']}")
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
    ap.add_argument("--match-ids", required=True, help="Comma-separated match IDs")
    ap.add_argument("--snapshot-json", default=None)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--require-real-legacy-lambda", action="store_true")
    ap.add_argument("--trace-version", default="v2")
    ap.add_argument("--prob-engine", default="shadow_v2", help="Must be shadow_v2")
    ap.add_argument("--selector", default="shadow_v2", help="Must be shadow_v2")
    ap.add_argument("--odds-bookmaker", default="1xBet")
    ap.add_argument("--include-robustness", action="store_true")
    ap.add_argument("--group-correlated-markets", action="store_true")
    ap.add_argument("--allow-post-kickoff", action="store_true",
                    help="DEBUG ONLY: allow freezing matches already kicked off")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if args.prob_engine != "shadow_v2":
        print("Error: --prob-engine must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.selector != "shadow_v2":
        print("Error: --selector must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    trace_versions = [v.strip() for v in args.trace_version.split(",") if v.strip()]
    ids = [int(x.strip()) for x in args.match_ids.split(",")]

    out = run(
        match_ids=ids, snapshot_json=args.snapshot_json, output_json=args.output_json,
        require_real_lambda=args.require_real_legacy_lambda,
        trace_versions=trace_versions, prob_engine=args.prob_engine,
        selector=args.selector, include_robustness=args.include_robustness,
        group_correlated_markets=args.group_correlated_markets,
        allow_post_kickoff=args.allow_post_kickoff,
    )
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
