"""
Case-Study Consistency Audit — Phase 20.5.

Runs the SAME match + market through every shadow/audit tool's lambda + edge
path and reports, field by field, where they agree and where they diverge. This
explains cross-phase inconsistencies (e.g. 15789 PIT edge +3.3% in Phase 16 vs
-11.96% in Phase 20) with stable root-cause codes.

Edge is always computed through the shared helper (edge_calculation) so any
remaining edge difference is attributable to lambda / prob-engine / odds, never
to an inconsistent formula. Audit-only — no DB writes, no LLM, no production
market selection, no calibration. 1xBet only.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"
_REQUIRED_EDGE = 0.05

_KNOWN_TOOLS = ("pit_lambda_comparison", "pit_safe_replay",
                "dc_nt_attribution", "shadow_selector")


def _poisson_u25(lh, la):
    if lh is None or la is None:
        return None
    t = float(lh) + float(la)
    return math.exp(-t) * (1 + t + t * t / 2)


def _raw_implied_under25(odds: dict | None):
    for row in (odds or {}).get("totals_lines") or []:
        if row.get("line") == 2.5 and row.get("implied_under") is not None:
            return row.get("implied_under")
    return ((odds or {}).get("totals") or {}).get("implied_under")


def _edge_row(model_prob, implied, prob_engine, devig_method,
              lam_h, lam_a, odds_snapshot, raw_odds, lambda_class="PIT"):
    from backend.core.prediction.edge_calculation import calculate_market_edge
    e = calculate_market_edge(model_prob, implied, _REQUIRED_EDGE)
    return {
        "raw_odds": raw_odds,
        "odds_snapshot_at": odds_snapshot,
        "devig_method": devig_method,
        "devig_implied_prob": (round(implied, 4) if implied is not None else None),
        "required_edge": _REQUIRED_EDGE,
        "required_prob_to_pass": e["required_prob_to_pass"],
        "lambda_home": round(lam_h, 4) if lam_h is not None else None,
        "lambda_away": round(lam_a, 4) if lam_a is not None else None,
        "total_lambda": (round(lam_h + lam_a, 4) if lam_h is not None and lam_a is not None else None),
        "under_2_5_prob": (round(model_prob, 4) if model_prob is not None else None),
        "edge": e["edge"],
        "passes_threshold": e["passes_threshold"],
        "decision": "PASS" if e["passes_threshold"] else "FAIL",
        "prob_engine": prob_engine,
        # PIT vs NON_PIT: tools of the same class MUST agree on lambda; a
        # cross-class difference (legacy vs PIT) is expected, not a bug.
        "lambda_class": lambda_class,
    }


# ── Per-tool extractors (PIT view of the target market) ───────────────────────

def _tool_pit_lambda_comparison(db, match, odds, market):
    from backend.core.prediction.pit_lambda_adapter import compute_production_compatible_lambda_pit
    pit = compute_production_compatible_lambda_pit(
        db, match.id, cutoff_at=getattr(match, "match_date", None), include_trace=False)
    lh, la = (pit.get("lambda_home"), pit.get("lambda_away")) if not pit.get("blocked") else (None, None)
    implied = _raw_implied_under25(odds)
    raw = next((r.get("under") for r in (odds or {}).get("totals_lines", [])
                if r.get("line") == 2.5), None)
    return _edge_row(_poisson_u25(lh, la), implied, "pure_poisson_shin_implied",
                     "shin_raw_implied_under", lh, la, (odds or {}).get("fetched_at"), raw,
                     lambda_class="PIT")


def _tool_pit_safe_replay(db, match, odds, market):
    from backend.tools.replay_pit_safe_model_core import (
        _legacy_non_pit_lambda, _production_pit_lambda, _aware)
    pit = _production_pit_lambda(db, match.id, _aware(match.match_date),
                                 use_pit_synthetic_xg=True, match=match)
    lh, la = (pit.get("lambda_home"), pit.get("lambda_away"))
    implied = _raw_implied_under25(odds)
    raw = next((r.get("under") for r in (odds or {}).get("totals_lines", [])
                if r.get("line") == 2.5), None)
    return _edge_row(_poisson_u25(lh, la), implied, "pure_poisson_shin_implied",
                     "shin_raw_implied_under", lh, la, (odds or {}).get("fetched_at"), raw,
                     lambda_class="PIT")


def _tool_dc_nt_attribution(db, match, odds, market):
    # Production-compatible (legacy, WITH DC ratings + market anchor).
    from backend.tools.materialize_shadow_prediction_snapshot import _enrich_stats_for_match
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    eh, ea = _enrich_stats_for_match(db, match)
    lh, la, _ = compute_legacy_lambda(eh, ea, match.league, market_odds=odds, include_trace=False)
    implied = _raw_implied_under25(odds)
    raw = next((r.get("under") for r in (odds or {}).get("totals_lines", [])
                if r.get("line") == 2.5), None)
    return _edge_row(_poisson_u25(lh, la), implied, "pure_poisson_shin_implied",
                     "shin_raw_implied_under", lh, la, (odds or {}).get("fetched_at"), raw,
                     lambda_class="NON_PIT")


def _tool_shadow_selector(db, match, odds, market):
    from backend.tools.materialize_shadow_prediction_snapshot import _enrich_stats_for_match
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    eh, ea = _enrich_stats_for_match(db, match)
    lh, la, _ = compute_legacy_lambda(eh, ea, match.league, market_odds=odds, include_trace=False)
    sim = simulate_match(db, match.id,
                         materialized={"legacy_lambda": {"home": lh, "away": la},
                                       "legacy_lambda_source": "x", "lambda_warnings": []},
                         trace_versions=["v2"], prob_engine="shadow_v2", selector="shadow_v2")
    sel = (sim.get("shadow_selector_v2") or {})
    cand = next((m for m in sel.get("markets", []) if m.get("market") == market), {})
    sha = (sim.get("graph_shadow_v2") or {}).get("lambda") or {}
    model_prob = cand.get("model_prob")
    implied = cand.get("devig_implied_prob") or cand.get("implied_prob") or _raw_implied_under25(odds)
    raw = cand.get("raw_odds") or next((r.get("under") for r in (odds or {}).get("totals_lines", [])
                                        if r.get("line") == 2.5), None)
    return _edge_row(model_prob, implied, "shadow_v2_nb_engine",
                     "selector_devig_shin", sha.get("home", lh), sha.get("away", la),
                     (odds or {}).get("fetched_at"), raw, lambda_class="NON_PIT")


_EXTRACTORS = {
    "pit_lambda_comparison": _tool_pit_lambda_comparison,
    "pit_safe_replay": _tool_pit_safe_replay,
    "dc_nt_attribution": _tool_dc_nt_attribution,
    "shadow_selector": _tool_shadow_selector,
}


def _consistency(rows: dict) -> dict:
    vals = list(rows.values())

    def _all_same(key, tol=None):
        seen = [v.get(key) for v in vals if v.get(key) is not None]
        if len(seen) < 2:
            return True
        if tol is not None:
            return max(seen) - min(seen) <= tol
        return all(s == seen[0] for s in seen)

    def _within_class_same(key, tol):
        """True if tools sharing a lambda_class agree on key (within tol)."""
        by_class: dict[str, list] = {}
        for v in vals:
            cls = v.get("lambda_class", "UNKNOWN")
            val = v.get(key)
            if val is not None:
                by_class.setdefault(cls, []).append(val)
        for vs in by_class.values():
            if len(vs) >= 2 and (max(vs) - min(vs) > tol):
                return False
        return True

    same_odds_snapshot = _all_same("odds_snapshot_at")
    same_raw_odds = _all_same("raw_odds", tol=1e-6)
    same_devig = _all_same("devig_implied_prob", tol=1e-4)
    same_lambda = _all_same("total_lambda", tol=1e-3)
    same_engine = _all_same("prob_engine")
    same_thresh = _all_same("required_edge", tol=1e-9)
    edge_consistent = _all_same("edge", tol=1e-3)
    # Same-class tools MUST agree on lambda (a cross-class legacy-vs-PIT
    # difference is expected, not a bug).
    within_class_lambda_consistent = _within_class_same("total_lambda", tol=1e-3)

    root_cause = []
    if not same_odds_snapshot or not same_raw_odds:
        root_cause.append("ODDS_SNAPSHOT_MISMATCH")
    if not same_devig:
        root_cause.append("DEVIG_METHOD_MISMATCH")
    # LAMBDA_MODE_MISMATCH only fires when same-class tools disagree (the real bug).
    if not within_class_lambda_consistent:
        root_cause.append("LAMBDA_MODE_MISMATCH")
    if not same_engine:
        root_cause.append("PROB_ENGINE_MISMATCH")
    if not same_thresh:
        root_cause.append("THRESHOLD_MISMATCH")
    # Formula bug: ALL tools share lambda + engine + devig yet edge differs.
    # (Cross-class lambda/engine differences legitimately move edge — not a bug.)
    if same_lambda and same_engine and same_devig and not edge_consistent:
        root_cause.append("BUG_IN_CASE_STUDY_EDGE_CALC")

    return {
        "consistency": {
            "same_odds_snapshot": same_odds_snapshot,
            "same_raw_odds": same_raw_odds,
            "same_devig_implied": same_devig,
            "same_lambda": same_lambda,
            "within_class_lambda_consistent": within_class_lambda_consistent,
            "same_prob_engine": same_engine,
            "same_selector_threshold": same_thresh,
            "edge_consistent": edge_consistent,
        },
        "root_cause": root_cause,
        "notes": ([] if within_class_lambda_consistent
                  else ["SAME_CLASS_LAMBDA_DISAGREES"])
                 + ([] if same_lambda
                    else ["EXPECTED_CROSS_CLASS_LEGACY_VS_PIT_LAMBDA_DIFFERENCE"]),
    }


def run(match_id: int, market: str = "UNDER_2_5",
        tools: list[str] | None = None, odds_bookmaker: str = "1xBet",
        output_json: str | None = None) -> dict:
    from backend.models.database import SessionLocal, Match
    from backend.services.odds_service import get_odds_summary

    tools = tools or list(_KNOWN_TOOLS)
    db = SessionLocal()
    try:
        match = db.query(Match).filter(Match.id == match_id).first()
        if match is None:
            return {"tool": "audit_case_study_consistency", "match_id": match_id,
                    "error": "MATCH_NOT_FOUND"}
        odds = get_odds_summary(match_id, db)
        rows: dict[str, dict] = {}
        for t in tools:
            fn = _EXTRACTORS.get(t)
            if fn is None:
                rows[t] = {"error": "UNKNOWN_TOOL"}
                continue
            try:
                rows[t] = fn(db, match, odds, market)
            except Exception as e:
                rows[t] = {"error": f"TOOL_FAILED: {e}"}
    finally:
        db.close()

    cons = _consistency({k: v for k, v in rows.items() if "error" not in v})

    out = {
        "tool": "audit_case_study_consistency",
        "bookmaker": odds_bookmaker,
        "match_id": match_id,
        "fixture": f"{match.home_team} vs {match.away_team}",
        "market": market,
        "per_tool": rows,
        **cons,
        "used_for_final_prediction": False,
        "production_write": False,
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[case-study-consistency] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*78}")
    print("Case-Study Consistency Audit — Phase 20.5")
    print(f"  {out.get('fixture')} (match {out['match_id']}) market={out['market']}")
    print(f"{'='*78}")
    for t, r in out["per_tool"].items():
        if "error" in r:
            print(f"\n  {t}: ERROR {r['error']}"); continue
        print(f"\n  {t}: λ=({r['lambda_home']},{r['lambda_away']}) tot={r['total_lambda']} "
              f"engine={r['prob_engine']}")
        print(f"    implied={r['devig_implied_prob']} model={r['under_2_5_prob']} "
              f"edge={r['edge']} → {r['decision']}")
    print(f"\n  consistency: {out['consistency']}")
    print(f"  root_cause: {out['root_cause']}")
    print('='*78 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Case-Study Consistency Audit (Phase 20.5)")
    ap.add_argument("--match-id", required=True, type=int)
    ap.add_argument("--market", default="UNDER_2_5")
    ap.add_argument("--tools", default=",".join(_KNOWN_TOOLS))
    ap.add_argument("--odds-bookmaker", default="1xBet")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    tools = [t.strip() for t in args.tools.split(",") if t.strip()]
    out = run(match_id=args.match_id, market=args.market, tools=tools,
              odds_bookmaker=args.odds_bookmaker, output_json=args.output_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
