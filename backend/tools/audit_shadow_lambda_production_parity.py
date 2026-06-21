"""
Shadow Model Core Production-Parity Audit — Phase 12.

Verifies the shadow model uses / compares against the SAME lambda math as
production, especially synthetic-xG / NT adjustment, and measures whether a
shadow watchlist candidate (e.g. 15789 UNDER_2_5) stays robust when lambda is
swapped to the production-compatible value.

Reuses production lambda math (core/prediction/lambda_computer.compute_legacy_lambda)
and the shadow engine/selector. Shadow-only: no Prediction writes, no
Match.best_bet, no production market selection, no LLM call, no calibration.
1xBet odds only. NO fabricated lambda values — absent data → null + reason.
"""
from __future__ import annotations

import argparse
import inspect
import json
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"

# Lambda modes compared (A..E per Phase 12 spec).
_MODES = [
    "legacy_lambda",
    "shadow_v2_lambda",
    "production_compatible_lambda",
    "goals_only_lambda",
    "synthetic_xg_lambda",
]

_PROMOTION_REQUIREMENTS = [
    "FORWARD_SAMPLE_MIN_100",
    "CALIBRATION_VALIDATED",
    "LLM_REMOVED_FROM_DECISION_PATH",
    "PIT_SAFE_FEATURES",
]


# ── Lambda source extraction ───────────────────────────────────────────────────

def _xg_lambda(stats: dict, venue_key: str) -> tuple[float | None, str]:
    """Synthetic/real xG-based raw lambda for one side. None + reason if absent."""
    for key in (venue_key, "xg_per_match"):
        v = stats.get(key)
        if v is not None:
            return round(float(v), 3), key
    return None, "NO_XG_FIELD"


def _goals_only_lambda(stats: dict) -> tuple[float | None, str]:
    """Naive goals-only proxy lambda = team avg goals scored. None + reason if absent."""
    v = stats.get("avg_goals_for")
    if v is not None:
        return round(float(v), 3), "avg_goals_for"
    return None, "NO_AVG_GOALS_FOR"


# ── Engine + selector per lambda mode ─────────────────────────────────────────

def _eval_mode(lam_home: float | None, lam_away: float | None,
               variance_context: dict, match_context: dict,
               reliability_context: dict, odds_summary: dict,
               target_market: str) -> dict:
    """Run engine v2 + selector v2 with given lambda; return target market row."""
    if lam_home is None or lam_away is None:
        return {"lambda_home": lam_home, "lambda_away": lam_away,
                "available": False, "reason": "LAMBDA_NOT_AVAILABLE"}

    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2
    from backend.core.prediction.shadow_market_selector_v2 import select_shadow_markets_v2

    engine_out = build_shadow_probabilities_v2(
        lambda_home=lam_home, lambda_away=lam_away,
        match_context=match_context, variance_context=variance_context,
    )
    sel = select_shadow_markets_v2(
        shadow_probs=engine_out, odds_summary=odds_summary,
        match_context=match_context, reliability_context=reliability_context,
    )
    cand = next((m for m in sel.get("markets", []) if m.get("market") == target_market), {})
    return {
        "lambda_home":  round(lam_home, 3),
        "lambda_away":  round(lam_away, 3),
        "available":    True,
        "model_prob":   cand.get("model_prob"),
        f"{target_market.lower()}_prob": cand.get("model_prob"),
        "implied_prob": cand.get("implied_prob"),
        "edge":         cand.get("edge"),
        "passes":       bool(cand.get("eligible")),
        "reason":       cand.get("reason"),
        "quote_bound":  cand.get("quote_bound", False),
    }


def _classify_parity(mode_results: dict, target_market: str) -> dict:
    """Classify production parity for the target market."""
    def _row(mode):
        return mode_results.get(mode) or {}

    legacy = _row("legacy_lambda")
    shadow = _row("shadow_v2_lambda")
    prod   = _row("production_compatible_lambda")

    legacy_pass = legacy.get("passes")
    shadow_pass = shadow.get("passes")
    prod_pass   = prod.get("passes")
    prod_edge   = prod.get("edge")

    # Edge positivity across the three production-relevant modes
    edges = {m: _row(m).get("edge") for m in
             ("legacy_lambda", "shadow_v2_lambda", "production_compatible_lambda")}
    all_positive = all(e is not None and e > 0 for e in edges.values())

    # Lambda-source sensitivity: does the edge flip sign on raw xG / goals-only?
    raw_edges = {m: _row(m).get("edge") for m in ("goals_only_lambda", "synthetic_xg_lambda")}
    syn_fails  = (raw_edges.get("synthetic_xg_lambda") is not None
                  and raw_edges["synthetic_xg_lambda"] <= 0)
    goals_fails = (raw_edges.get("goals_only_lambda") is not None
                   and raw_edges["goals_only_lambda"] <= 0)
    raw_flips = [m for m, e in raw_edges.items() if e is not None and e <= 0]

    flags: list[str] = []
    if syn_fails:
        flags.append("SYNTHETIC_XG_MODE_FAILS")
    if goals_fails:
        flags.append("GOALS_ONLY_MODE_FAILS")

    if prod_edge is None or not prod.get("available"):
        classification = "PRODUCTION_PARITY_FAIL"
        reason = "production_compatible_lambda_unavailable_or_no_edge"
    elif prod_edge <= 0:
        classification = "PRODUCTION_PARITY_FAIL"
        reason = f"production_compatible_edge={prod_edge}_not_positive"
    elif legacy_pass and shadow_pass and prod_pass:
        # Robust ONLY within the production-compatible lambda family — never plain "robust".
        classification = "PRODUCTION_COMPATIBLE_ROBUST"
        reason = "passes threshold under legacy, shadow_v2, and production_compatible lambda"
    elif all_positive:
        classification = "PRODUCTION_COMPATIBLE_SENSITIVE"
        reason = ("edge positive under all production-relevant lambdas but fails "
                  "selector threshold in at least one mode")
    else:
        classification = "PRODUCTION_PARITY_FAIL"
        reason = "edge non-positive in at least one production-relevant lambda mode"

    if prod_edge is not None and prod_edge > 0 and raw_flips:
        source_sensitivity = "LAMBDA_SOURCE_SENSITIVE"
        lambda_source_sensitivity = "EDGE_DEPENDS_ON_OPPONENT_ADJUSTED_LAMBDA"
        flags.insert(0, "LAMBDA_SOURCE_SENSITIVE")
        flags.append("EDGE_DEPENDS_ON_OPPONENT_ADJUSTED_LAMBDA")
        sensitivity_note = (
            f"production edge +{prod_edge} holds only under opponent-adjusted "
            f"(DC/adj) lambda; edge non-positive under {raw_flips} (raw xG/goals). "
            f"Edge is a bet ON the DC/opponent-adjustment, not just the market price."
        )
    else:
        source_sensitivity = "LAMBDA_SOURCE_STABLE"
        lambda_source_sensitivity = "EDGE_STABLE_ACROSS_LAMBDA_SOURCES"
        sensitivity_note = "edge sign consistent across raw and adjusted lambda sources"

    # A source-sensitive candidate is never a production candidate (audit-only here).
    production_candidate_allowed = (
        classification == "PRODUCTION_COMPATIBLE_ROBUST"
        and source_sensitivity == "LAMBDA_SOURCE_STABLE"
    )

    return {
        "classification": classification,
        "reason": reason,
        "edges": edges,
        "raw_lambda_edges": raw_edges,
        "source_sensitivity": source_sensitivity,
        "lambda_source_sensitivity": lambda_source_sensitivity,
        "sensitivity_note": sensitivity_note,
        "flags": flags,
        "production_candidate_allowed": production_candidate_allowed,
        "legacy_passes": legacy_pass,
        "shadow_v2_passes": shadow_pass,
        "production_compatible_passes": prod_pass,
    }


# ── Decision-path LLM audit (source inspection) ───────────────────────────────

def _decision_path_audit() -> dict:
    """Static audit: does the production market-pick path use the LLM? Shadow doesn't."""
    import backend.services.market_service as _ms
    import backend.core.prediction.shadow_market_selector_v2 as _sel
    ms_src = inspect.getsource(_ms)
    sel_src = inspect.getsource(_sel)
    # Production market_service uses LLM Turn 1 direction (Framework B): _llm_valid / llm pick
    prod_uses_llm = ("_llm_valid" in ms_src) or ("llm" in ms_src.lower())
    # Precise tokens (avoid matching a "No LLM" docstring): real imports / call sites.
    _llm_tokens = ("openai", "ollama_", "llm_service", "chat_completion", "chat_stream")
    shadow_uses_llm = any(t in sel_src.lower() for t in _llm_tokens)
    return {
        "production_uses_llm_for_market_pick": bool(prod_uses_llm),
        "shadow_uses_llm_for_market_pick": bool(shadow_uses_llm),
        "production_candidate_requires_llm_removal": bool(prod_uses_llm),
        "note": "Framework B: production uses LLM Turn 1 as primary 1x2 direction; "
                "shadow selector is pure math. Audit only — LLM not removed.",
    }


# ── Per-match audit ────────────────────────────────────────────────────────────

def _audit_match(db, match_id: int, target_market: str) -> dict:
    from backend.models.database import Match
    from backend.tools.materialize_shadow_prediction_snapshot import _enrich_stats_for_match
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    from backend.services.odds_service import get_odds_summary

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {"match_id": match_id, "error": "match_not_found"}

    league = match.league
    enriched_h, enriched_a = _enrich_stats_for_match(db, match)
    odds = get_odds_summary(match_id, db)

    warnings: list[str] = []

    # ── Production-compatible lambda (REAL production math, fresh) ─────────────
    prod_lh, prod_la, prod_meta = compute_legacy_lambda(
        enriched_h, enriched_a, league, market_odds=odds, include_trace=False)
    warnings.extend(prod_meta.get("warnings", []))

    # ── legacy lambda = the production math the shadow harness uses ───────────
    # (compute_legacy_lambda IS the legacy/production path → identical by construction)
    legacy_lh, legacy_la = prod_lh, prod_la

    # ── shadow_v2 lambda via simulate (legacy + graph v2 adjustments) ────────
    materialized = {
        "legacy_lambda": {"home": legacy_lh, "away": legacy_la},
        "legacy_lambda_source": prod_meta.get("lambda_source", "legacy_prediction_pipeline"),
        "lambda_warnings": prod_meta.get("warnings", []),
    }
    sim = simulate_match(db, match_id, materialized=materialized,
                         trace_versions=["v2"], prob_engine="shadow_v2", selector="shadow_v2")
    gs_v2 = sim.get("graph_shadow_v2") or {}
    sha_lam = gs_v2.get("lambda") or {}
    shadow_lh = sha_lam.get("home", legacy_lh)
    shadow_la = sha_lam.get("away", legacy_la)

    # variance + reliability (held constant across modes — isolates lambda effect)
    ped = sim.get("prob_engine_detail") or {}
    var_ctx_full = (ped.get("shadow_lambda") or {}).get("variance_context") or {}
    variance_context = {
        "var_home": var_ctx_full.get("var_home"),
        "var_away": var_ctx_full.get("var_away"),
        "n_matches": var_ctx_full.get("n_matches"),
    }
    sel_meta = (sim.get("shadow_selector_v2") or {}).get("metadata") or {}
    reliability_context = {
        "team_stats_tier": sel_meta.get("reliability_tier", "MEDIUM"),
        "player_coverage": 0.0,
        "variance_warnings": [],
    }
    match_context = {
        "is_nt":  bool((sim.get("league") or "")
                       and ("world cup" in league.lower() or "nations" in league.lower()
                            or "qualif" in league.lower() or "friendl" in league.lower()
                            or "copa" in league.lower() or "euro" in league.lower())),
        "is_cup": False,
        "league": league,
    }

    # ── synthetic-xG + goals-only lambdas (REAL data or explicit null) ───────
    syn_lh, syn_lh_src = _xg_lambda(enriched_h, "xg_home_pm")
    syn_la, syn_la_src = _xg_lambda(enriched_a, "xg_away_pm")
    go_lh, go_lh_src = _goals_only_lambda(enriched_h)
    go_la, go_la_src = _goals_only_lambda(enriched_a)
    if syn_lh is None or syn_la is None:
        warnings.append("SYNTHETIC_XG_LAMBDA_PARTIAL_OR_MISSING")
    if go_lh is None or go_la is None:
        warnings.append("GOALS_ONLY_LAMBDA_PARTIAL_OR_MISSING")
    if match_context["is_nt"]:
        warnings.append("SYNTHETIC_XG_FOR_NT_FROM_SHOTS_PROXY")

    lambda_sources = {
        "legacy_lambda":                {"home": legacy_lh, "away": legacy_la,
                                         "source": "compute_legacy_lambda (production math)"},
        "shadow_v2_lambda":             {"home": round(shadow_lh, 3), "away": round(shadow_la, 3),
                                         "source": "legacy + graph_v2 adjustments"},
        "production_compatible_lambda": {"home": prod_lh, "away": prod_la,
                                         "source": "compute_legacy_lambda fresh (identical to legacy)"},
        "synthetic_xg_lambda":          {"home": syn_lh, "away": syn_la,
                                         "source_home": syn_lh_src, "source_away": syn_la_src},
        "goals_only_lambda":            {"home": go_lh, "away": go_la,
                                         "source_home": go_lh_src, "source_away": go_la_src},
    }

    # ── deltas vs production-compatible ───────────────────────────────────────
    def _delta(lh, la):
        if lh is None or la is None:
            return {"home_pp": None, "away_pp": None}
        return {
            "home_pp": round((lh - prod_lh) / prod_lh * 100, 2) if prod_lh else None,
            "away_pp": round((la - prod_la) / prod_la * 100, 2) if prod_la else None,
        }
    deltas = {
        "legacy_vs_production":      _delta(legacy_lh, legacy_la),
        "shadow_v2_vs_production":   _delta(shadow_lh, shadow_la),
        "synthetic_xg_vs_production": _delta(syn_lh, syn_la),
        "goals_only_vs_production":  _delta(go_lh, go_la),
    }

    # ── target market under each lambda mode ─────────────────────────────────
    mode_lambdas = {
        "legacy_lambda":                (legacy_lh, legacy_la),
        "shadow_v2_lambda":             (shadow_lh, shadow_la),
        "production_compatible_lambda": (prod_lh, prod_la),
        "goals_only_lambda":            (go_lh, go_la),
        "synthetic_xg_lambda":          (syn_lh, syn_la),
    }
    mode_results: dict[str, dict] = {}
    lambda_mode_results: list[dict] = []
    target_cand = None
    if odds:
        for mode in _MODES:
            lh, la = mode_lambdas[mode]
            row = _eval_mode(lh, la, variance_context, match_context,
                             reliability_context, odds, target_market)
            row = {"mode": mode, **row}
            mode_results[mode] = row
            lambda_mode_results.append(row)
        # raw odds for the target market
        sel0 = sim.get("shadow_selector_v2") or {}
        target_cand = next((m for m in sel0.get("markets", [])
                            if m.get("market") == target_market), {})
    else:
        warnings.append("NO_1XBET_ODDS_AVAILABLE")

    parity = _classify_parity(mode_results, target_market) if mode_results else {
        "classification": "PRODUCTION_PARITY_FAIL", "reason": "no_odds_no_evaluation", "edges": {}}

    target_market_block = {
        "market":     target_market,
        "raw_odds":   (target_cand or {}).get("raw_odds"),
        "quote_bound": (target_cand or {}).get("quote_bound", False),
        "lambda_mode_results": lambda_mode_results,
        "classification": parity["classification"],
        "parity_reason":  parity["reason"],
        "source_sensitivity": parity.get("source_sensitivity"),
        "lambda_source_sensitivity": parity.get("lambda_source_sensitivity"),
        "sensitivity_note": parity.get("sensitivity_note"),
        "flags": parity.get("flags", []),
        "production_candidate_allowed": parity.get("production_candidate_allowed", False),
        "raw_lambda_edges": parity.get("raw_lambda_edges"),
    }

    # Blocking flags for the model-core promotion gate
    blocking = ["NO_FORWARD_SAMPLE_YET", "CALIBRATION_NOT_VALIDATED",
                "LLM_STILL_IN_PRODUCTION_DECISION_PATH"]
    if parity.get("source_sensitivity") == "LAMBDA_SOURCE_SENSITIVE":
        blocking.append("EDGE_DEPENDS_ON_OPPONENT_ADJUSTED_LAMBDA")

    return {
        "match_id":       match_id,
        "fixture":        f"{match.home_team} vs {match.away_team}",
        "league":         league,
        "odds_available": bool(odds),
        "lambda_sources": lambda_sources,
        "deltas":         deltas,
        "target_market":  target_market_block,
        "production_candidate_gate": {
            "eligible": False,
            "reason":   ("LAMBDA_SOURCE_SENSITIVE"
                         if parity.get("source_sensitivity") == "LAMBDA_SOURCE_SENSITIVE"
                         else "NO_FORWARD_SAMPLE_YET"),
            "model_core_parity": parity["classification"],
            "source_sensitivity": parity.get("source_sensitivity"),
            "production_candidate_allowed": parity.get("production_candidate_allowed", False),
            "blocking_flags": blocking,
            "requires": list(_PROMOTION_REQUIREMENTS),
        },
        "warnings": sorted(set(warnings)),
        "used_for_final_prediction": False,
        "production_write": False,
    }


# ── Runner ─────────────────────────────────────────────────────────────────────

def run(match_ids: list[int], target_market: str = "UNDER_2_5",
        output_json: str | None = None,
        prob_engine: str = "shadow_v2", selector: str = "shadow_v2",
        trace_versions: list[str] | None = None,
        include_robustness: bool = False,
        group_correlated_markets: bool = False) -> dict:
    """Audit lambda production parity across matches. Shadow-only."""
    if prob_engine != "shadow_v2":
        raise ValueError(f"parity audit requires prob_engine=shadow_v2, got {prob_engine!r}")
    if selector != "shadow_v2":
        raise ValueError(f"parity audit requires selector=shadow_v2, got {selector!r}")

    from backend.models.database import SessionLocal

    db = SessionLocal()
    audits: list[dict] = []
    try:
        for mid in match_ids:
            audits.append(_audit_match(db, mid, target_market))
    finally:
        db.close()

    decision_path = _decision_path_audit()

    # Parity classification counts
    counts: dict[str, int] = {}
    for a in audits:
        if "error" in a:
            continue
        c = a["target_market"]["classification"]
        counts[c] = counts.get(c, 0) + 1

    out = {
        "tool": "audit_shadow_lambda_production_parity",
        "used_for_final_prediction": False,
        "production_write": False,
        "bookmaker": _BOOKMAKER,
        "target_market": target_market,
        "summary": {
            "matches": len(audits),
            "parity_classification_counts": counts,
        },
        "decision_path_audit": decision_path,
        "audits": audits,
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[parity] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*72}")
    print("Shadow Model Core Production-Parity Audit — Phase 12")
    print(f"  SHADOW_ONLY | NOT_PRODUCTION | bookmaker=1xBet | target={out['target_market']}")
    print(f"{'='*72}")
    dp = out["decision_path_audit"]
    print(f"  decision-path: production_uses_llm={dp['production_uses_llm_for_market_pick']}  "
          f"shadow_uses_llm={dp['shadow_uses_llm_for_market_pick']}  "
          f"requires_llm_removal={dp['production_candidate_requires_llm_removal']}")
    print(f"  parity counts: {out['summary']['parity_classification_counts']}")

    for a in out["audits"]:
        if "error" in a:
            print(f"\nMatch {a['match_id']}: ERROR {a['error']}"); continue
        print(f"\nMatch {a['match_id']}: {a['fixture']} ({a['league']})  odds={a['odds_available']}")
        ls = a["lambda_sources"]
        for mode in _MODES:
            m = ls[mode]
            print(f"    {mode:<30} home={m.get('home')}  away={m.get('away')}")
        tm = a["target_market"]
        print(f"    [{tm['market']}] raw_odds={tm['raw_odds']} → {tm['classification']}")
        if tm.get("lambda_source_sensitivity"):
            print(f"      λ-source: {tm['lambda_source_sensitivity']}")
            if tm.get("sensitivity_note"):
                print(f"        {tm['sensitivity_note']}")
        for r in tm["lambda_mode_results"]:
            if not r.get("available"):
                print(f"      {r['mode']:<30} UNAVAILABLE ({r.get('reason')})")
            else:
                edge = r.get("edge")
                edge_s = f"{edge:+.4f}" if edge is not None else "N/A"
                print(f"      {r['mode']:<30} λ=({r['lambda_home']},{r['lambda_away']})  "
                      f"prob={r.get('model_prob')}  edge={edge_s}  passes={r.get('passes')}")
        g = a["production_candidate_gate"]
        print(f"    gate: eligible={g['eligible']} reason={g['reason']} "
              f"parity={g['model_core_parity']}")
        if a["warnings"]:
            print(f"    warnings: {a['warnings']}")
    print(f"{'='*72}\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Shadow Model Core Production-Parity Audit (Phase 12)")
    ap.add_argument("--match-ids", required=True, help="Comma-separated match IDs")
    ap.add_argument("--target-market", default="UNDER_2_5")
    ap.add_argument("--trace-version", default="v2")
    ap.add_argument("--prob-engine", default="shadow_v2", help="Must be shadow_v2")
    ap.add_argument("--selector", default="shadow_v2", help="Must be shadow_v2")
    ap.add_argument("--odds-bookmaker", default="1xBet")
    ap.add_argument("--include-robustness", action="store_true")
    ap.add_argument("--group-correlated-markets", action="store_true")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if args.prob_engine != "shadow_v2":
        print("Error: --prob-engine must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.selector != "shadow_v2":
        print("Error: --selector must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    ids = [int(x.strip()) for x in args.match_ids.split(",")]
    out = run(
        match_ids=ids, target_market=args.target_market, output_json=args.output_json,
        prob_engine=args.prob_engine, selector=args.selector,
        trace_versions=[v.strip() for v in args.trace_version.split(",") if v.strip()],
        include_robustness=args.include_robustness,
        group_correlated_markets=args.group_correlated_markets,
    )
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
