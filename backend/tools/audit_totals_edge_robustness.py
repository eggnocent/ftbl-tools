"""
Totals Edge Robustness & NB Variance Stress Test — Phase 9.7.

Stress-tests whether a totals shadow bet (e.g. UNDER_2_5) keeps a positive,
threshold-passing edge when the NB variance assumption is perturbed:
simple Poisson, variance shrink (25/50/75%), variance caps (2x/3x mean),
Dixon-Coles on/off, FIFA signal off, and lambda trace v1 vs v2.

Reuses production math (core/math/ensemble.py via shadow_probability_engine_v2)
and the shadow selector gates (shadow_market_selector_v2). Shadow-only:
no DB writes, no LLM, no production market selection, 1xBet odds only.
"""
from __future__ import annotations

import argparse
import json
import logging
import statistics
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"

# Scenario order (A..L per Phase 9.7 spec)
_SCENARIOS = [
    "A_simple_poisson",
    "B_nb_poisson_blend_current",
    "C_nb_variance_shrink_25",
    "D_nb_variance_shrink_50",
    "E_nb_variance_shrink_75",
    "F_nb_variance_cap_2x_mean",
    "G_nb_variance_cap_3x_mean",
    "H_dc_off",
    "I_dc_on",
    "J_fifa_signal_off",
    "K_lambda_trace_v1",
    "L_lambda_trace_v2",
]

# Robustness classification thresholds
_ROBUST_PASS_RATE = 0.75
_ROBUST_MIN_EDGE  = 0.02
_SENSITIVE_PASS_RATE = 0.50
_VARIANCE_SMALL_N = 30


# ── Variance transforms ───────────────────────────────────────────────────────

def _shrink_var(var: float | None, mean: float, frac: float) -> float | None:
    """Shrink excess variance (var - mean) toward the mean by `frac`.

    frac=0.5 → halve the overdispersion. Returns None if var is None.
    """
    if var is None:
        return None
    excess = var - mean
    return round(mean + (1.0 - frac) * excess, 4)


def _cap_var(var: float | None, mean: float, mult: float) -> float | None:
    """Cap variance at mult×mean."""
    if var is None:
        return None
    return round(min(var, mult * mean), 4)


# ── Engine + selector per scenario ────────────────────────────────────────────

def _run_engine(lam_h: float, lam_a: float, var_h: float | None, var_a: float | None,
                n_matches: int | None, match_context: dict, dc_off: bool) -> dict:
    """Call shadow_probability_engine_v2 with given inputs.

    dc_off=True forces Dixon-Coles rho to 0 by patching the rho sources around the
    ensemble call (shadow-only; production math otherwise unchanged).
    """
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2

    var_ctx = {"var_home": var_h, "var_away": var_a, "n_matches": n_matches}

    if not dc_off:
        return build_shadow_probabilities_v2(
            lambda_home=lam_h, lambda_away=lam_a,
            match_context=match_context, variance_context=var_ctx,
        )

    # dc_off: zero out every rho source ensemble.py / engine v2 may read.
    from unittest.mock import patch
    with patch("backend.core.math.dc_fit.load_dc_rho", return_value=(0.0, 0.0)), \
         patch("backend.core.config.DC_RHO_NT_DEFAULT", 0.0), \
         patch("backend.core.config.DC_RHO_DEFAULT", 0.0), \
         patch("backend.core.config.DC_RHO_CUP_DEFAULT", 0.0):
        return build_shadow_probabilities_v2(
            lambda_home=lam_h, lambda_away=lam_a,
            match_context=match_context, variance_context=var_ctx,
        )


def _eval_target(engine_out: dict, odds_summary: dict, match_context: dict,
                 reliability_context: dict, target_market: str) -> dict:
    """Run shadow selector on engine probs and return the target market candidate."""
    from backend.core.prediction.shadow_market_selector_v2 import select_shadow_markets_v2
    sel = select_shadow_markets_v2(
        shadow_probs=engine_out,
        odds_summary=odds_summary,
        match_context=match_context,
        reliability_context=reliability_context,
    )
    cand = next((m for m in sel.get("markets", []) if m.get("market") == target_market), None)
    return cand or {}


def _run_scenario(name: str, lam: tuple[float, float], var: tuple[float | None, float | None],
                  n_matches: int | None, dc_off: bool,
                  match_context: dict, odds_summary: dict, reliability_context: dict,
                  target_market: str, devig_implied: float | None) -> dict:
    """Execute one stress scenario and return its row."""
    lam_h, lam_a = lam
    var_h, var_a = var
    engine_out = _run_engine(lam_h, lam_a, var_h, var_a, n_matches, match_context, dc_off)

    # Target model prob from engine totals (e.g. under_2_5)
    cand = _eval_target(engine_out, odds_summary, match_context, reliability_context, target_market)
    model_prob = cand.get("model_prob")
    implied = cand.get("implied_prob") if cand.get("implied_prob") is not None else devig_implied
    edge = cand.get("edge")
    if edge is None and model_prob is not None and implied is not None:
        edge = round(model_prob - implied, 4)
    final_req = cand.get("effective_min_edge")
    passes = bool(cand.get("eligible"))
    quote_bound = cand.get("quote_bound", False)

    return {
        "scenario":            name,
        "lambda_home":         round(lam_h, 4),
        "lambda_away":         round(lam_a, 4),
        "var_home":            var_h,
        "var_away":            var_a,
        "nb_active":           engine_out.get("nb_params") is not None,
        "dc_rho":              (engine_out.get("dc_context") or {}).get("rho") if not dc_off else 0.0,
        f"{target_market.lower()}_prob": model_prob,
        "model_prob":          model_prob,
        "implied_prob":        implied,
        "edge":                edge,
        "passes_threshold":    passes,
        "final_required_edge": final_req,
        "quote_bound":         quote_bound,
        "reason":              cand.get("reason"),
    }


# ── Classification ─────────────────────────────────────────────────────────────

def _classify(rows: list[dict], threshold: float, quote_bound_ok: bool) -> dict:
    """Classify edge robustness as ROBUST / SENSITIVE / FRAGILE."""
    edges = [r["edge"] for r in rows if r.get("edge") is not None]
    passes = [r for r in rows if r.get("passes_threshold")]
    pass_rate = round(len(passes) / len(rows), 4) if rows else 0.0

    min_edge    = round(min(edges), 4) if edges else 0.0
    median_edge = round(statistics.median(edges), 4) if edges else 0.0
    max_edge    = round(max(edges), 4) if edges else 0.0

    by_name = {r["scenario"]: r for r in rows}
    simple_poisson_edge = (by_name.get("A_simple_poisson") or {}).get("edge")
    shrink50 = by_name.get("D_nb_variance_shrink_50") or {}
    shrink50_passes = bool(shrink50.get("passes_threshold"))
    shrink50_edge = shrink50.get("edge")

    nb_current = (by_name.get("B_nb_poisson_blend_current") or {}).get("edge")
    nb_variance_contribution = (
        round(nb_current - simple_poisson_edge, 4)
        if (nb_current is not None and simple_poisson_edge is not None) else None
    )
    edge_depends_on_nb = (
        nb_variance_contribution is not None and abs(nb_variance_contribution) >= 0.02
    )

    # Hard fragility conditions (checked first)
    fragile_reasons: list[str] = []
    if pass_rate < _SENSITIVE_PASS_RATE:
        fragile_reasons.append(f"pass_rate={pass_rate}_lt_0.50")
    if simple_poisson_edge is not None and simple_poisson_edge < 0:
        fragile_reasons.append(f"simple_poisson_edge={simple_poisson_edge}_negative")
    if not shrink50_passes:
        fragile_reasons.append("edge_disappears_under_50pct_variance_shrink")

    if fragile_reasons:
        classification = "FRAGILE"
        reason = "; ".join(fragile_reasons)
    elif pass_rate >= _ROBUST_PASS_RATE and min_edge >= _ROBUST_MIN_EDGE and quote_bound_ok:
        classification = "ROBUST"
        reason = (f"pass_rate={pass_rate}>=0.75, min_edge={min_edge}>=0.02, "
                  f"quote_bound, simple_poisson_edge={simple_poisson_edge} positive, "
                  f"survives 50% variance shrink")
    elif pass_rate >= _SENSITIVE_PASS_RATE and median_edge >= threshold:
        classification = "SENSITIVE"
        reason = (f"pass_rate={pass_rate}>=0.50, median_edge={median_edge}>=threshold "
                  f"({threshold}); edge partly variance-dependent "
                  f"(nb_contribution={nb_variance_contribution})")
    else:
        classification = "FRAGILE"
        reason = (f"pass_rate={pass_rate}, median_edge={median_edge} below threshold {threshold}")

    return {
        "scenario_count":           len(rows),
        "pass_count":               len(passes),
        "pass_rate":                pass_rate,
        "min_edge":                 min_edge,
        "median_edge":              median_edge,
        "max_edge":                 max_edge,
        "simple_poisson_edge":      simple_poisson_edge,
        "nb_current_edge":          nb_current,
        "shrink50_edge":            shrink50_edge,
        "shrink50_passes":          shrink50_passes,
        "nb_variance_contribution": nb_variance_contribution,
        "edge_depends_on_nb":       edge_depends_on_nb,
        "quote_bound_ok":           quote_bound_ok,
        "classification":           classification,
        "reason":                   reason,
    }


# ── Variance audit ─────────────────────────────────────────────────────────────

def _variance_audit(base_var: dict, match_context: dict, classification: dict,
                    is_prematch_safe: bool, threshold: float) -> dict:
    """Variance source audit + warnings."""
    n = base_var.get("n_matches")
    warnings: list[str] = []
    if n is not None and n < _VARIANCE_SMALL_N:
        warnings.append("VARIANCE_SAMPLE_SMALL_N_LT_30")
    # Edge-dependent only when the edge would NOT clear the gate without NB
    # (simple-Poisson edge below required edge) or the bet is FRAGILE.
    sp_edge = classification.get("simple_poisson_edge")
    edge_dependent = (
        classification["classification"] == "FRAGILE"
        or (sp_edge is not None and sp_edge < threshold)
    )
    if edge_dependent:
        warnings.append("VARIANCE_EDGE_DEPENDENT")
    # TeamStats season aggregate has no explicit point-in-time cutoff mechanism.
    warnings.append("VARIANCE_SOURCE_NOT_POINT_IN_TIME")
    # NT matches are venue-neutral; overall variance is correct (no venue split mismatch).
    if not match_context.get("is_nt"):
        # Heuristic flag: overall variance used while lambda may be venue-specific.
        if base_var.get("venue") in (None, "overall"):
            warnings.append("VARIANCE_VENUE_MISMATCH")

    return {
        "home_mean":        base_var.get("home_mean"),
        "away_mean":        base_var.get("away_mean"),
        "home_var":         base_var.get("var_home"),
        "away_var":         base_var.get("var_away"),
        "n_matches":        n,
        "source":           base_var.get("source"),
        "venue":            base_var.get("venue", "overall"),
        "is_prematch_safe": is_prematch_safe,
        "warnings":         warnings,
    }


# ── Base data extraction ───────────────────────────────────────────────────────

def _extract_base(sim_result: dict, target_market: str) -> dict | None:
    """Pull base lambdas, variance, fifa adj, odds, reliability from a sim result."""
    if "error" in sim_result or sim_result.get("skipped"):
        return None

    ped = sim_result.get("prob_engine_detail") or {}
    sl  = ped.get("shadow_lambda") or {}
    var_ctx = sl.get("variance_context") or {}

    gs_v2 = sim_result.get("graph_shadow_v2") or {}
    sha_lam = gs_v2.get("lambda") or sl.get("lambda") or {}
    leg_lam = (sim_result.get("legacy") or {}).get("lambda") or {}

    fifa = (sim_result.get("v2_component_detail") or {}).get("fifa_ranking_v2") or {}

    sel = sim_result.get("shadow_selector_v2") or {}
    meta = sel.get("metadata") or {}
    target_cand = next((m for m in sel.get("markets", []) if m.get("market") == target_market), {})

    return {
        "match_id":  sim_result.get("match_id"),
        "fixture":   sim_result.get("fixture"),
        "league":    sim_result.get("league"),
        "odds_available": sim_result.get("odds_available", False),
        "legacy_lambda":  {"home": leg_lam.get("home"), "away": leg_lam.get("away")},
        "shadow_lambda":  {"home": sha_lam.get("home"), "away": sha_lam.get("away")},
        "variance": {
            "var_home":  var_ctx.get("var_home"),
            "var_away":  var_ctx.get("var_away"),
            "home_mean": var_ctx.get("home_mean"),
            "away_mean": var_ctx.get("away_mean"),
            "n_matches": var_ctx.get("n_matches"),
            "source":    var_ctx.get("source"),
            "venue":     "overall",
        },
        "fifa": {
            "home_adj_pct": fifa.get("home_adj_pct"),
            "away_adj_pct": fifa.get("away_adj_pct"),
            "enabled":      fifa.get("enabled", False),
        },
        "reliability_tier": meta.get("reliability_tier", "MEDIUM"),
        "target_candidate": {
            "raw_odds":      target_cand.get("raw_odds"),
            "quote_bound":   target_cand.get("quote_bound", False),
            "implied_prob":  target_cand.get("implied_prob"),
            "model_prob":    target_cand.get("model_prob"),
            "edge":          target_cand.get("edge"),
            "effective_min_edge": target_cand.get("effective_min_edge"),
        },
    }


# ── Main runner ───────────────────────────────────────────────────────────────

def run(match_id: int, market: str = "UNDER_2_5",
        snapshot_json: str | None = None,
        output_json: str | None = None,
        require_real_lambda: bool = False,
        trace_versions: list[str] | None = None,
        prob_engine: str = "shadow_v2",
        selector: str = "shadow_v2") -> dict:
    """Robustness audit for one totals market on one match. Shadow-only."""
    if prob_engine != "shadow_v2":
        raise ValueError(f"audit_totals_edge_robustness requires prob_engine=shadow_v2, got {prob_engine!r}")
    if selector != "shadow_v2":
        raise ValueError(f"audit_totals_edge_robustness requires selector=shadow_v2, got {selector!r}")

    from backend.models.database import SessionLocal, Match
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    from backend.services.odds_service import get_odds_summary

    # Load materialized snapshot for this match
    materialized = None
    if snapshot_json:
        with open(snapshot_json) as f:
            snap = json.load(f)
        for r in snap.get("results", []):
            if r.get("match_id") == match_id:
                materialized = r
                break

    if require_real_lambda:
        ll = (materialized or {}).get("legacy_lambda", {})
        if ll.get("home") is None or ll.get("away") is None:
            raise ValueError(f"real legacy λ not available for match {match_id} (--require-real-legacy-lambda)")

    versions = trace_versions or ["v2"]

    db = SessionLocal()
    try:
        sim = simulate_match(db, match_id, materialized=materialized,
                             trace_versions=versions, prob_engine=prob_engine, selector=selector)
        base = _extract_base(sim, market)
        if base is None:
            raise ValueError(f"could not extract base data for match {match_id} (error/skipped)")

        odds_summary = get_odds_summary(match_id, db)

        # Prematch safety: variance contains no post-kickoff data when match is upcoming
        match = db.query(Match).filter(Match.id == match_id).first()
        status = (getattr(match, "status", "") or "").lower()
        is_prematch_safe = status not in ("finished", "ft", "completed")
    finally:
        db.close()

    if not odds_summary or not (odds_summary.get("h2h") or {}).get("implied_home"):
        raise ValueError(f"no 1xBet odds for match {match_id} — cannot bind raw quotes")

    match_context = {
        "is_nt":  bool((materialized or {}).get("is_national_team_match"))
                  or "world cup" in (base["league"] or "").lower()
                  or "nations" in (base["league"] or "").lower()
                  or "qualif" in (base["league"] or "").lower(),
        "is_cup": False,
        "league": base["league"],
    }

    # Reliability context — replicates simulate_match selector wiring (player_coverage=0.0)
    reliability_context = {
        "team_stats_tier": base["reliability_tier"],
        "player_coverage": 0.0,
        "variance_warnings": [],
    }

    # Target devig implied (constant across scenarios)
    devig_implied = base["target_candidate"].get("implied_prob")
    quote_bound_ok = bool(base["target_candidate"].get("quote_bound"))
    raw_odds = base["target_candidate"].get("raw_odds")

    # Lambdas
    sha = base["shadow_lambda"]
    leg = base["legacy_lambda"]
    sha_h, sha_a = float(sha["home"]), float(sha["away"])
    leg_h = float(leg["home"]) if leg.get("home") is not None else sha_h
    leg_a = float(leg["away"]) if leg.get("away") is not None else sha_a

    # FIFA-off lambda: reverse the multiplicative fifa adjustment
    fifa = base["fifa"]
    fha = fifa.get("home_adj_pct")
    faa = fifa.get("away_adj_pct")
    if fifa.get("enabled") and fha is not None and faa is not None and (1 + fha) != 0 and (1 + faa) != 0:
        fifa_off_h = round(sha_h / (1 + fha), 4)
        fifa_off_a = round(sha_a / (1 + faa), 4)
        fifa_off_note = "fifa multiplicative adj reversed from shadow lambda"
    else:
        fifa_off_h, fifa_off_a = leg_h, leg_a
        fifa_off_note = "fifa component unavailable — fell back to legacy lambda"

    # Variance
    v = base["variance"]
    var_h, var_a, n = v["var_home"], v["var_away"], v["n_matches"]
    mean_h = v["home_mean"] if v["home_mean"] is not None else sha_h
    mean_a = v["away_mean"] if v["away_mean"] is not None else sha_a

    # Build scenario configs
    configs = {
        "A_simple_poisson":          dict(lam=(sha_h, sha_a), var=(None, None), dc_off=False),
        "B_nb_poisson_blend_current": dict(lam=(sha_h, sha_a), var=(var_h, var_a), dc_off=False),
        "C_nb_variance_shrink_25":   dict(lam=(sha_h, sha_a),
                                          var=(_shrink_var(var_h, mean_h, 0.25), _shrink_var(var_a, mean_a, 0.25)), dc_off=False),
        "D_nb_variance_shrink_50":   dict(lam=(sha_h, sha_a),
                                          var=(_shrink_var(var_h, mean_h, 0.50), _shrink_var(var_a, mean_a, 0.50)), dc_off=False),
        "E_nb_variance_shrink_75":   dict(lam=(sha_h, sha_a),
                                          var=(_shrink_var(var_h, mean_h, 0.75), _shrink_var(var_a, mean_a, 0.75)), dc_off=False),
        "F_nb_variance_cap_2x_mean": dict(lam=(sha_h, sha_a),
                                          var=(_cap_var(var_h, mean_h, 2.0), _cap_var(var_a, mean_a, 2.0)), dc_off=False),
        "G_nb_variance_cap_3x_mean": dict(lam=(sha_h, sha_a),
                                          var=(_cap_var(var_h, mean_h, 3.0), _cap_var(var_a, mean_a, 3.0)), dc_off=False),
        "H_dc_off":                  dict(lam=(sha_h, sha_a), var=(var_h, var_a), dc_off=True),
        "I_dc_on":                   dict(lam=(sha_h, sha_a), var=(var_h, var_a), dc_off=False),
        "J_fifa_signal_off":         dict(lam=(fifa_off_h, fifa_off_a), var=(var_h, var_a), dc_off=False),
        "K_lambda_trace_v1":         dict(lam=(leg_h, leg_a), var=(var_h, var_a), dc_off=False),
        "L_lambda_trace_v2":         dict(lam=(sha_h, sha_a), var=(var_h, var_a), dc_off=False),
    }

    rows: list[dict] = []
    for name in _SCENARIOS:
        cfg = configs[name]
        rows.append(_run_scenario(
            name=name, lam=cfg["lam"], var=cfg["var"], n_matches=n, dc_off=cfg["dc_off"],
            match_context=match_context, odds_summary=odds_summary,
            reliability_context=reliability_context,
            target_market=market, devig_implied=devig_implied,
        ))

    threshold = base["target_candidate"].get("effective_min_edge") or 0.05
    robustness = _classify(rows, threshold, quote_bound_ok)
    variance_audit = _variance_audit(v, match_context, robustness, is_prematch_safe, threshold)

    # Driver explanation.
    # NB is the *primary* driver only if the edge needs it to clear the gate
    # (simple-Poisson edge below required). Otherwise the edge is carried by the
    # lambda-vs-market-price mismatch and NB is at most a secondary contributor.
    sp_edge = robustness["simple_poisson_edge"]
    nb_is_primary = sp_edge is not None and sp_edge < threshold
    primary_driver = "NB_VARIANCE_CONTEXT" if nb_is_primary else "LAMBDA_VS_MARKET_PRICE"
    secondary_driver = "NB_VARIANCE_CONTEXT" if (robustness["edge_depends_on_nb"] and not nb_is_primary) else "lambda_trace_v2"
    survives = robustness["classification"] in ("ROBUST", "SENSITIVE")
    driver_explanation = {
        "primary_driver":   primary_driver,
        "secondary_driver": secondary_driver,
        "quote_binding":    "RAW_1XBET_QUOTE_BOUND" if quote_bound_ok else "RAW_ODDS_NOT_BOUND",
        "note": (
            f"{market} edge {'survives' if survives else 'does not survive'} variance "
            f"stress (classification={robustness['classification']}). "
            f"NB variance contributes {robustness['nb_variance_contribution']} vs simple Poisson; "
            f"simple-Poisson edge={robustness['simple_poisson_edge']}, "
            f"50%-shrink edge={robustness['shrink50_edge']}."
        ),
    }

    # Shadow recommendation flag
    shadow_warnings: list[str] = []
    if robustness["classification"] == "FRAGILE":
        shadow_warnings.append("SHADOW_BET_FRAGILE_VARIANCE_DEPENDENT")

    out = {
        "tool":     "audit_totals_edge_robustness",
        "used_for_final_prediction": False,
        "production_write": False,
        "bookmaker": _BOOKMAKER,
        "match_id":  base["match_id"],
        "fixture":   base["fixture"],
        "league":    base["league"],
        "market":    market,
        "raw_odds":  raw_odds,
        "quote_bound": quote_bound_ok,
        "implied_prob": devig_implied,
        "base_model_prob": base["target_candidate"].get("model_prob"),
        "base_edge": base["target_candidate"].get("edge"),
        "final_required_edge": threshold,
        "scenarios": rows,
        "robustness": robustness,
        "variance_audit": variance_audit,
        "driver_explanation": driver_explanation,
        "robustness_required_for_shadow_recommendation": True,
        "shadow_warnings": shadow_warnings,
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[robustness] Report written to {output_json}")

    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*72}")
    print("Totals Edge Robustness & NB Variance Stress Test — Phase 9.7")
    print(f"  used_for_final_prediction=False | bookmaker=1xBet")
    print(f"  {out['fixture']} ({out['league']})  market={out['market']}")
    print(f"  raw_odds={out['raw_odds']}  quote_bound={out['quote_bound']}  "
          f"implied={out['implied_prob']}  final_required_edge={out['final_required_edge']}")
    print(f"{'='*72}")
    print(f"\n{'scenario':<28} {'prob':>7} {'edge':>9} {'req':>6} {'pass':>5}  nb dc_rho")
    for r in out["scenarios"]:
        edge = r.get("edge")
        edge_s = f"{edge:+.4f}" if edge is not None else "  N/A "
        prob = r.get("model_prob")
        prob_s = f"{prob:.4f}" if prob is not None else " N/A "
        req = r.get("final_required_edge")
        req_s = f"{req:.3f}" if req is not None else " N/A"
        print(f"  {r['scenario']:<26} {prob_s:>7} {edge_s:>9} {req_s:>6} "
              f"{str(r.get('passes_threshold')):>5}  "
              f"{'Y' if r.get('nb_active') else 'n'}  {r.get('dc_rho')}")

    rb = out["robustness"]
    print(f"\n  Robustness: {rb['classification']}")
    print(f"    pass_rate={rb['pass_rate']}  min_edge={rb['min_edge']}  "
          f"median_edge={rb['median_edge']}  max_edge={rb['max_edge']}")
    print(f"    simple_poisson_edge={rb['simple_poisson_edge']}  "
          f"shrink50_edge={rb['shrink50_edge']} (passes={rb['shrink50_passes']})")
    print(f"    nb_variance_contribution={rb['nb_variance_contribution']}  "
          f"edge_depends_on_nb={rb['edge_depends_on_nb']}")
    print(f"    reason: {rb['reason']}")

    va = out["variance_audit"]
    print(f"\n  Variance audit:")
    print(f"    home: mean={va['home_mean']} var={va['home_var']}  "
          f"away: mean={va['away_mean']} var={va['away_var']}")
    print(f"    n_matches={va['n_matches']}  source={va['source']}  "
          f"venue={va['venue']}  prematch_safe={va['is_prematch_safe']}")
    print(f"    warnings: {va['warnings']}")

    de = out["driver_explanation"]
    print(f"\n  Driver: primary={de['primary_driver']}  quote_binding={de['quote_binding']}")
    print(f"    {de['note']}")
    if out["shadow_warnings"]:
        print(f"\n  Shadow warnings: {out['shadow_warnings']}")
    print(f"{'='*72}\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Totals Edge Robustness & NB Variance Stress Test (Phase 9.7)")
    ap.add_argument("--match-id", required=True, type=int)
    ap.add_argument("--market", default="UNDER_2_5", help="Totals market id (e.g. UNDER_2_5, OVER_2_5)")
    ap.add_argument("--snapshot-json", default=None)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--require-real-legacy-lambda", action="store_true")
    ap.add_argument("--trace-version", default="v2")
    ap.add_argument("--prob-engine", default="shadow_v2", help="Must be shadow_v2")
    ap.add_argument("--selector", default="shadow_v2", help="Must be shadow_v2")
    ap.add_argument("--odds-bookmaker", default="1xBet")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if args.prob_engine != "shadow_v2":
        print("Error: --prob-engine must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.selector != "shadow_v2":
        print("Error: --selector must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    trace_versions = [v.strip() for v in args.trace_version.split(",") if v.strip()]
    out = run(
        match_id=args.match_id, market=args.market,
        snapshot_json=args.snapshot_json, output_json=args.output_json,
        require_real_lambda=args.require_real_legacy_lambda,
        trace_versions=trace_versions, prob_engine=args.prob_engine, selector=args.selector,
    )
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
