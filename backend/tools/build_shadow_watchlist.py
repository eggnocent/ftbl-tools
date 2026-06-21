"""
Shadow Watchlist Reporter — Phase 10.

Builds a shadow-only watchlist of robustness-gated candidate bets across matches.
Reuses simulate_graph_shadow_markets (selector shadow_v2) + optional
audit_totals_edge_robustness for robustness classification, then assigns a
shadow recommendation tier per candidate.

Shadow-only — NEVER touches production:
  no Prediction rows, no Match.best_bet, no production market selection,
  no LLM, no auto bet placement. 1xBet odds only.

Output: JSON report (no DB writes). An optional shadow-only DB table is
deferred this phase (JSON-only report by design).
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"
_SELECTOR_VERSION = "shadow_market_selector_v2"
_PROB_ENGINE = "shadow_probability_engine_v2"

# Warning banner — guards against accidental production use.
_BANNER = ["SHADOW_ONLY", "UNCALIBRATED", "NOT_PRODUCTION", "DO_NOT_PLACE_BET_AUTOMATICALLY",
           "LLM_FREE_SHADOW_CANDIDATE", "NOT_PRODUCTION_READY", "WAITING_FORWARD_VALIDATION"]

# Headline tier priority (best → worst) for per-match classification.
_TIER_PRIORITY = [
    "ROBUST_WATCHLIST",
    "SENSITIVE_WATCHLIST",
    "FRAGILE_REJECTED",
    "NO_EDGE",
    "NOT_EXECUTABLE",
    "ELIGIBLE_PENDING_ROBUSTNESS",
]


# ── Market id parsing ──────────────────────────────────────────────────────────

def _parse_side_line(market_id: str, market_type: str) -> tuple[str | None, float | None]:
    """Extract (side, line) from a market id like UNDER_2_5 / AH_HOME_-0_5 / 1X2_HOME."""
    if market_type == "TOTALS":
        parts = market_id.split("_")
        side = "under" if market_id.startswith("UNDER") else "over"
        try:
            line = float(parts[-2] + "." + parts[-1])
        except (ValueError, IndexError):
            line = None
        return side, line
    if market_type == "AH_PROXY":
        side = "home" if "HOME" in market_id else "away"
        return side, None
    if market_type == "1X2":
        return market_id.split("_")[-1].lower(), None
    if market_type == "BTTS":
        return market_id.split("_")[-1].lower(), None
    if market_type == "DC":
        return market_id.split("_")[-1], None
    return None, None


# ── Robustness per candidate ───────────────────────────────────────────────────

def _robustness_for(match_id: int, market: str, snapshot_json: str | None,
                    trace_versions: list[str]) -> dict | None:
    """Run the robustness audit for one market. Returns the {classification,...} dict."""
    from backend.tools.audit_totals_edge_robustness import run as _rob_run
    try:
        out = _rob_run(
            match_id=match_id, market=market,
            snapshot_json=snapshot_json, output_json=None,
            require_real_lambda=False, trace_versions=trace_versions,
            prob_engine="shadow_v2", selector="shadow_v2",
        )
        rb = out.get("robustness") or {}
        va = out.get("variance_audit") or {}
        return {
            "classification": rb.get("classification"),
            "pass_rate":      rb.get("pass_rate"),
            "min_edge":       rb.get("min_edge"),
            "median_edge":    rb.get("median_edge"),
            "warnings":       va.get("warnings", []),
        }
    except Exception as e:
        logger.warning(f"  robustness audit failed for {match_id}/{market}: {e}")
        return None


def _parity_for(match_id: int, market: str) -> dict | None:
    """Run the production-parity audit for one market → model-core status labels.

    Returns {model_core_status, source_sensitivity, production_candidate_allowed}.
    model_core_status maps PRODUCTION_COMPATIBLE_ROBUST → ROBUST_WITHIN_PRODUCTION_COMPATIBLE_LAMBDA.
    """
    from backend.tools.audit_shadow_lambda_production_parity import run as _parity_run
    try:
        out = _parity_run(match_ids=[match_id], target_market=market,
                          prob_engine="shadow_v2", selector="shadow_v2")
        a = (out.get("audits") or [{}])[0]
        tm = a.get("target_market") or {}
        cls = tm.get("classification")
        status = ("ROBUST_WITHIN_PRODUCTION_COMPATIBLE_LAMBDA"
                  if cls == "PRODUCTION_COMPATIBLE_ROBUST" else cls)
        return {
            "model_core_status": status,
            "source_sensitivity": tm.get("source_sensitivity"),
            "production_candidate_allowed": tm.get("production_candidate_allowed", False),
        }
    except Exception as e:
        logger.warning(f"  parity audit failed for {match_id}/{market}: {e}")
        return None


# ── Per-match watchlist ────────────────────────────────────────────────────────

def _candidate_row(match_id: int, fixture: str, league: str, cand: dict,
                   robustness: dict, tier: str, parity: dict | None = None) -> dict:
    side, line = _parse_side_line(cand.get("market", ""), cand.get("market_type", ""))
    # Model-core status from optional parity audit (Phase 12.5): never plain "robust".
    p = parity or {}
    model_core_status = p.get("model_core_status") or "PENDING_PARITY_AUDIT"
    source_sensitivity = p.get("source_sensitivity") or "UNKNOWN_UNTIL_PARITY_AUDIT"
    return {
        "match_id":           match_id,
        "fixture":            fixture,
        "league":             league,
        "market":             cand.get("market"),
        "market_type":        cand.get("market_type"),
        "side":               side,
        "line":               line,
        "bookmaker":          _BOOKMAKER,
        "raw_odds":           cand.get("raw_odds"),
        "quote_bound":        cand.get("quote_bound", False),
        "model_prob":         cand.get("model_prob"),
        "devig_implied_prob": cand.get("devig_implied_prob") or cand.get("implied_prob"),
        "edge":               cand.get("edge"),
        "score":              cand.get("score"),
        "trace_version":      "v2",
        "prob_engine":        _PROB_ENGINE,
        "selector_version":   _SELECTOR_VERSION,
        "tier":               tier,
        "robustness":         robustness,
        "robustness_classification": robustness.get("classification") if robustness.get("available") else None,
        "robustness_pass_rate":      robustness.get("pass_rate") if robustness.get("available") else None,
        "min_edge":           robustness.get("min_edge") if robustness.get("available") else None,
        "median_edge":        robustness.get("median_edge") if robustness.get("available") else None,
        "warnings":           robustness.get("warnings", []) if robustness.get("available") else [],
        "confidence_label":   f"shadow_uncalibrated_{(cand.get('reliability_tier') or 'medium').lower()}",
        "warning_banner":     list(_BANNER),
        "model_core_status":  model_core_status,
        "source_sensitivity": source_sensitivity,
        # Phase 14: LLM-free shadow decision contract wording
        "decision_contract":  "llm_free_shadow_v1",
        "uses_llm":           False,
        "production_blocker":  "NO_FORWARD_SAMPLE_YET",
        "production_candidate_allowed": False,
        "production_allowed":  False,
        "used_for_final_prediction": False,
    }


def _process_match(db, match_id: int, materialized: dict | None,
                   trace_versions: list[str], snapshot_json: str | None,
                   include_robustness: bool, include_parity: bool = False) -> dict:
    """Run simulate_match for one match and build its watchlist candidates."""
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    from backend.core.prediction.shadow_market_selector_v2 import _shadow_tier

    sim = simulate_match(db, match_id, materialized=materialized,
                         trace_versions=trace_versions,
                         prob_engine="shadow_v2", selector="shadow_v2")
    if "error" in sim:
        return {"match_id": match_id, "error": sim["error"],
                "headline_tier": "ERROR", "candidates": []}

    fixture = sim.get("fixture")
    league  = sim.get("league")
    sel     = sim.get("shadow_selector_v2") or {}
    rel_tier = (sel.get("metadata") or {}).get("reliability_tier", "medium")
    markets = sel.get("markets") or []

    candidates: list[dict] = []
    tiers_seen: list[str] = []
    for cand in markets:
        cand = dict(cand)  # don't mutate selector result
        cand["reliability_tier"] = rel_tier
        eligible = cand.get("eligible", False)

        # Robustness only for eligible candidates (passed selector gate)
        if eligible and include_robustness:
            rb_raw = _robustness_for(match_id, cand["market"], snapshot_json, trace_versions)
            robustness = (
                {"available": True, **rb_raw} if rb_raw
                else {"available": False, "reason": "ROBUSTNESS_AUDIT_FAILED"}
            )
        elif eligible:
            robustness = {"available": False, "reason": "ROBUSTNESS_AUDIT_NOT_RUN"}
        else:
            robustness = {"available": False, "reason": "NOT_ELIGIBLE_NO_ROBUSTNESS_NEEDED"}

        tier = _shadow_tier(cand, robustness)
        tiers_seen.append(tier)

        # Report only candidates that passed the selector (watchlist-relevant)
        if eligible:
            parity = None
            if include_parity:
                parity = _parity_for(match_id, cand["market"])
            candidates.append(_candidate_row(match_id, fixture, league, cand, robustness,
                                             tier, parity))

    # Headline tier = best tier across all candidates in this match
    headline = "NOT_EXECUTABLE"
    for t in _TIER_PRIORITY:
        if t in tiers_seen:
            headline = t
            break

    return {
        "match_id":      match_id,
        "fixture":       fixture,
        "league":        league,
        "odds_available": sim.get("odds_available", False),
        "headline_tier": headline,
        "eligible_count": sel.get("eligible_count", 0),
        "candidates":    candidates,
    }


# ── Main runner ────────────────────────────────────────────────────────────────

def run(match_ids: list[int], snapshot_json: str | None = None,
        output_json: str | None = None, require_real_lambda: bool = False,
        trace_versions: list[str] | None = None,
        prob_engine: str = "shadow_v2", selector: str = "shadow_v2",
        include_robustness: bool = True,
        group_correlated_markets: bool = False,
        include_parity: bool = False) -> dict:
    """Build shadow watchlist across matches. Shadow-only, no production writes."""
    if prob_engine != "shadow_v2":
        raise ValueError(f"build_shadow_watchlist requires prob_engine=shadow_v2, got {prob_engine!r}")
    if selector != "shadow_v2":
        raise ValueError(f"build_shadow_watchlist requires selector=shadow_v2, got {selector!r}")

    from backend.models.database import SessionLocal

    versions = trace_versions or ["v2"]

    materialized_index: dict[int, dict] = {}
    if snapshot_json:
        with open(snapshot_json) as f:
            snap = json.load(f)
        for r in snap.get("results", []):
            mid = r.get("match_id")
            if mid is not None:
                materialized_index[int(mid)] = r

    per_match: list[dict] = []
    all_candidates: list[dict] = []
    db = SessionLocal()
    try:
        for mid in match_ids:
            mat = materialized_index.get(int(mid))
            if require_real_lambda:
                ll = (mat or {}).get("legacy_lambda", {})
                if ll.get("home") is None or ll.get("away") is None:
                    logger.warning(f"  SKIP {mid}: real legacy λ not available")
                    per_match.append({"match_id": mid, "skipped": True,
                                      "reason": "real_lambda_not_available",
                                      "headline_tier": "NOT_EXECUTABLE", "candidates": []})
                    continue
            pm = _process_match(db, mid, mat, versions, snapshot_json, include_robustness,
                                include_parity=include_parity)
            per_match.append(pm)
            all_candidates.extend(pm.get("candidates", []))
    finally:
        db.close()

    # Per-match headline tier counts
    summary = {
        "matches":             len([p for p in per_match if not p.get("skipped")]),
        "match_count":         len([p for p in per_match if not p.get("skipped")]),
        "candidate_count":     len(all_candidates),
        "robust_watchlist":    sum(1 for p in per_match if p.get("headline_tier") == "ROBUST_WATCHLIST"),
        "sensitive_watchlist": sum(1 for p in per_match if p.get("headline_tier") == "SENSITIVE_WATCHLIST"),
        "fragile_rejected":    sum(1 for p in per_match if p.get("headline_tier") == "FRAGILE_REJECTED"),
        "no_edge":             sum(1 for p in per_match if p.get("headline_tier") == "NO_EDGE"),
        "not_executable":      sum(1 for p in per_match if p.get("headline_tier") in ("NOT_EXECUTABLE", "ELIGIBLE_PENDING_ROBUSTNESS")),
    }

    # ── Correlated market clustering (thesis grouping) ────────────────────────
    thesis_index: dict = {}
    if group_correlated_markets:
        from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
        # Annotates candidates in-place + returns thesis_groups
        thesis_index = group_shadow_candidates_by_thesis(all_candidates)
        summary["thesis_count"] = thesis_index["thesis_count"]
        summary["primary_candidate_count"] = sum(
            1 for c in all_candidates if c.get("thesis_role") in ("primary", "standalone")
        )
        summary["secondary_correlated_count"] = sum(
            1 for c in all_candidates if c.get("thesis_role") == "correlated_secondary"
        )

    # Watchlist = candidates in actionable/notable tiers
    watchlist = [c for c in all_candidates
                 if c["tier"] in ("ROBUST_WATCHLIST", "SENSITIVE_WATCHLIST")]

    out = {
        "tool":     "build_shadow_watchlist",
        "used_for_final_prediction": False,
        "production_write": False,
        "bookmaker": _BOOKMAKER,
        "warning_banner": list(_BANNER),
        "include_robustness": include_robustness,
        "group_correlated_markets": group_correlated_markets,
        "summary":  summary,
        "watchlist": watchlist,
        "candidates": all_candidates,
        "per_match": per_match,
    }
    if group_correlated_markets:
        out["thesis_groups"] = thesis_index.get("thesis_groups", [])

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[watchlist] Report written to {output_json}")

    return out


def _print_report(out: dict) -> None:
    s = out["summary"]
    print(f"\n{'='*70}")
    print("Shadow Watchlist — Phase 10")
    print(f"  {' | '.join(out['warning_banner'])}")
    print(f"  bookmaker=1xBet | include_robustness={out['include_robustness']}")
    print(f"{'='*70}")
    print(f"  matches={s['matches']}  candidates={s.get('candidate_count', 0)}  "
          f"robust={s['robust_watchlist']}  "
          f"sensitive={s['sensitive_watchlist']}  fragile={s['fragile_rejected']}  "
          f"no_edge={s['no_edge']}  not_executable={s['not_executable']}")
    if out.get("group_correlated_markets"):
        print(f"  thesis_count={s.get('thesis_count', 0)}  "
              f"primary={s.get('primary_candidate_count', 0)}  "
              f"secondary_correlated={s.get('secondary_correlated_count', 0)}")

    if out.get("thesis_groups"):
        print(f"\n  Thesis groups (correlated — do NOT stack as independent bets):")
        for g in out["thesis_groups"]:
            pc = g["primary_candidate"]
            tag = "CORRELATED" if g["correlated"] else "standalone"
            print(f"    [{g['thesis_id']}] match {g['match_id']} ({tag}, n={g['candidate_count']})")
            print(f"        primary: {pc.get('market')} @ {pc.get('raw_odds')} "
                  f"edge={pc.get('edge')}")
            for sc in g["secondary_candidates"]:
                print(f"        secondary: {sc.get('market')} @ {sc.get('raw_odds')} "
                      f"(correlated with {pc.get('market')})")

    print(f"\n  Per-match headline:")
    for p in out["per_match"]:
        if p.get("skipped"):
            print(f"    {p['match_id']}: SKIPPED ({p.get('reason')})")
            continue
        print(f"    {p['match_id']} {p.get('fixture','')}: {p['headline_tier']} "
              f"(eligible={p.get('eligible_count', 0)})")

    if out["watchlist"]:
        print(f"\n  WATCHLIST candidates:")
        for c in out["watchlist"]:
            role = c.get("thesis_role")
            role_tag = f"  [{c.get('thesis_id')}:{role}]" if role else ""
            print(f"    [{c['tier']}] {c['match_id']} {c['fixture']} — {c['market']} "
                  f"@ {c['raw_odds']} (1xBet){role_tag}")
            print(f"        model={c['model_prob']}  implied={c['devig_implied_prob']}  "
                  f"edge={c['edge']:+.4f}  score={c['score']}")
            if role == "correlated_secondary":
                print(f"        ↳ correlated_secondary of {c.get('primary_market')} "
                      f"(exposure_independent={c.get('exposure_independent')})")
            elif c.get("correlated_with"):
                print(f"        primary; correlated_with={c.get('correlated_with')} "
                      f"(exposure_independent={c.get('exposure_independent')})")
            rb = c["robustness"]
            if rb.get("available"):
                print(f"        robustness={rb['classification']} "
                      f"pass_rate={rb['pass_rate']} min_edge={rb['min_edge']}")
            print(f"        warnings={c['warnings']}")
            print(f"        confidence_label={c['confidence_label']}  "
                  f"production_allowed={c['production_allowed']}")
    else:
        print(f"\n  No watchlist candidates (no ROBUST/SENSITIVE bets found).")
    print(f"{'='*70}\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Shadow Watchlist Reporter (Phase 10)")
    ap.add_argument("--match-ids", required=True, help="Comma-separated match IDs")
    ap.add_argument("--snapshot-json", default=None)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--require-real-legacy-lambda", action="store_true")
    ap.add_argument("--trace-version", default="v2")
    ap.add_argument("--prob-engine", default="shadow_v2", help="Must be shadow_v2")
    ap.add_argument("--selector", default="shadow_v2", help="Must be shadow_v2")
    ap.add_argument("--odds-bookmaker", default="1xBet")
    ap.add_argument("--include-robustness", action="store_true",
                    help="Run robustness audit for each eligible candidate")
    ap.add_argument("--group-correlated-markets", action="store_true",
                    help="Cluster correlated candidates by thesis (avoid double-counting exposure)")
    ap.add_argument("--include-parity", action="store_true",
                    help="Annotate candidates with production-compatible lambda parity + source-sensitivity")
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
        include_parity=args.include_parity,
    )
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
