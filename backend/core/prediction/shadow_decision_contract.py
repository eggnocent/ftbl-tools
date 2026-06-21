"""
LLM-Free Shadow Decision Contract — Phase 14.

A clean, deterministic, LLM-FREE decision contract for one match: production-
compatible lambda → shadow probability engine v2 → shadow market selector v2 →
thesis-grouped best shadow bet, with robustness + production-parity model-core
status + an explicit promotion gate.

This is the candidate decision path that would eventually replace the LLM in
production. For now: SHADOW-ONLY. Hard rules enforced:
  - no LLM call
  - no production market-selection call (_python_select_markets)
  - no Prediction write
  - no Match.best_bet update
  - 1xBet only
  - output always carries every blocking reason
"""
from __future__ import annotations

_CONTRACT_VERSION = "llm_free_shadow_v1"
_BOOKMAKER = "1xBet"

_BANNER = ["SHADOW_ONLY", "UNCALIBRATED", "NOT_PRODUCTION",
           "LLM_FREE_SHADOW_CANDIDATE", "WAITING_FORWARD_VALIDATION"]

# Promotion blockers (mirror report_model_production_readiness).
_PROMOTION_BLOCKERS = [
    "NO_FORWARD_SAMPLE_YET",
    "CALIBRATION_NOT_VALIDATED",
    "PIT_SAFE_FEATURES_NOT_PROVEN",
    "PRODUCTION_LLM_DECISION_PATH_NOT_REPLACED",
]

_VALID_LAMBDA_MODES = {
    "production_compatible", "shadow_v2", "goals_only", "synthetic_xg",
}


def _lambda_for_mode(enriched_h: dict, enriched_a: dict, league: str,
                     odds: dict | None, lambda_mode: str):
    """Return (lam_home, lam_away, source) for the requested mode. No fake values."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda

    if lambda_mode in ("production_compatible", "shadow_v2"):
        lh, la, _ = compute_legacy_lambda(enriched_h, enriched_a, league,
                                          market_odds=odds, include_trace=False)
        return lh, la, "compute_legacy_lambda"
    if lambda_mode == "goals_only":
        lh = enriched_h.get("avg_goals_for")
        la = enriched_a.get("avg_goals_for")
        return lh, la, "avg_goals_for"
    if lambda_mode == "synthetic_xg":
        lh = enriched_h.get("xg_home_pm") or enriched_h.get("xg_per_match")
        la = enriched_a.get("xg_away_pm") or enriched_a.get("xg_per_match")
        return lh, la, "xg_synthetic"
    return None, None, "UNKNOWN_MODE"


def build_llm_free_shadow_decision(
    match_id: int,
    lambda_mode: str = "production_compatible",
    prob_engine: str = "shadow_v2",
    selector: str = "shadow_v2",
    bookmaker: str = "1xBet",
    use_pit_lambda: bool = False,
    db=None,
) -> dict:
    """Build the LLM-free shadow decision contract for one match.

    Returns a JSON-serializable dict. Never raises on missing odds — emits a
    NOT_EXECUTABLE best_shadow_bet instead. With use_pit_lambda=True the lambda
    comes from the PIT-safe adapter; a blocked PIT lambda yields no candidate.
    """
    if prob_engine != "shadow_v2":
        raise ValueError(f"contract requires prob_engine=shadow_v2, got {prob_engine!r}")
    if selector != "shadow_v2":
        raise ValueError(f"contract requires selector=shadow_v2, got {selector!r}")
    if bookmaker != "1xBet":
        raise ValueError(f"contract is 1xBet only, got {bookmaker!r}")
    if lambda_mode not in _VALID_LAMBDA_MODES:
        raise ValueError(f"unknown lambda_mode {lambda_mode!r}")

    from backend.models.database import SessionLocal, Match
    from backend.tools.materialize_shadow_prediction_snapshot import _enrich_stats_for_match
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    from backend.tools.build_shadow_watchlist import _candidate_row, _parity_for
    from backend.core.prediction.shadow_market_selector_v2 import _shadow_tier
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    from backend.services.odds_service import get_odds_summary

    _owns_db = db is None
    if _owns_db:
        db = SessionLocal()

    def _shell(reason: str, extra: dict | None = None) -> dict:
        out = {
            "decision_contract": _CONTRACT_VERSION,
            "match_id": match_id,
            "used_for_final_prediction": False,
            "production_allowed": False,
            "uses_llm": False,
            "lambda_mode": lambda_mode,
            "prob_engine": prob_engine,
            "selector": selector,
            "bookmaker": _BOOKMAKER,
            "best_shadow_bet": {},
            "thesis_group": {},
            "robustness": {},
            "model_core_status": {},
            "warning_banner": list(_BANNER),
            "promotion_gate": {"eligible": False, "reason": reason,
                               "blocking_flags": list(_PROMOTION_BLOCKERS)},
        }
        if extra:
            out.update(extra)
        return out

    try:
        match = db.query(Match).filter(Match.id == match_id).first()
        if match is None:
            return _shell("MATCH_NOT_FOUND")

        league = match.league
        enriched_h, enriched_a = _enrich_stats_for_match(db, match)
        odds = get_odds_summary(match_id, db)

        # PIT-safe variance availability (informs the feature contract fallback).
        pit_meta = None
        if use_pit_lambda:
            from backend.core.prediction.pit_lambda_adapter import (
                compute_production_compatible_lambda_pit)
            pit_meta = compute_production_compatible_lambda_pit(
                db, match_id, cutoff_at=getattr(match, "match_date", None),
                include_trace=False)
            if pit_meta.get("blocked"):
                return _shell("PIT_LAMBDA_BLOCKED",
                              {"lambda_mode": "production_compatible_pit",
                               "best_shadow_bet": {"status": "NOT_EXECUTABLE",
                                                   "reason": pit_meta.get("reason")}})
            lam_h, lam_a = pit_meta["lambda_home"], pit_meta["lambda_away"]
            lam_src = "production_compatible_pit"
        else:
            lam_h, lam_a, lam_src = _lambda_for_mode(
                enriched_h, enriched_a, league, odds, lambda_mode)
            if lam_h is None or lam_a is None:
                return _shell("LAMBDA_NOT_AVAILABLE",
                              {"lambda_source": lam_src,
                               "best_shadow_bet": {"status": "NOT_EXECUTABLE",
                                                   "reason": "LAMBDA_NOT_AVAILABLE"}})

        materialized = {"legacy_lambda": {"home": lam_h, "away": lam_a},
                        "legacy_lambda_source": lam_src, "lambda_warnings": []}
        sim = simulate_match(db, match_id, materialized=materialized,
                             trace_versions=["v2"], prob_engine="shadow_v2", selector="shadow_v2")
        if "error" in sim:
            return _shell("SIMULATE_FAILED", {"error": sim["error"]})

        fixture = sim.get("fixture") or f"{match.home_team} vs {match.away_team}"
        sel = sim.get("shadow_selector_v2") or {}
        rel_tier = (sel.get("metadata") or {}).get("reliability_tier", "medium")
        markets = sel.get("markets") or []

        if not odds:
            return _shell("NO_FORWARD_SAMPLE_YET",
                          {"fixture": fixture,
                           "best_shadow_bet": {"status": "NOT_EXECUTABLE",
                                               "reason": "NO_1XBET_ODDS"}})

        eligible = [m for m in markets if m.get("eligible")]
        if not eligible:
            return _shell("NO_FORWARD_SAMPLE_YET",
                          {"fixture": fixture,
                           "best_shadow_bet": {"status": "NO_EDGE",
                                               "reason": "NO_ELIGIBLE_SHADOW_CANDIDATE"}})

        # Build candidate rows (no robustness audit here — keep contract fast),
        # group by thesis, elect the primary of the best-scoring group.
        cand_rows = []
        for cand in eligible:
            cand = dict(cand)
            cand["reliability_tier"] = rel_tier
            robustness = {"available": False, "reason": "ROBUSTNESS_AUDIT_NOT_RUN"}
            tier = _shadow_tier(cand, robustness)
            cand_rows.append(_candidate_row(match_id, fixture, league, cand, robustness, tier))

        grouped = group_shadow_candidates_by_thesis(cand_rows)
        # Best group = highest primary score
        best_group = max(
            grouped["thesis_groups"],
            key=lambda g: (g["primary_candidate"].get("score") or 0.0),
        )
        best = best_group["primary_candidate"]

        # Model-core parity / source-sensitivity for the elected best bet.
        parity = _parity_for(match_id, best.get("market")) or {}

        # PIT feature contract (Phase 15/16): are the decision's features point-in-time safe?
        from backend.core.prediction.pit_feature_contract import build_pit_feature_contract
        if use_pit_lambda and pit_meta and not pit_meta.get("blocked"):
            cutoff_iso = (pit_meta.get("feature_cutoffs") or {}).get("team_stats")
            var_avail = (pit_meta.get("variance_home", {}).get("available")
                         and pit_meta.get("variance_away", {}).get("available"))
            feature_snapshot = {
                "odds_snapshot_at": odds.get("fetched_at"),
                "team_stats_cutoff": cutoff_iso,
                "variance_cutoff": cutoff_iso,
                "variance_available": bool(var_avail),
                "synthetic_xg_status": pit_meta.get("synthetic_xg_status", "SAFE_UNAVAILABLE"),
                "lambda_pit_safe": True,
                "dc_rho_config_version": "dc_rho.json",
            }
        else:
            feature_snapshot = {
                "odds_snapshot_at": odds.get("fetched_at"),
                "team_stats_cutoff": None,       # season aggregate, no per-match cutoff
                "variance_cutoff": None,         # variance is a season aggregate
                "dc_rho_config_version": "dc_rho.json",  # versioned, leak-free fit
            }
        pit = build_pit_feature_contract(
            match_id, kickoff_at=getattr(match, "match_date", None),
            feature_snapshot=feature_snapshot)
        pit_blocked = pit["overall_status"] == "BLOCKED"

        gate_reason = "PIT_SAFE_FEATURES_NOT_PROVEN" if pit_blocked else "NO_FORWARD_SAMPLE_YET"
        promotion_gate = {
            "eligible": False,
            "reason": gate_reason,
            "blocking_flags": list(_PROMOTION_BLOCKERS),
        }
        if parity.get("source_sensitivity") == "LAMBDA_SOURCE_SENSITIVE":
            promotion_gate["blocking_flags"].append("EDGE_DEPENDS_ON_OPPONENT_ADJUSTED_LAMBDA")

        return {
            "decision_contract": _CONTRACT_VERSION,
            "match_id": match_id,
            "fixture": fixture,
            "league": league,
            "used_for_final_prediction": False,
            "production_allowed": False,
            "uses_llm": False,
            "lambda_mode": lambda_mode,
            "lambda_source": lam_src,
            "prob_engine": prob_engine,
            "selector": selector,
            "bookmaker": _BOOKMAKER,
            "best_shadow_bet": {
                "market": best.get("market"),
                "side": best.get("side"),
                "line": best.get("line"),
                "raw_odds": best.get("raw_odds"),
                "model_prob": best.get("model_prob"),
                "edge": best.get("edge"),
                "tier": best.get("tier"),
                "quote_bound": best.get("quote_bound", False),
                "decision_contract": _CONTRACT_VERSION,
                "uses_llm": False,
                "production_allowed": False,
                "production_blocker": gate_reason,
            },
            "thesis_group": {
                "thesis_id": best_group.get("thesis_id"),
                "candidate_count": best_group.get("candidate_count"),
                "correlated": best_group.get("correlated"),
                "secondary_markets": [s.get("market") for s in best_group.get("secondary_candidates", [])],
            },
            "robustness": {"available": False, "reason": "ROBUSTNESS_AUDIT_NOT_RUN_IN_CONTRACT"},
            "model_core_status": {
                "model_core_status": parity.get("model_core_status"),
                "source_sensitivity": parity.get("source_sensitivity"),
                "production_candidate_allowed": parity.get("production_candidate_allowed", False),
            },
            "pit_feature_contract": {
                "overall_status": pit["overall_status"],
                "critical_features_pit_safe": pit["critical_features_pit_safe"],
                "blocking_reasons": pit["blocking_reasons"],
            },
            "warning_banner": list(_BANNER),
            "promotion_gate": promotion_gate,
        }
    finally:
        if _owns_db:
            db.close()
