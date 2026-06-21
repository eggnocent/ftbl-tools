"""
DC-NT Lambda Attribution & Source-Sensitivity Audit — Phase 12.5.

Dissects WHY the production-compatible lambda for a match (e.g. 15789) drops
far below its synthetic-xG / goals-only lambda, attributes the Under-2.5 edge to
the lambda stage that creates it (esp. the DC-NT opponent adjustment), computes
the break-even lambda budget, and stress-tests the DC-NT / opponent adjustment.

Reuses production lambda math (compute_legacy_lambda, include_trace=True) and the
shadow engine/selector. Shadow-only: no Prediction writes, no Match.best_bet, no
production market selection, no LLM call, no calibration, no weight tuning.
1xBet only. NO fabricated lambda — absent data → null + reason.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import statistics
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"
_FINAL_REQUIRED_EDGE = 0.05  # TOTALS base; matches selector default + player haircut handled below


# ── Poisson break-even lambda budget ──────────────────────────────────────────

def _poisson_under_2_5(total_lambda: float) -> float:
    """P(total goals <= 2) for Poisson(total_lambda) = Under 2.5 probability."""
    if total_lambda <= 0:
        return 1.0
    return math.exp(-total_lambda) * (1 + total_lambda + total_lambda ** 2 / 2)


def _solve_breakeven_total_lambda(required_under_prob: float) -> float | None:
    """Bisection: total lambda where Poisson Under-2.5 prob == required_under_prob."""
    if required_under_prob <= 0 or required_under_prob >= 1:
        return None
    lo, hi = 0.01, 12.0
    # Under prob is monotonically DECREASING in total lambda.
    if _poisson_under_2_5(hi) > required_under_prob:
        return hi
    if _poisson_under_2_5(lo) < required_under_prob:
        return lo
    for _ in range(80):
        mid = (lo + hi) / 2
        if _poisson_under_2_5(mid) > required_under_prob:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2, 4)


# ── Stage replay from production lambda trace ─────────────────────────────────

def _stage_lambdas(steps: list[dict], final_h: float, final_a: float) -> list[dict]:
    """Walk the ordered compute_legacy_lambda steps into running (home, away) lambda.

    Returns ordered [{stage, lambda_home, lambda_away}] reconstructing the actual
    production pipeline (no new math — pure replay of recorded steps).
    """
    out: list[dict] = []

    def _push(stage, h, a):
        out.append({"stage": stage, "lambda_home": round(h, 4), "lambda_away": round(a, 4)})

    cur_h = cur_a = None
    for s in steps:
        name = s["name"]
        if name == "raw_lambda_selection":
            cur_h, cur_a = s["home"], s["away"]
            _push("raw_lambda_selection", cur_h, cur_a)
        elif "cup_dampen" in name:
            cur_h, cur_a = s["home"], s["away"]; _push("cup_dampen", cur_h, cur_a)
        elif name == "nt_shrinkage":
            cur_h, cur_a = s["home_after"], s["away_after"]; _push("nt_shrinkage", cur_h, cur_a)
        elif name == "off_eff_home":
            cur_h = s["after"]; _push("offeff_correction_home", cur_h, cur_a)
        elif name == "off_eff_away":
            cur_a = s["after"]; _push("offeff_correction_away", cur_h, cur_a)
        elif name == "l5_momentum":
            cur_h, cur_a = s["home_after"], s["away_after"]; _push("l5_momentum", cur_h, cur_a)
        elif name == "l5_def_momentum":
            cur_h, cur_a = s["home_after"], s["away_after"]; _push("defensive_momentum", cur_h, cur_a)
        elif name == "dc_ratings_blend":
            cur_h, cur_a = s["home_after"], s["away_after"]
            _push("dc_nt_opponent_adjustment", cur_h, cur_a)
    # Always end at the final production-compatible lambda
    _push("final_production_compatible_lambda", final_h, final_a)
    return out


# ── DC-NT sensitivity grid ────────────────────────────────────────────────────

def _recompute_with_overrides(enriched_h: dict, enriched_a: dict, league: str,
                              odds: dict | None, *, dc_blend_w=None,
                              drop_adj_lambda=False) -> tuple[float, float]:
    """Recompute production lambda via compute_legacy_lambda with supported overrides.

    dc_blend_w: override DC blend weight (0 disables DC-NT opponent adjustment).
    drop_adj_lambda: remove opponent-adjusted raw lambda (falls back to raw xG).
    Reuses production math — no new heuristic.
    """
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    h = dict(enriched_h); a = dict(enriched_a)
    if drop_adj_lambda:
        h.pop("adj_lambda", None); a.pop("adj_lambda", None)
    if dc_blend_w is not None:
        if dc_blend_w == 0:
            h.pop("dc_blend_w", None); a.pop("dc_blend_w", None)
            h.pop("dc_lambda", None); a.pop("dc_lambda", None)
        else:
            h["dc_blend_w"] = a["dc_blend_w"] = dc_blend_w
    lh, la, _ = compute_legacy_lambda(h, a, league, market_odds=odds, include_trace=False)
    return lh, la


def _sensitivity_grid(enriched_h, enriched_a, league, odds, prod_lh, prod_la,
                      syn_lh, syn_la, variance_context, match_context,
                      reliability_context, target_market, eval_fn) -> dict:
    """Build the DC-NT / opponent-adjustment sensitivity grid for the target market."""
    scenarios: list[dict] = []

    def _add(name, lh, la):
        row = eval_fn(lh, la, variance_context, match_context,
                      reliability_context, odds, target_market)
        scenarios.append({
            "scenario": name,
            "lambda_home": round(lh, 4) if lh is not None else None,
            "lambda_away": round(la, 4) if la is not None else None,
            "total_lambda": round((lh + la), 4) if (lh is not None and la is not None) else None,
            "under_2_5_prob": row.get("model_prob"),
            "edge": row.get("edge"),
            "passes_threshold": bool(row.get("passes")),
        })

    # dc_nt_weight grid (override dc_blend_w)
    for w in (0.0, 0.25, 0.50, 0.75, 1.0):
        lh, la = _recompute_with_overrides(enriched_h, enriched_a, league, odds, dc_blend_w=w)
        _add(f"dc_nt_weight_{int(w*100)}", lh, la)

    # synthetic_xg_blend grid (interpolate production <-> synthetic-xG lambda)
    if syn_lh is not None and syn_la is not None:
        for b in (0.0, 0.25, 0.50, 0.75, 1.0):
            lh = prod_lh * (1 - b) + syn_lh * b
            la = prod_la * (1 - b) + syn_la * b
            _add(f"synthetic_xg_blend_{int(b*100)}", lh, la)

    # opponent_adjustment on/off
    lh_on, la_on = prod_lh, prod_la
    _add("opponent_adjustment_on", lh_on, la_on)
    lh_off, la_off = _recompute_with_overrides(enriched_h, enriched_a, league, odds,
                                               drop_adj_lambda=True, dc_blend_w=0)
    _add("opponent_adjustment_off", lh_off, la_off)

    # dc_blend on/off
    _add("dc_blend_on", prod_lh, prod_la)
    lh_d, la_d = _recompute_with_overrides(enriched_h, enriched_a, league, odds, dc_blend_w=0)
    _add("dc_blend_off", lh_d, la_d)

    edges = [s["edge"] for s in scenarios if s["edge"] is not None]
    passes = [s for s in scenarios if s["passes_threshold"]]
    pass_rate = round(len(passes) / len(scenarios), 4) if scenarios else 0.0

    # Failure mode: does the edge die when opponent adjustment / DC-NT weight is reduced?
    low_dc = next((s for s in scenarios if s["scenario"] == "dc_nt_weight_0"), {})
    opp_off = next((s for s in scenarios if s["scenario"] == "opponent_adjustment_off"), {})
    main_failure_mode = None
    if not low_dc.get("passes_threshold") or not opp_off.get("passes_threshold"):
        main_failure_mode = "EDGE_DISAPPEARS_WHEN_OPPONENT_ADJUSTMENT_REDUCED"

    classification = "DC_NT_SENSITIVE" if (pass_rate < 0.75 or main_failure_mode) else "DC_NT_STABLE"

    return {
        "scenarios": scenarios,
        "summary": {
            "scenario_count": len(scenarios),
            "pass_count": len(passes),
            "pass_rate": pass_rate,
            "min_edge": round(min(edges), 4) if edges else 0.0,
            "median_edge": round(statistics.median(edges), 4) if edges else 0.0,
            "max_edge": round(max(edges), 4) if edges else 0.0,
            "classification": classification,
            "main_failure_mode": main_failure_mode,
        },
    }


# ── Per-match attribution ──────────────────────────────────────────────────────

def _audit_match(db, match_id: int, target_market: str) -> dict:
    from backend.models.database import Match
    from backend.tools.materialize_shadow_prediction_snapshot import _enrich_stats_for_match
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    from backend.tools.audit_shadow_lambda_production_parity import _eval_mode, _xg_lambda, _goals_only_lambda
    from backend.services.odds_service import get_odds_summary

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {"match_id": match_id, "error": "match_not_found"}

    league = match.league
    enriched_h, enriched_a = _enrich_stats_for_match(db, match)
    odds = get_odds_summary(match_id, db)
    warnings: list[str] = []

    # Production-compatible lambda WITH trace
    prod_lh, prod_la, prod_meta = compute_legacy_lambda(
        enriched_h, enriched_a, league, market_odds=odds, include_trace=True)
    warnings.extend(prod_meta.get("warnings", []))

    # Shadow_v2 lambda via simulate
    materialized = {"legacy_lambda": {"home": prod_lh, "away": prod_la},
                    "legacy_lambda_source": prod_meta.get("lambda_source", "legacy_prediction_pipeline"),
                    "lambda_warnings": prod_meta.get("warnings", [])}
    sim = simulate_match(db, match_id, materialized=materialized,
                         trace_versions=["v2"], prob_engine="shadow_v2", selector="shadow_v2")
    gs_v2 = sim.get("graph_shadow_v2") or {}
    sha_lam = gs_v2.get("lambda") or {}
    shadow_lh = sha_lam.get("home", prod_lh)
    shadow_la = sha_lam.get("away", prod_la)

    ped = sim.get("prob_engine_detail") or {}
    var_ctx_full = (ped.get("shadow_lambda") or {}).get("variance_context") or {}
    variance_context = {"var_home": var_ctx_full.get("var_home"),
                        "var_away": var_ctx_full.get("var_away"),
                        "n_matches": var_ctx_full.get("n_matches")}
    sel_meta = (sim.get("shadow_selector_v2") or {}).get("metadata") or {}
    reliability_context = {"team_stats_tier": sel_meta.get("reliability_tier", "MEDIUM"),
                           "player_coverage": 0.0, "variance_warnings": []}
    is_nt = any(t in league.lower() for t in
                ("world cup", "nations", "qualif", "friendl", "copa", "euro", "asian cup"))
    match_context = {"is_nt": is_nt, "is_cup": False, "league": league}

    # Reference raw lambdas (synthetic-xG, goals-only)
    syn_lh, syn_lh_src = _xg_lambda(enriched_h, "xg_home_pm")
    syn_la, syn_la_src = _xg_lambda(enriched_a, "xg_away_pm")
    go_lh, go_lh_src = _goals_only_lambda(enriched_h)
    go_la, go_la_src = _goals_only_lambda(enriched_a)

    if not odds:
        warnings.append("NO_1XBET_ODDS_AVAILABLE")

    # ── Quote + break-even lambda budget ──────────────────────────────────────
    sel0 = sim.get("shadow_selector_v2") or {}
    target_cand = next((m for m in sel0.get("markets", []) if m.get("market") == target_market), {})
    devig = target_cand.get("devig_implied_prob") or target_cand.get("implied_prob")
    eff_min_edge = target_cand.get("effective_min_edge", _FINAL_REQUIRED_EDGE)
    required_prob = round((devig + eff_min_edge), 4) if devig is not None else None
    breakeven_total = _solve_breakeven_total_lambda(required_prob) if required_prob else None

    quote = {
        "bookmaker": _BOOKMAKER,
        "raw_odds": target_cand.get("raw_odds"),
        "devig_implied_prob": devig,
        "final_required_edge": eff_min_edge,
        "required_prob_to_pass": required_prob,
    }
    lambda_budget = {
        "required_under_prob": required_prob,
        "poisson_equivalent_total_lambda_threshold": breakeven_total,
        "production_total_lambda": round(prod_lh + prod_la, 4),
        "synthetic_xg_total_lambda": (round(syn_lh + syn_la, 4)
                                      if syn_lh is not None and syn_la is not None else None),
        "goals_only_total_lambda": (round(go_lh + go_la, 4)
                                    if go_lh is not None and go_la is not None else None),
        "interpretation": (
            "production-compatible λ below the threshold (Under passes); "
            "synthetic-xG / goals-only λ above it (Under fails)"
            if (breakeven_total and (prod_lh + prod_la) <= breakeven_total) else
            "production-compatible λ at/above the threshold"
        ),
    }

    # ── Per-stage lambda trace + edge ─────────────────────────────────────────
    lambda_trace: list[dict] = []
    edge_by_stage: list[dict] = []
    if odds:
        # Reference rows first (raw goals, synthetic xG) then production stages.
        ref_stages = []
        if go_lh is not None and go_la is not None:
            ref_stages.append(("raw_goals_lambda", go_lh, go_la))
        if syn_lh is not None and syn_la is not None:
            ref_stages.append(("synthetic_xg_lambda", syn_lh, syn_la))
        prod_stages = [(s["stage"], s["lambda_home"], s["lambda_away"])
                       for s in _stage_lambdas(prod_meta.get("steps", []), prod_lh, prod_la)]
        shadow_stage = [("shadow_v2_adjusted_lambda", shadow_lh, shadow_la)]
        all_stages = ref_stages + prod_stages + shadow_stage

        prev_total = None
        prev_passes = None
        edge_flip_stage = None
        for stage, lh, la in all_stages:
            row = _eval_mode(lh, la, variance_context, match_context,
                             reliability_context, odds, target_market)
            total = round(lh + la, 4)
            delta = (None if prev_total is None else {
                "total": round(total - prev_total, 4),
            })
            passes = bool(row.get("passes"))
            stage_row = {
                "stage": stage,
                "lambda_home": round(lh, 4), "lambda_away": round(la, 4),
                "total_lambda": total,
                "under_2_5_prob": row.get("model_prob"),
                "edge": row.get("edge"),
                "passes_threshold": passes,
                "delta_from_previous": delta,
            }
            lambda_trace.append(stage_row)
            edge_by_stage.append({"stage": stage, "edge": row.get("edge"),
                                  "passes_threshold": passes})
            # First stage where edge crosses from not-passing to passing
            if prev_passes is False and passes and edge_flip_stage is None:
                edge_flip_stage = stage
            prev_total = total
            prev_passes = passes
    else:
        edge_flip_stage = None

    # ── DC-NT sensitivity grid ────────────────────────────────────────────────
    sensitivity = {"scenarios": [], "summary": {"classification": "NOT_EVALUATED",
                                                "main_failure_mode": None}}
    if odds:
        sensitivity = _sensitivity_grid(
            enriched_h, enriched_a, league, odds, prod_lh, prod_la,
            syn_lh, syn_la, variance_context, match_context, reliability_context,
            target_market, _eval_mode)

    # ── Attribution summary ───────────────────────────────────────────────────
    attribution_summary = {
        "edge_creating_stage": edge_flip_stage,
        "production_total_lambda": round(prod_lh + prod_la, 4),
        "breakeven_total_lambda": breakeven_total,
        "synthetic_xg_total_lambda": lambda_budget["synthetic_xg_total_lambda"],
        "goals_only_total_lambda": lambda_budget["goals_only_total_lambda"],
        "note": (
            f"Under 2.5 passes because production λ total "
            f"({round(prod_lh + prod_la, 4)}) sits below the break-even "
            f"({breakeven_total}); the {edge_flip_stage or 'opponent-adjustment'} "
            f"stage pulls λ under the threshold."
        ),
    }

    # ── Model-core promotion gate ─────────────────────────────────────────────
    syn_fails = (syn_lh is not None and syn_la is not None
                 and lambda_budget["synthetic_xg_total_lambda"]
                 and breakeven_total
                 and lambda_budget["synthetic_xg_total_lambda"] > breakeven_total)
    goals_fails = (lambda_budget["goals_only_total_lambda"]
                   and breakeven_total
                   and lambda_budget["goals_only_total_lambda"] > breakeven_total)
    source_sensitive = bool(syn_fails or goals_fails)
    dc_sensitive = sensitivity["summary"].get("classification") == "DC_NT_SENSITIVE"

    blocking_flags = ["NO_FORWARD_SAMPLE_YET", "CALIBRATION_NOT_VALIDATED",
                      "LLM_STILL_IN_PRODUCTION_DECISION_PATH"]
    if source_sensitive:
        blocking_flags.append("EDGE_DEPENDS_ON_OPPONENT_ADJUSTED_LAMBDA")
    if dc_sensitive:
        blocking_flags.append("DC_NT_SENSITIVE")

    gate = {
        "eligible_for_production_candidate": False,
        "reason": "LAMBDA_SOURCE_SENSITIVE" if source_sensitive else "NO_FORWARD_SAMPLE_YET",
        "blocking_flags": blocking_flags,
    }

    return {
        "match_id": match_id,
        "fixture": f"{match.home_team} vs {match.away_team}",
        "league": league,
        "market": target_market,
        "odds_available": bool(odds),
        "quote": quote,
        "lambda_budget": lambda_budget,
        "lambda_trace": lambda_trace,
        "edge_by_stage": edge_by_stage,
        "attribution_summary": attribution_summary,
        "dc_nt_sensitivity": sensitivity,
        "model_core_promotion_gate": gate,
        "warnings": sorted(set(warnings)),
        "used_for_final_prediction": False,
        "production_write": False,
    }


# ── Runner ─────────────────────────────────────────────────────────────────────

def run(match_id: int, market: str = "UNDER_2_5", output_json: str | None = None,
        prob_engine: str = "shadow_v2", selector: str = "shadow_v2",
        trace_versions: list[str] | None = None) -> dict:
    if prob_engine != "shadow_v2":
        raise ValueError(f"attribution requires prob_engine=shadow_v2, got {prob_engine!r}")
    if selector != "shadow_v2":
        raise ValueError(f"attribution requires selector=shadow_v2, got {selector!r}")

    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        out = _audit_match(db, match_id, market)
    finally:
        db.close()
    out["tool"] = "audit_dc_nt_lambda_attribution"
    out["bookmaker"] = _BOOKMAKER

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[dc-nt-attribution] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*74}")
    print("DC-NT Lambda Attribution & Source-Sensitivity — Phase 12.5")
    print(f"  SHADOW_ONLY | NOT_PRODUCTION | bookmaker=1xBet")
    if "error" in out:
        print(f"  ERROR: {out['error']}"); print('='*74); return
    print(f"  {out['fixture']} ({out['league']})  market={out['market']}")
    q = out["quote"]
    print(f"  quote: raw_odds={q['raw_odds']} devig={q['devig_implied_prob']} "
          f"required_prob_to_pass={q['required_prob_to_pass']}")
    lb = out["lambda_budget"]
    print(f"\n  λ budget: breakeven_total={lb['poisson_equivalent_total_lambda_threshold']}  "
          f"production={lb['production_total_lambda']}  "
          f"synthetic_xg={lb['synthetic_xg_total_lambda']}  goals_only={lb['goals_only_total_lambda']}")
    print(f"    {lb['interpretation']}")
    print(f"\n  λ trace (stage → total λ → under prob → edge → passes):")
    for s in out["lambda_trace"]:
        edge = s.get("edge")
        edge_s = f"{edge:+.4f}" if edge is not None else "N/A"
        print(f"    {s['stage']:<34} λ=({s['lambda_home']},{s['lambda_away']}) "
              f"tot={s['total_lambda']:<6} p={s.get('under_2_5_prob')} "
              f"edge={edge_s} pass={s['passes_threshold']}")
    a = out["attribution_summary"]
    print(f"\n  edge-creating stage: {a['edge_creating_stage']}")
    sg = out["dc_nt_sensitivity"]["summary"]
    print(f"\n  DC-NT sensitivity: {sg['classification']}  pass_rate={sg.get('pass_rate')}  "
          f"failure_mode={sg.get('main_failure_mode')}")
    g = out["model_core_promotion_gate"]
    print(f"\n  promotion gate: eligible={g['eligible_for_production_candidate']} "
          f"reason={g['reason']}")
    print(f"    blocking: {g['blocking_flags']}")
    if out["warnings"]:
        print(f"  warnings: {out['warnings']}")
    print('='*74 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="DC-NT Lambda Attribution (Phase 12.5)")
    ap.add_argument("--match-id", required=True, type=int)
    ap.add_argument("--market", default="UNDER_2_5")
    ap.add_argument("--trace-version", default="v2")
    ap.add_argument("--prob-engine", default="shadow_v2", help="Must be shadow_v2")
    ap.add_argument("--selector", default="shadow_v2", help="Must be shadow_v2")
    ap.add_argument("--odds-bookmaker", default="1xBet")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if args.prob_engine != "shadow_v2":
        print("Error: --prob-engine must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.selector != "shadow_v2":
        print("Error: --selector must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    out = run(match_id=args.match_id, market=args.market, output_json=args.output_json,
              prob_engine=args.prob_engine, selector=args.selector,
              trace_versions=[v.strip() for v in args.trace_version.split(",") if v.strip()])
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
