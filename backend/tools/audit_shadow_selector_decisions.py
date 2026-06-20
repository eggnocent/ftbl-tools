"""
Shadow Selector Decision Audit Tool — Phase 9.5.

Runs simulate_graph_shadow_markets pipeline with shadow_v2 selector,
then produces a per-match decision audit explaining:
  - why each market was eligible or rejected
  - reliability gate thresholds
  - probability drivers (lambda trace, NB variance, DC, BTTS shift)
  - totals pair sanity checks
  - legacy best_bet comparison

Shadow-only: no production writes, no LLM calls, no Prediction row changes.
Bookmaker: 1xBet only.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


# ── Known reason codes ────────────────────────────────────────────────────────

_KNOWN_REASONS = frozenset({
    "ELIGIBLE", "NEGATIVE_EDGE", "EDGE_BELOW_THRESHOLD", "PROB_BELOW_MIN",
    "ODDS_NOT_AVAILABLE", "MODEL_PROB_MISSING", "LOW_RELIABILITY_EDGE_HAIRCUT",
    "RAW_ODDS_NOT_BOUND",
})


# ── Totals sanity checks ──────────────────────────────────────────────────────

def _totals_sanity(markets: list[dict]) -> list[str]:
    """Check O/U pair consistency. Returns list of warning codes."""
    warns: list[str] = []
    lines_seen: dict[str, dict[str, dict]] = {}
    for m in markets:
        if m.get("market_type") != "TOTALS":
            continue
        mkt = m["market"]  # e.g. "OVER_2_5" / "UNDER_2_5"
        parts = mkt.split("_", 1)
        if len(parts) != 2:
            continue
        direction, line_key = parts
        entry = lines_seen.setdefault(line_key, {})
        entry[direction] = m

    for line_key, sides in lines_seen.items():
        over  = sides.get("OVER")
        under = sides.get("UNDER")
        if not over or not under:
            warns.append(f"TOTALS_PAIR_MISSING_{line_key}")
            continue
        o_imp = over.get("implied_prob")
        u_imp = under.get("implied_prob")
        if o_imp is not None and u_imp is not None:
            total = o_imp + u_imp
            if abs(total - 1.0) > 0.04:
                warns.append(f"TOTALS_IMPLIED_INCONSISTENT_{line_key}_sum={total:.3f}")
        o_mod = over.get("model_prob") or 0.0
        u_mod = under.get("model_prob") or 0.0
        # If model says under is very high but over is very high → inverted signal
        if o_mod > 0.80 and under.get("eligible"):
            warns.append(f"UNDER_OVER_SIDE_INVERTED_{line_key}")
        if u_mod > 0.80 and over.get("eligible"):
            warns.append(f"UNDER_OVER_SIDE_INVERTED_{line_key}")

    return warns


def _totals_nb_shift_warning(eligible_market: dict, btts_diag: dict | None) -> list[str]:
    """If an eligible Under bet has high model_prob and BTTS shift is large → flag."""
    warns: list[str] = []
    if not eligible_market or eligible_market.get("market_type") != "TOTALS":
        return warns
    if eligible_market["market"].startswith("UNDER"):
        shift_pp = (btts_diag or {}).get("shift_pp") or 0.0
        if shift_pp >= 7.0:
            warns.append(
                f"TOTALS_EDGE_DRIVEN_BY_NB_SHIFT_btts_shift={shift_pp:.1f}pp"
            )
    return warns


# ── Reliability gate detail ───────────────────────────────────────────────────

def _reliability_gate_detail(market: dict, metadata: dict) -> dict:
    """Explain reliability threshold for a single market candidate."""
    mtype  = market.get("market_type") or "1X2"
    eff    = market.get("effective_min_edge")
    haircut = metadata.get("haircut_applied") or 0.0
    # Infer base from effective - haircut
    base   = round((eff - haircut), 4) if eff is not None else None
    return {
        "base_edge_threshold":      base,
        "reliability_adjustment":   round(haircut, 4),
        "final_required_edge":      round(eff, 4) if eff is not None else None,
        "actual_edge":              market.get("edge"),
        "passed":                   market.get("eligible", False),
        "reliability_tier":         metadata.get("reliability_tier"),
        "reliability_mult":         metadata.get("reliability_mult"),
    }


# ── Probability driver explanation ────────────────────────────────────────────

def _build_drivers(result: dict, best_market: dict | None) -> dict:
    """Explain what drove the best shadow bet probability."""
    ped  = result.get("prob_engine_detail") or {}
    sl   = ped.get("shadow_lambda") or {}

    vc   = sl.get("variance_context") or {}
    nb   = sl.get("nb_params") or {}
    dc   = sl.get("dc_context") or {}
    btts = sl.get("btts_diagnostics") or {}
    meta = sl.get("metadata") or {}
    sl_warns = sl.get("warnings") or []

    v2cd = result.get("v2_component_detail") or {}
    gs_v2 = result.get("graph_shadow_v2") or {}

    top_component = gs_v2.get("top_contributor") or "unknown"
    nb_active = nb.get("home_r") is not None

    notes: list[str] = []

    if vc.get("valid") and nb_active:
        notes.append(
            f"NB activated (home_r={nb.get('home_r', '?'):.3f}  "
            f"away_r={nb.get('away_r', '?'):.3f}) — overdispersion in team goal variance"
        )
    elif vc.get("fallback_reason"):
        notes.append(f"NB inactive — {vc['fallback_reason']}")

    if dc.get("enabled"):
        notes.append(
            f"DC correction rho={dc.get('rho')} [{dc.get('rho_source')}] "
            f"key={dc.get('competition_key')} fallback={dc.get('fallback_used')}"
        )

    shift = btts.get("shift_pp") or 0.0
    if shift > 0:
        notes.append(
            f"BTTS NB shift={shift:.1f}pp "
            f"(ensemble={btts.get('ensemble_btts_yes', 0):.1%} "
            f"vs Poisson={btts.get('poisson_btts_yes', 0):.1%})"
        )

    ts = v2cd.get("team_strength_v2") or {}
    if ts.get("reliability"):
        notes.append(f"Team strength reliability={ts.get('reliability')} "
                     f"source={ts.get('source')}")

    if best_market and best_market.get("market_type") == "TOTALS":
        if nb_active:
            notes.append(
                "Under/Over edge may be driven by NB variance reducing Over probability"
            )

    for w in sl_warns:
        notes.append(f"Engine warning: {w}")

    return {
        "lambda_trace_top_component":     top_component,
        "probability_engine_main_driver": _infer_main_driver(vc, sl_warns),
        "nb_active":                      nb_active,
        "dc_enabled":                     dc.get("enabled", False),
        "dc_rho":                         dc.get("rho"),
        "btts_shift_pp":                  shift,
        "variance_available":             vc.get("available", False),
        "variance_valid":                 vc.get("valid", False),
        "n_matches":                      vc.get("n_matches"),
        "selector_main_reason":           (
            "EDGE_GT_THRESHOLD" if best_market and best_market.get("eligible")
            else "NO_ELIGIBLE_MARKET"
        ),
        "notes": notes,
    }


def _infer_main_driver(vc: dict, warnings: list[str]) -> str:
    for w in warnings:
        if "EXTREME" in w:
            return "ENGINE_VARIANCE_EXTREME"
    if vc.get("valid"):
        return "ENGINE_VARIANCE_CONTEXT"
    if vc.get("fallback_reason"):
        return f"ENGINE_FALLBACK_{vc['fallback_reason']}"
    return "ENGINE_LAMBDA_ONLY"


# ── Per-match audit ───────────────────────────────────────────────────────────

def _audit_match(sim_result: dict) -> dict:
    """Build full decision audit for one simulate_match result."""
    sel     = sim_result.get("shadow_selector_v2") or {}
    cmp_    = sim_result.get("shadow_selector_comparison") or {}
    markets = sel.get("markets") or []
    meta    = sel.get("metadata") or {}
    bb      = sel.get("best_shadow_bet")

    eligible  = [m for m in markets if m.get("eligible")]
    rejected  = [m for m in markets if not m.get("eligible")]

    # Top rejected by |edge| (interesting near-misses first)
    top_rejected = sorted(
        [m for m in rejected if m.get("edge") is not None],
        key=lambda x: abs(x.get("edge") or 0.0), reverse=True
    )[:5]

    # Reliability gate per eligible market
    reliability_gates: dict[str, dict] = {}
    for m in markets:
        if m.get("effective_min_edge") is not None:
            reliability_gates[m["market"]] = _reliability_gate_detail(m, meta)

    # Totals sanity
    totals_warns = _totals_sanity(markets)
    ped = sim_result.get("prob_engine_detail") or {}
    btts_diag = (ped.get("shadow_lambda") or {}).get("btts_diagnostics") or {}
    for em in eligible:
        totals_warns.extend(_totals_nb_shift_warning(em, btts_diag))
    # Deduplicate while preserving order
    _seen: set[str] = set()
    totals_warns = [w for w in totals_warns if not (_seen.add(w) or w in _seen)]  # type: ignore[func-returns-value]

    # Best bet detail (rich form)
    best_bet_detail: dict | None = None
    if bb:
        mkt_id = bb.get("market")
        src_m  = next((m for m in markets if m.get("market") == mkt_id), {})
        mtype  = bb.get("market_type") or src_m.get("market_type", "")
        rg     = reliability_gates.get(mkt_id, {})
        sl     = (ped.get("shadow_lambda") or {})
        raw_odds = bb.get("raw_odds")
        raw_impl = bb.get("raw_implied_prob") or (round(1.0 / raw_odds, 4) if raw_odds else None)
        odds_snap = bb.get("odds_snapshot_at") or meta.get("odds_snapshot_at")
        # Overround: sum of raw implied across the market pair (1/over + 1/under).
        # Computed from the sibling candidate already in `markets` (both carry raw_odds),
        # so it needs no access to the full odds ladder.
        overround: float | None = None
        if mtype == "TOTALS" and raw_odds:
            sib_id = (mkt_id.replace("UNDER", "OVER") if mkt_id.startswith("UNDER")
                      else mkt_id.replace("OVER", "UNDER"))
            sib = next((m for m in markets if m.get("market") == sib_id), {})
            sib_raw = sib.get("raw_odds")
            if sib_raw:
                overround = round(1.0 / raw_odds + 1.0 / sib_raw, 4)
        best_bet_detail = {
            "market":                   mkt_id,
            "market_type":              mtype,
            "label":                    src_m.get("label"),
            "model_prob":               bb.get("model_prob"),
            "implied_prob":             bb.get("implied_prob"),
            "devig_implied_prob":       bb.get("devig_implied_prob") or bb.get("implied_prob"),
            "raw_implied_prob":         raw_impl,
            "edge":                     bb.get("edge"),
            "raw_odds":                 raw_odds,
            "quote_bound":              bb.get("quote_bound", False),
            "devig_method":             "shin_or_proportional",
            "bookmaker":                sel.get("bookmaker", "1xBet"),
            "odds_snapshot_at":         odds_snap,
            "overround":                overround,
            "line":                     _infer_line(mkt_id),
            "side":                     ("over" if mkt_id.startswith("OVER") else
                                         "under" if mkt_id.startswith("UNDER") else
                                         mkt_id.split("_")[-1].lower() if "_" in mkt_id else None),
            "market_source":            "1xBet_totals_lines" if mtype == "TOTALS" else f"1xBet_{mtype.lower()}",
            "prob_engine":              (ped.get("shadow_lambda") or {}).get("engine", "shadow_probability_engine_v2"),
            "trace_version":            "v2",
            "selector_threshold":       rg.get("base_edge_threshold"),
            "reliability_adjustment":   rg.get("reliability_adjustment"),
            "final_required_edge":      rg.get("final_required_edge"),
            "reliability_multiplier":   meta.get("reliability_mult"),
            "score":                    bb.get("score"),
            "confidence_label":         bb.get("confidence_label"),
            "calibration_applied":      False,
            "reason_passed":            "EDGE_GT_THRESHOLD_AND_PROB_GT_MIN",
            "warnings":                 (sl.get("warnings") or []) + totals_warns,
        }

    # Probability drivers
    drivers = _build_drivers(sim_result, bb)

    # Invariant checks
    guardrails = {
        "used_for_final_prediction": sel.get("used_for_final_prediction", False),
        "production_write":          sel.get("production_write", False),
        "bookmaker":                 sel.get("bookmaker", "1xBet"),
        "calibration_applied":       meta.get("calibration_applied", False),
    }

    # Validate reason codes
    unknown_reasons = [
        m["reason"] for m in markets
        if m.get("reason") not in _KNOWN_REASONS
    ]

    selector_config = {
        "edge_thresholds":  meta.get("edge_threshold"),
        "min_probabilities": meta.get("min_probability"),
        "reliability_tier": meta.get("reliability_tier"),
        "reliability_mult": meta.get("reliability_mult"),
        "haircut_applied":  meta.get("haircut_applied"),
    }

    reliability_context = {
        "team_stats_tier":     meta.get("reliability_tier"),
        "reliability_mult":    meta.get("reliability_mult"),
        "haircut_applied":     meta.get("haircut_applied"),
        "selector_warnings":   sel.get("warnings", []),
        "variance_context":    (ped.get("shadow_lambda") or {}).get("variance_context"),
        "nb_params":           (ped.get("shadow_lambda") or {}).get("nb_params"),
    }

    all_warnings = list(sel.get("warnings", []))
    all_warnings.extend(totals_warns)
    if unknown_reasons:
        all_warnings.append(f"UNKNOWN_REASON_CODES:{unknown_reasons}")

    # Legacy comparison
    legacy_cmp = {
        "legacy_best_bet":  cmp_.get("legacy_best_bet"),
        "shadow_best_bet":  cmp_.get("shadow_best_bet"),
        "decision_delta":   cmp_.get("decision_delta") or "LEGACY_BEST_BET_NOT_AVAILABLE",
        "same_market":      cmp_.get("same_market", False),
    }

    return {
        "match_id":         sim_result.get("match_id"),
        "fixture":          sim_result.get("fixture"),
        "league":           sim_result.get("league"),
        "odds_available":   sim_result.get("odds_available", False),
        "best_shadow_bet":  best_bet_detail,
        "all_markets":      markets,
        "eligible_markets": eligible,
        "rejected_markets": rejected,
        "top_rejected_markets": top_rejected,
        "reliability_gates": reliability_gates,
        "selector_config":  selector_config,
        "reliability_context": reliability_context,
        "drivers":          drivers,
        "totals_sanity":    totals_warns,
        "legacy_comparison": legacy_cmp,
        "guardrails":       guardrails,
        "warnings":         all_warnings,
        "used_for_final_prediction": False,
        "production_write":           False,
    }


def _infer_line(market_id: str) -> float | None:
    """Extract numeric line from market id like UNDER_2_5 → 2.5"""
    parts = (market_id or "").split("_")
    if len(parts) >= 2:
        try:
            return float(parts[-2] + "." + parts[-1])
        except (ValueError, IndexError):
            pass
        try:
            return float(parts[-1].replace("_", "."))
        except (ValueError, IndexError):
            pass
    return None


# ── Main runner ───────────────────────────────────────────────────────────────

def run(
    match_ids: list[int],
    snapshot_json: str | None = None,
    output_json: str | None = None,
    require_real_lambda: bool = False,
    trace_versions: list[str] | None = None,
    prob_engine: str = "shadow_v2",
    selector: str = "shadow_v2",
) -> dict:
    """Run decision audit for given match IDs.

    Delegates to simulate_graph_shadow_markets.run() then enriches output.
    Shadow-only: no production writes.
    """
    from backend.tools.simulate_graph_shadow_markets import run as _sim_run

    if prob_engine != "shadow_v2":
        raise ValueError(
            f"audit_shadow_selector_decisions requires prob_engine=shadow_v2, got {prob_engine!r}"
        )
    if selector != "shadow_v2":
        raise ValueError(
            f"audit_shadow_selector_decisions requires selector=shadow_v2, got {selector!r}"
        )

    versions = trace_versions or ["v2"]
    report = _sim_run(
        match_ids=match_ids,
        snapshot_json=snapshot_json,
        output_json=None,
        require_real_lambda=require_real_lambda,
        trace_versions=versions,
        prob_engine=prob_engine,
        selector=selector,
    )

    audits: list[dict] = []
    for r in report.get("results", []):
        if "error" in r:
            audits.append({
                "match_id": r.get("match_id"),
                "fixture":  r.get("fixture"),
                "error":    r["error"],
                "used_for_final_prediction": False,
            })
        else:
            audits.append(_audit_match(r))

    # Aggregate stats
    total_eligible = sum(a.get("eligible_markets") and len(a["eligible_markets"]) or 0 for a in audits if "error" not in a)
    bets_found     = sum(1 for a in audits if a.get("best_shadow_bet") is not None)
    all_reasons: dict[str, int] = {}
    for a in audits:
        for m in (a.get("rejected_markets") or []):
            rc = m.get("reason") or "UNKNOWN"
            all_reasons[rc] = all_reasons.get(rc, 0) + 1

    top_reasons = sorted(all_reasons.items(), key=lambda x: x[1], reverse=True)

    out = {
        "tool":           "audit_shadow_selector_decisions",
        "used_for_final_prediction": False,
        "production_write": False,
        "bookmaker":       "1xBet",
        "match_count":     len(audits),
        "bets_found":      bets_found,
        "no_bet_count":    len(audits) - bets_found,
        "total_eligible_markets": total_eligible,
        "top_ineligible_reasons": dict(top_reasons[:8]),
        "audits":          audits,
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[audit] Report written to {output_json}")

    return out


def _print_audit(out: dict) -> None:
    print(f"\n{'='*70}")
    print("Shadow Selector Decision Audit — Phase 9.5")
    print(f"  used_for_final_prediction=False | bookmaker=1xBet")
    print(f"  Matches: {out['match_count']}  Bets found: {out['bets_found']}")
    print(f"{'='*70}")

    for a in out.get("audits", []):
        if "error" in a:
            print(f"\nMatch {a.get('match_id')}: ERROR — {a['error']}")
            continue

        odds_tag = "odds=✓" if a.get("odds_available") else "odds=✗"
        print(f"\nMatch {a.get('match_id')}: {a.get('fixture')} ({a.get('league')})  [{odds_tag}]")

        bb = a.get("best_shadow_bet")
        if bb:
            print(f"  ✅ ELIGIBLE BET: {bb.get('market')} {bb.get('label')}")
            print(f"     model_prob:                {bb.get('model_prob')}")
            print(f"     implied_prob:              {bb.get('implied_prob')}")
            print(f"     edge:                      {bb.get('edge'):+.4f}")
            print(f"     raw_odds:                  {bb.get('raw_odds')}")
            print(f"     quote_bound:               {bb.get('quote_bound')}")
            print(f"     raw_implied_prob:          {bb.get('raw_implied_prob')}")
            print(f"     devig_implied_prob:        {bb.get('devig_implied_prob')}")
            print(f"     overround:                 {bb.get('overround')}")
            print(f"     devig_method:              {bb.get('devig_method')}")
            print(f"     bookmaker:                 {bb.get('bookmaker')}")
            print(f"     odds_snapshot_at:          {bb.get('odds_snapshot_at')}")
            print(f"     line:                      {bb.get('line')}")
            print(f"     side:                      {bb.get('side')}")
            print(f"     market_source:             {bb.get('market_source')}")
            print(f"     prob_engine:               {bb.get('prob_engine')}")
            print(f"     trace_version:             {bb.get('trace_version')}")
            print(f"     selector_threshold:        {bb.get('selector_threshold')}")
            print(f"     reliability_adjustment:    {bb.get('reliability_adjustment')}")
            print(f"     final_required_edge:       {bb.get('final_required_edge')}")
            print(f"     reliability_multiplier:    {bb.get('reliability_multiplier')}")
            print(f"     score:                     {bb.get('score'):.6f}")
            print(f"     confidence_label:          {bb.get('confidence_label')}")
            print(f"     calibration_applied:       {bb.get('calibration_applied')}")
            print(f"     reason_passed:             {bb.get('reason_passed')}")
            if bb.get("warnings"):
                print(f"     warnings: {bb['warnings']}")
        else:
            print(f"  ✗ NO ELIGIBLE BET")

        elig = a.get("eligible_markets") or []
        total = len(a.get("all_markets") or [])
        print(f"  Eligible: {len(elig)}/{total}")

        print(f"  Top rejected markets (by |edge|):")
        for m in (a.get("top_rejected_markets") or [])[:5]:
            edge_str = f"{m['edge']:+.4f}" if m.get("edge") is not None else "N/A"
            print(f"    {m['market']:<22} model={m.get('model_prob', 'N/A')}  "
                  f"implied={m.get('implied_prob', 'N/A')}  "
                  f"edge={edge_str}  reason={m.get('reason')}")

        d = a.get("drivers") or {}
        if d:
            print(f"  Drivers:")
            print(f"    top_component={d.get('lambda_trace_top_component')}  "
                  f"main_driver={d.get('probability_engine_main_driver')}")
            print(f"    NB_active={d.get('nb_active')}  "
                  f"DC_enabled={d.get('dc_enabled')}  rho={d.get('dc_rho')}  "
                  f"btts_shift={d.get('btts_shift_pp')}pp  "
                  f"n_matches={d.get('n_matches')}")
            for note in (d.get("notes") or []):
                print(f"    → {note}")

        ts = a.get("totals_sanity") or []
        if ts:
            print(f"  Totals sanity: {ts}")

        cmp = a.get("legacy_comparison") or {}
        print(f"  Legacy comparison: {cmp.get('decision_delta')}  "
              f"legacy={cmp.get('legacy_best_bet')}  shadow={cmp.get('shadow_best_bet')}")

        warns = a.get("warnings") or []
        if warns:
            print(f"  Warnings: {warns}")

    print(f"\n{'='*70}")
    print("Top ineligible reasons (all matches):")
    for k, v in out.get("top_ineligible_reasons", {}).items():
        print(f"  {k}: {v}")
    print(f"{'='*70}\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Shadow Selector Decision Audit (Phase 9.5)")
    ap.add_argument("--match-ids", required=True, help="Comma-separated match IDs")
    ap.add_argument("--snapshot-json", default=None)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--require-real-legacy-lambda", action="store_true")
    ap.add_argument("--trace-version", default="v2")
    ap.add_argument("--prob-engine", default="shadow_v2",
                    help="Must be shadow_v2 for this tool")
    ap.add_argument("--selector", default="shadow_v2",
                    help="Must be shadow_v2 for this tool")
    ap.add_argument("--odds-bookmaker", default="1xBet")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if args.prob_engine != "shadow_v2":
        print(f"Error: --prob-engine must be shadow_v2", file=sys.stderr)
        sys.exit(1)
    if args.selector != "shadow_v2":
        print(f"Error: --selector must be shadow_v2", file=sys.stderr)
        sys.exit(1)

    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    trace_versions = [v.strip() for v in args.trace_version.split(",") if v.strip()]
    ids = [int(x.strip()) for x in args.match_ids.split(",")]

    out = run(
        match_ids=ids,
        snapshot_json=args.snapshot_json,
        output_json=args.output_json,
        require_real_lambda=args.require_real_legacy_lambda,
        trace_versions=trace_versions,
        prob_engine=args.prob_engine,
        selector=args.selector,
    )

    if not args.quiet:
        _print_audit(out)


if __name__ == "__main__":
    main()
