"""
Phase 4 — Shadow market simulation.

Compares legacy model probabilities vs graph shadow model probabilities,
both against 1xBet implied odds.

Usage:
    venv/bin/python -m backend.tools.simulate_graph_shadow_markets \\
        --match-ids 15796,15789,15786,15787 \\
        --snapshot-json /tmp/shadow_prediction_snapshots.json \\
        --output-json /tmp/graph_shadow_market_sim.json

All probabilities from simple_poisson_v1. NOT for market selection.
Bookmaker: 1xBet only. No sharp/consensus wording.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_ENGINE_V1 = "simple_poisson_v1"
_ENGINE_V2 = "shadow_probability_engine_v2"
_ENGINE = _ENGINE_V1  # default / backward-compat label
_BOOKMAKER = "1xBet"
_VALID_PROB_ENGINES = frozenset({"simple_poisson_v1", "shadow_v2"})


# Thin wrappers for testability (same pattern as evaluate_graph_shadow_lambda.py)
def get_odds_summary(match_id: int, db):
    from backend.services.odds_service import get_odds_summary as _gos
    return _gos(match_id, db)


def build_prediction_features(db, match_id: int, mode: str = "snapshot") -> dict:
    from backend.core.prediction.feature_builder import build_prediction_features as _bpf
    return _bpf(db, match_id, mode=mode)


def build_lambda_trace(**kwargs) -> dict:
    from backend.core.prediction.lambda_trace import build_lambda_trace as _blt
    return _blt(**kwargs)


def build_lambda_trace_v2_fn(match, legacy_lambda, feature_snapshot, graph_data,
                              odds_data=None, include_trace=True) -> dict:
    """Module-level wrapper — allows patching in tests."""
    from backend.core.prediction.lambda_trace_v2 import build_lambda_trace_v2 as _blt2
    return _blt2(match=match, legacy_lambda=legacy_lambda,
                 feature_snapshot=feature_snapshot, graph_data=graph_data,
                 odds_data=odds_data, include_trace=include_trace)


def _enrich_stats_for_match_v2(db, match) -> dict:
    """Get real TeamStats from DB for v2 feature_snapshot. Falls back to empty on error."""
    try:
        from backend.tools.materialize_shadow_prediction_snapshot import _enrich_stats_for_match
        result = _enrich_stats_for_match(db, match)
        if isinstance(result, tuple) and len(result) == 2:
            hs, as_ = result
            if isinstance(hs, dict) and isinstance(as_, dict):
                return {"home_stats": hs, "away_stats": as_}
    except Exception as e:
        logger.debug(f"_enrich_stats_for_match_v2 fallback: {e}")
    return {"home_stats": {}, "away_stats": {}}


_VALID_TRACE_VERSIONS = frozenset({"v1", "v2"})


def _validate_trace_versions(versions: list[str]) -> None:
    invalid = [v for v in versions if v not in _VALID_TRACE_VERSIONS]
    if invalid:
        raise ValueError(
            f"Invalid trace version(s): {invalid}. "
            f"Valid options: {sorted(_VALID_TRACE_VERSIONS)}"
        )


def _implied_1x2(odds_summary: dict | None) -> dict:
    """Extract 1xBet de-vig implied 1x2 probabilities from odds summary."""
    if not odds_summary:
        return {}
    h2h = odds_summary.get("h2h") or {}
    return {
        "home": h2h.get("implied_home"),
        "draw": h2h.get("implied_draw"),
        "away": h2h.get("implied_away"),
        "vig_pct": h2h.get("vig_pct"),
        "available": (h2h.get("implied_home") is not None),
    }


def _implied_ou(odds_summary: dict | None, line: float = 2.5) -> dict:
    """Extract implied over/under probability at given line from odds ladder."""
    if not odds_summary:
        return {"available": False}
    totals_lines = odds_summary.get("totals_lines") or []
    for row in totals_lines:
        if row.get("line") == line:
            return {
                "line": line,
                "implied_over": row.get("implied_over"),
                "implied_under": row.get("implied_under"),
                "available": (row.get("implied_over") is not None),
            }
    # Fallback main totals line
    totals = odds_summary.get("totals") or {}
    return {
        "line": line,
        "implied_over": totals.get("implied_over"),
        "implied_under": totals.get("implied_under"),
        "available": (totals.get("implied_over") is not None),
        "note": "main_totals_line_fallback",
    }


def _implied_btts(odds_summary: dict | None) -> dict:
    btts = (odds_summary or {}).get("btts") or {}
    return {
        "implied_yes": btts.get("implied_yes"),
        "implied_no": btts.get("implied_no"),
        "available": (btts.get("implied_yes") is not None),
    }


def _edge(model_prob: float | None, implied_prob: float | None) -> float | None:
    """Edge = model probability − implied probability."""
    if model_prob is None or implied_prob is None:
        return None
    return round(model_prob - implied_prob, 4)


def _decision_delta(legacy_mkts: dict, shadow_mkts: dict,
                    implied: dict) -> dict:
    """Check if shadow probabilities would change value flag vs 1xBet."""
    impl_home = implied.get("home")
    out = {
        "changed_best_side_1x2": False,
        "changed_value_flag": False,
        "reason": None,
    }
    if impl_home is None:
        return out

    def _winner(mkts):
        probs = mkts.get("1x2", {})
        return max(probs, key=lambda k: probs.get(k, 0), default=None)

    leg_winner = _winner(legacy_mkts)
    sha_winner = _winner(shadow_mkts)
    if leg_winner != sha_winner:
        out["changed_best_side_1x2"] = True
        out["reason"] = f"legacy={leg_winner} vs shadow={sha_winner}"

    # Value flag change: edge crosses 0 (positive vs negative)
    leg_prob = (legacy_mkts.get("1x2") or {}).get("home_win")
    sha_prob = (shadow_mkts.get("1x2") or {}).get("home_win")
    leg_edge = _edge(leg_prob, impl_home)
    sha_edge = _edge(sha_prob, impl_home)
    if (leg_edge is not None and sha_edge is not None
            and (leg_edge > 0) != (sha_edge > 0)):
        out["changed_value_flag"] = True
        if out["reason"] is None:
            out["reason"] = f"edge sign flip: legacy={leg_edge:+.3f} shadow={sha_edge:+.3f}"

    return out


def _build_v2_probs_for_simulate(lam_h: float, lam_a: float,
                                  match_context: dict, enriched: dict) -> dict:
    """Call shadow_probability_engine_v2. Returns engine v2 result dict."""
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2
    home_stats = enriched.get("home_stats") or {}
    away_stats = enriched.get("away_stats") or {}
    var_h   = home_stats.get("var_goals_overall") or home_stats.get("var_goals_home")
    var_a   = away_stats.get("var_goals_overall") or away_stats.get("var_goals_away")
    mp_h    = home_stats.get("matches_played")
    mp_a    = away_stats.get("matches_played")
    n_min   = min(mp_h, mp_a) if (mp_h and mp_a) else (mp_h or mp_a)
    return build_shadow_probabilities_v2(
        lambda_home=lam_h,
        lambda_away=lam_a,
        match_context=match_context,
        variance_context={"var_home": var_h, "var_away": var_a, "n_matches": n_min},
    )


_VALID_SELECTORS = frozenset({"none", "shadow_v2"})


def _get_legacy_best_bet(db, match_id: int) -> dict | None:
    """Read stored production best_bet from DB (read-only, no writes)."""
    try:
        from backend.models.database import Prediction
        preds = db.query(Prediction).filter(Prediction.match_id == match_id).all()
        for p in preds:
            if p.best_bet:
                import json as _json
                bb = p.best_bet
                if isinstance(bb, str):
                    bb = _json.loads(bb)
                return bb
    except Exception as e:
        logger.debug(f"_get_legacy_best_bet({match_id}): {e}")
    return None


def simulate_match(db, match_id: int, materialized: dict | None = None,
                   trace_versions: list[str] | None = None,
                   prob_engine: str = "simple_poisson_v1",
                   selector: str = "none") -> dict:
    """Simulate shadow market comparison for one match.

    trace_versions: ["v1"] (default), ["v2"], or ["v1", "v2"] for both.
    prob_engine: "simple_poisson_v1" (default) or "shadow_v2".
    selector: "none" (default) or "shadow_v2" (shadow market selector v2).
    """
    from backend.models.database import Match

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {"match_id": match_id, "error": "match_not_found",
                "used_for_final_prediction": False, "not_used_for_market_selection": True}

    try:
        # Real legacy λ from materialized snapshot or placeholder
        lam_source = "placeholder_1_3"
        lam_h, lam_a = 1.3, 1.3
        lam_warnings: list[str] = []
        if materialized:
            ll = materialized.get("legacy_lambda", {})
            if ll.get("home") is not None and ll.get("away") is not None:
                lam_h = float(ll["home"])
                lam_a = float(ll["away"])
                lam_source = materialized.get("legacy_lambda_source", "materialized_snapshot")
                lam_warnings = materialized.get("lambda_warnings", [])
        if lam_source == "placeholder_1_3":
            lam_warnings.append("LAMBDA_PLACEHOLDER_1_3")

        versions = trace_versions or ["v1"]

        # Graph features (common for all versions)
        gf = build_prediction_features(db, match_id, mode="snapshot")

        # Odds (read-only, 1xBet) — fetched early so v2 odds sanity can use them
        odds = get_odds_summary(match_id, db)
        impl_1x2  = _implied_1x2(odds)
        impl_ou   = _implied_ou(odds, line=2.5)
        impl_btts = _implied_btts(odds)

        # ── v1 trace ──────────────────────────────────────────────────────────
        trace_v1 = shadow_h_v1 = shadow_a_v1 = None
        if "v1" in versions:
            trace_v1 = build_lambda_trace(
                match_id=match_id,
                legacy_lambda_home=lam_h,
                legacy_lambda_away=lam_a,
                graph_features=gf,
                mode="shadow",
                include_shadow_probabilities=False,
            )
            shadow_h_v1 = trace_v1["graph_shadow"]["lambda_home"]
            shadow_a_v1 = trace_v1["graph_shadow"]["lambda_away"]

        # ── v2 trace ──────────────────────────────────────────────────────────
        trace_v2 = shadow_h_v2 = shadow_a_v2 = None
        if "v2" in versions:
            # Use real TeamStats from DB (gf["team_strength"] is all-null for NT/WC)
            fs = _enrich_stats_for_match_v2(db, match)
            # Pass 1xBet implied to v2 odds sanity
            odds_data_v2 = None
            if impl_1x2.get("available"):
                odds_data_v2 = {
                    "implied_home": impl_1x2.get("home"),
                    "implied_draw": impl_1x2.get("draw"),
                    "implied_away": impl_1x2.get("away"),
                    "bookmaker": _BOOKMAKER,
                }
            trace_v2 = build_lambda_trace_v2_fn(
                match=match,
                legacy_lambda={"home": lam_h, "away": lam_a},
                feature_snapshot=fs,
                graph_data=gf,
                odds_data=odds_data_v2,
                include_trace=True,
            )
            shadow_h_v2 = trace_v2["shadow_lambda"]["home"]
            shadow_a_v2 = trace_v2["shadow_lambda"]["away"]

        # Primary shadow for market comparison: prefer v2 when run alone; else v1
        pri_trace = trace_v2 if ("v2" in versions and "v1" not in versions) else trace_v1
        if pri_trace is None:
            pri_trace = trace_v2 or trace_v1
        shadow_h = (shadow_h_v2 if pri_trace is trace_v2 else shadow_h_v1) or lam_h
        shadow_a = (shadow_a_v2 if pri_trace is trace_v2 else shadow_a_v1) or lam_a

        # Market probabilities
        from backend.core.prediction.shadow_market_probs import (
            compute_full_shadow_markets, market_delta,
        )

        _use_v2_engine = prob_engine == "shadow_v2"
        _match_context = {
            "is_nt":   bool(gf.get("match", {}).get("is_national_team_match")),
            "is_cup":  False,
            "league":  match.league,
        }
        # Enriched stats needed for NB variance when using v2 engine
        _enriched_fs = _enrich_stats_for_match_v2(db, match) if _use_v2_engine else {}

        if _use_v2_engine:
            # shadow_probability_engine_v2: NB/Poisson blend + DC (production math, shadow-only)
            _leg_v2 = _build_v2_probs_for_simulate(lam_h, lam_a, _match_context, _enriched_fs)
            _sha_v2 = _build_v2_probs_for_simulate(shadow_h, shadow_a, _match_context, _enriched_fs)
            # Adapt to v1-compatible market dict for downstream _market_row
            def _v2_to_v1(v2r):
                m = v2r["markets"]
                tot = m.get("totals", {})
                return {
                    "engine": _ENGINE_V2,
                    "not_used_for_market_selection": True,
                    "1x2": {
                        "home_win": m["1x2"]["home"],
                        "draw":     m["1x2"]["draw"],
                        "away_win": m["1x2"]["away"],
                    },
                    "totals": {
                        "over_2_5": tot.get("over_2_5"),
                        "under_2_5": tot.get("under_2_5"),
                    },
                    "btts": {"yes": m["btts"]["yes"], "no": m["btts"]["no"]},
                    "ah_proxy": m.get("ah_proxy", {}),
                    "_v2_metadata": v2r.get("metadata", {}),
                    "_v2_warnings": v2r.get("warnings", []),
                }
            legacy_mkts = _v2_to_v1(_leg_v2)
            shadow_mkts = _v2_to_v1(_sha_v2)
            prob_engine_detail = {
                "engine": _ENGINE_V2,
                "legacy_lambda": _leg_v2,
                "shadow_lambda": _sha_v2,
            }
        else:
            legacy_mkts = compute_full_shadow_markets(lam_h, lam_a)
            shadow_mkts = compute_full_shadow_markets(shadow_h, shadow_a)
            prob_engine_detail = {"engine": _ENGINE_V1}

        mkt_delta_out = market_delta(legacy_mkts, shadow_mkts)

        # v1 and v2 λ market probs side-by-side (always simple_poisson for lambda trace compare)
        mkts_v1 = compute_full_shadow_markets(shadow_h_v1, shadow_a_v1) if shadow_h_v1 else None
        mkts_v2 = compute_full_shadow_markets(shadow_h_v2, shadow_a_v2) if shadow_h_v2 else None

        # Implied values
        impl_home = impl_1x2.get("home")
        impl_over = impl_ou.get("implied_over")
        impl_btts_yes = impl_btts.get("implied_yes")

        def _market_row(leg_p, sha_p, impl_p, delta_key):
            return {
                "legacy":     {"prob": leg_p, "implied": impl_p,
                               "edge": _edge(leg_p, impl_p)},
                "shadow":     {"prob": sha_p, "implied": impl_p,
                               "edge": _edge(sha_p, impl_p)},
                "prob_delta": mkt_delta_out.get(delta_key),
            }

        markets = {
            "1x2_home": _market_row(
                legacy_mkts["1x2"]["home_win"], shadow_mkts["1x2"]["home_win"],
                impl_home, "1x2.home_win"),
            "1x2_draw": _market_row(
                legacy_mkts["1x2"]["draw"], shadow_mkts["1x2"]["draw"],
                impl_1x2.get("draw"), "1x2.draw"),
            "1x2_away": _market_row(
                legacy_mkts["1x2"]["away_win"], shadow_mkts["1x2"]["away_win"],
                impl_1x2.get("away"), "1x2.away_win"),
            "over_2_5": _market_row(
                legacy_mkts["totals"]["over_2_5"], shadow_mkts["totals"]["over_2_5"],
                impl_over, "totals.over_2_5"),
            "btts_yes": _market_row(
                legacy_mkts["btts"]["yes"], shadow_mkts["btts"]["yes"],
                impl_btts_yes, "btts.yes"),
        }

        # v1 vs v2 side-by-side
        v1_v2_compare: dict = {}
        if mkts_v1 and mkts_v2:
            for mk in ["home_win", "draw", "away_win"]:
                v1_v2_compare[f"1x2_{mk}"] = {
                    "v1": round(mkts_v1["1x2"][mk], 4),
                    "v2": round(mkts_v2["1x2"][mk], 4),
                    "delta_v2_minus_v1": round(mkts_v2["1x2"][mk] - mkts_v1["1x2"][mk], 4),
                }

        # Decision delta: does shadow change value flag or best side?
        decision = _decision_delta(legacy_mkts, shadow_mkts, impl_1x2)

        # Top contributors
        def _top_comp_name(trace: dict | None, adj_key: str = "home_adjustment_pct"):
            if not trace:
                return None
            comps = trace.get("components", [])
            ec = [c for c in comps if c.get("enabled") and not c.get("ablation_skipped")]
            if not ec:
                return None
            top = max(ec, key=lambda c: abs(c.get(adj_key, 0.0) or c.get("home_adj_pct", 0.0)))
            return top.get("name") or top.get("component")

        # v2 component detail
        v2_component_detail: dict = {}
        if trace_v2:
            for comp in trace_v2.get("components", []):
                cname = comp.get("component", "")
                v2_component_detail[cname] = {
                    "enabled":      comp.get("enabled"),
                    "input_mode":   comp.get("input_mode"),
                    "reliability":  comp.get("reliability"),
                    "home_apps":    comp.get("home_apps"),
                    "away_apps":    comp.get("away_apps"),
                    "cap_pct":      comp.get("cap_pct"),
                    "home_adj_pct": comp.get("home_adj_pct"),
                    "away_adj_pct": comp.get("away_adj_pct"),
                    "adjustment_pct": comp.get("adjustment_pct"),
                    "reason":       comp.get("reason"),
                    "warnings":     comp.get("warnings"),
                }

        # Guardrail checks
        v2_hard_cap_applied = (trace_v2 or {}).get("cap_summary", {}).get("hard_cap_applied", False)
        v2_delta_home = (
            round((shadow_h_v2 - lam_h) / lam_h * 100, 3)
            if shadow_h_v2 and lam_h else None
        )
        v2_odds_sanity_warns = (
            v2_component_detail.get("odds_sanity_1xbet_v2", {}).get("warnings", [])
            if trace_v2 else []
        )
        v2_odds_sanity_adj = (
            v2_component_detail.get("odds_sanity_1xbet_v2", {}).get("home_adj_pct", None)
        )
        guardrails = {
            "v2_hard_cap_applied":         v2_hard_cap_applied,
            "v2_delta_pct_home":           v2_delta_home,
            "v2_delta_exceeds_15pct":      (abs(v2_delta_home) > 15.0 if v2_delta_home else False),
            "v2_odds_sanity_adj_nonzero":  bool(v2_odds_sanity_adj and v2_odds_sanity_adj != 0.0),
            "v2_odds_sanity_warnings":     v2_odds_sanity_warns,
            "used_for_final_prediction":   False,
            "production_prediction_changed": False,
            "market_selection_changed":    False,
        }

        # ── Shadow market selector v2 (if requested) ─────────────────────────
        shadow_selector_result: dict | None = None
        shadow_selector_comparison: dict | None = None
        if selector == "shadow_v2" and _use_v2_engine:
            from backend.core.prediction.shadow_market_selector_v2 import (
                select_shadow_markets_v2, compare_shadow_vs_legacy,
            )
            # Use shadow lambda probs for selection
            _sha_probs = _sha_v2 if _use_v2_engine else None
            # Reliability context from v2 components
            _team_tier = "HIGH"
            if trace_v2:
                ts_comp = v2_component_detail.get("team_strength_v2", {})
                rel = ts_comp.get("reliability") or "MEDIUM"
                if rel in ("LOW", "NOT_AVAILABLE"):
                    _team_tier = "LOW"
                elif rel in ("HIGH",):
                    _team_tier = "HIGH"
                else:
                    _team_tier = "MEDIUM"
            _var_warns = (shadow_mkts.get("_v2_warnings") or []) if _use_v2_engine else []
            _rel_ctx = {
                "team_stats_tier": _team_tier,
                "player_coverage": 0.0,
                "variance_warnings": _var_warns,
            }
            if _sha_probs:
                shadow_selector_result = select_shadow_markets_v2(
                    shadow_probs=_sha_probs,
                    odds_summary=odds,
                    match_context=_match_context,
                    reliability_context=_rel_ctx,
                )
            # Compare to stored legacy best_bet (read-only)
            legacy_bb = _get_legacy_best_bet(db, match_id)
            if shadow_selector_result is not None:
                shadow_selector_comparison = compare_shadow_vs_legacy(
                    shadow_selector_result, legacy_bb
                )
        elif selector == "shadow_v2" and not _use_v2_engine:
            logger.warning(f"[simulate] match {match_id}: --selector shadow_v2 requires --prob-engine shadow_v2")

        _active_engine = _ENGINE_V2 if _use_v2_engine else _ENGINE_V1
        return {
            "match_id": match_id,
            "fixture": f"{match.home_team} vs {match.away_team}",
            "league": match.league,
            "bookmaker": _BOOKMAKER,
            "odds_available": bool(odds),
            "engine": _active_engine,
            "prob_engine": _active_engine,
            "prob_engine_detail": prob_engine_detail,
            "used_for_final_prediction": False,
            "not_used_for_market_selection": True,
            "lambda_source": lam_source,
            "lambda_warnings": lam_warnings,
            "trace_versions_run": versions,
            "legacy": {
                "lambda": {"home": lam_h, "away": lam_a},
            },
            "graph_shadow_v1": {
                "lambda": {"home": shadow_h_v1, "away": shadow_a_v1},
                "delta_home_pct": round(trace_v1["delta"]["home_pct"] * 100, 3) if trace_v1 else None,
                "delta_away_pct": round(trace_v1["delta"]["away_pct"] * 100, 3) if trace_v1 else None,
                "top_contributor": _top_comp_name(trace_v1, "home_adjustment_pct"),
            } if trace_v1 else None,
            "graph_shadow_v2": {
                "lambda": {"home": shadow_h_v2, "away": shadow_a_v2},
                "delta_home_pct": v2_delta_home,
                "delta_away_pct": round((shadow_a_v2 - lam_a) / lam_a * 100, 3)
                                  if shadow_a_v2 and lam_a else None,
                "top_contributor": _top_comp_name(trace_v2, "home_adj_pct"),
                "hard_cap_applied": v2_hard_cap_applied,
                "cap_summary": (trace_v2 or {}).get("cap_summary"),
            } if trace_v2 else None,
            "markets": markets,
            "v1_v2_prob_compare": v1_v2_compare,
            "v2_component_detail": v2_component_detail,
            "guardrails": guardrails,
            "decision_delta": decision,
            "implied_odds_summary": {
                "1x2": impl_1x2,
                "over_2_5": impl_ou,
                "btts": impl_btts,
                "bookmaker": _BOOKMAKER,
                "fetched_at": (odds or {}).get("fetched_at"),
            },
            "shadow_selector_v2": shadow_selector_result,
            "shadow_selector_comparison": shadow_selector_comparison,
        }

    except Exception as e:
        logger.error(f"✗ match {match_id} failed: {e}", exc_info=True)
        return {
            "match_id": match_id,
            "error": str(e),
            "used_for_final_prediction": False,
            "not_used_for_market_selection": True,
        }


def _resolve_ready_match_ids(db) -> list[int]:
    """Return match IDs that are scheduled + have 1xBet odds available."""
    from backend.models.database import Match, MatchOdds
    from sqlalchemy import exists

    rows = (db.query(Match.id)
              .filter(Match.status == "scheduled")
              .filter(exists().where(MatchOdds.match_id == Match.id))
              .order_by(Match.match_date)
              .all())
    return [r[0] for r in rows]


def run(match_ids: list[int], snapshot_json: str | None = None,
        output_json: str | None = None,
        require_real_lambda: bool = False,
        trace_versions: list[str] | None = None,
        prob_engine: str = "simple_poisson_v1",
        selector: str = "none") -> dict:
    versions = trace_versions or ["v1"]
    _validate_trace_versions(versions)

    from backend.models.database import SessionLocal

    # Load materialized snapshots if provided
    materialized_index: dict[int, dict] = {}
    if snapshot_json:
        with open(snapshot_json) as f:
            snap_data = json.load(f)
        for r in snap_data.get("results", []):
            mid = r.get("match_id")
            if mid is not None:
                materialized_index[int(mid)] = r

    db = SessionLocal()
    results = []
    errors = 0
    skip_no_real_lambda = 0
    try:
        for mid in match_ids:
            mat = materialized_index.get(int(mid))
            if require_real_lambda:
                ll = (mat or {}).get("legacy_lambda", {})
                if ll.get("home") is None or ll.get("away") is None:
                    logger.warning(f"  SKIP {mid}: real legacy λ not available (--require-real-legacy-lambda)")
                    skip_no_real_lambda += 1
                    results.append({"match_id": mid,
                                    "skipped": True,
                                    "reason": "real_lambda_not_available",
                                    "used_for_final_prediction": False,
                                    "not_used_for_market_selection": True})
                    continue
            r = simulate_match(db, mid, materialized=mat, trace_versions=versions,
                               prob_engine=prob_engine, selector=selector)
            results.append(r)
            if "error" in r:
                errors += 1
                logger.error(f"  ✗ {mid}: {r['error']}")
            else:
                lam_warn = "⚠" if r.get("lambda_warnings") else "✓"
                delta_h = r.get("lambda_delta_pct", {}).get("home", 0)
                logger.info(f"  {lam_warn} {r['fixture']}: λ_delta_home={delta_h:+.2f}%  "
                            f"odds={'✓' if r['odds_available'] else '✗'}")
    finally:
        db.close()

    # Summary stats across successful results
    good_results = [r for r in results if "error" not in r and not r.get("skipped")]
    with_real_lambda = sum(1 for r in good_results
                           if r.get("lambda_source") not in ("placeholder_1_3", None))
    with_odds = sum(1 for r in good_results if r.get("odds_available"))
    decision_delta_count = sum(
        1 for r in good_results
        if r.get("decision_delta", {}).get("changed_best_side_1x2") or
           r.get("decision_delta", {}).get("changed_value_flag")
    )
    value_flag_delta = sum(1 for r in good_results
                           if r.get("decision_delta", {}).get("changed_value_flag"))
    lambda_deltas_home = [abs(r.get("lambda_delta_pct", {}).get("home", 0))
                          for r in good_results]
    prob_deltas = [abs(r.get("markets", {}).get("1x2_home", {})
                       .get("prob_delta") or 0)
                   for r in good_results]

    # v2 aggregate guardrails
    v2_deltas = [
        abs(r.get("graph_shadow_v2", {}).get("delta_home_pct") or 0)
        for r in good_results if r.get("graph_shadow_v2")
    ]
    v2_summary = {
        "max_abs_lambda_delta_v2":         max(v2_deltas) if v2_deltas else None,
        "avg_abs_lambda_delta_v2":         round(sum(v2_deltas) / len(v2_deltas), 3)
                                           if v2_deltas else None,
        "matches_with_hard_cap_applied":   sum(
            1 for r in good_results
            if (r.get("graph_shadow_v2") or {}).get("hard_cap_applied")
        ),
        "matches_with_odds_warning":       sum(
            1 for r in good_results
            if (r.get("guardrails") or {}).get("v2_odds_sanity_warnings")
        ),
        "matches_delta_exceeds_15pct":     sum(
            1 for r in good_results
            if (r.get("guardrails") or {}).get("v2_delta_exceeds_15pct")
        ),
        "matches_with_low_reliability_team_strength": sum(
            1 for r in good_results
            if (r.get("v2_component_detail", {}).get("team_strength_v2", {})
                .get("reliability") in ("LOW", "NOT_AVAILABLE"))
        ),
        "any_odds_sanity_adj_nonzero":     any(
            (r.get("guardrails") or {}).get("v2_odds_sanity_adj_nonzero")
            for r in good_results
        ),
    }

    # Shadow selector summary
    shadow_bet_count = sum(
        1 for r in good_results
        if (r.get("shadow_selector_v2") or {}).get("best_shadow_bet") is not None
    )
    _inelig_agg: dict[str, int] = {}
    for r in good_results:
        for reason, count in (r.get("shadow_selector_v2") or {}).get("ineligible_reasons", {}).items():
            _inelig_agg[reason] = _inelig_agg.get(reason, 0) + count
    shadow_selector_summary = {
        "shadow_bet_count": shadow_bet_count,
        "no_bet_count": len(good_results) - shadow_bet_count,
        "ineligible_reasons": _inelig_agg,
    } if selector == "shadow_v2" else None

    _active_engine = _ENGINE_V2 if prob_engine == "shadow_v2" else _ENGINE_V1
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "engine": _active_engine,
        "bookmaker": _BOOKMAKER,
        "used_for_final_prediction": False,
        "not_used_for_market_selection": True,
        "match_count": len(match_ids),
        "error_count": errors,
        "skipped_count": skip_no_real_lambda,
        "results": results,
        "trace_versions": versions,
        "summary": {
            "match_count": len(match_ids),
            "with_real_legacy_lambda": with_real_lambda,
            "with_1xbet_odds": with_odds,
            "decision_delta_count": decision_delta_count,
            "value_flag_delta_count": value_flag_delta,
            "avg_abs_lambda_delta_pct": round(
                sum(lambda_deltas_home) / len(lambda_deltas_home), 3
            ) if lambda_deltas_home else 0.0,
            "avg_abs_home_win_prob_delta": round(
                sum(prob_deltas) / len(prob_deltas), 4
            ) if prob_deltas else 0.0,
        },
        "v2_summary": v2_summary,
        "shadow_selector_summary": shadow_selector_summary,
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[SimulateShadowMarkets] Report written to {output_json}")

    return report


def _print_report(report: dict) -> None:
    print(f"\n{'='*65}")
    print(f"Graph Shadow Market Simulation — {report['generated_at'][:10]}")
    print(f"Engine: {report['engine']} | Bookmaker: {report['bookmaker']}")
    print(f"used_for_final_prediction=False | not_used_for_market_selection=True")
    print(f"{'='*65}\n")

    for r in report["results"]:
        if "error" in r:
            print(f"Match {r['match_id']}: ERROR — {r['error']}")
            continue
        print(f"Match {r['match_id']}: {r['fixture']} ({r['league']})")
        ll = r["legacy"]["lambda"]
        _gs = r.get("graph_shadow_v2") or r.get("graph_shadow_v1") or {}
        sl = _gs.get("lambda", {"home": None, "away": None})
        dp = r.get("lambda_delta_pct") or {}
        print(f"  λ legacy: home={ll['home']:.3f}  away={ll['away']:.3f}  source={r.get('lambda_source', '?')}")
        if sl.get('home') is not None:
            print(f"  λ shadow: home={sl['home']:.3f}  away={sl['away']:.3f}  [NOT used for picks]")
        else:
            print(f"  λ shadow: (no shadow lambda — legacy used)")
        if dp:
            print(f"  Δ λ:      home={dp['home']:+.2f}%  away={dp['away']:+.2f}%")
        print(f"  Top contributor: {r.get('top_contributor')}")
        print(f"  Odds available: {r['odds_available']} (bookmaker: {r['bookmaker']})")

        mkts = r.get("markets", {})
        for mkt_name, mkt in mkts.items():
            leg = mkt.get("legacy", {})
            sha = mkt.get("shadow", {})
            print(f"  {mkt_name:<12}  legacy p={leg.get('prob', 0):.3f} "
                  f"impl={leg.get('implied') or '—'}  edge={leg.get('edge') or '—'}  "
                  f"| shadow p={sha.get('prob', 0):.3f} "
                  f"edge={sha.get('edge') or '—'}  Δp={mkt.get('prob_delta') or 0:+.4f}")

        dd = r.get("decision_delta", {})
        if dd.get("changed_best_side_1x2") or dd.get("changed_value_flag"):
            print(f"  ⚡ DECISION DELTA: {dd.get('reason')}")
        else:
            print(f"  ≡ No decision delta (shadow does not change pick or value flag)")

        sel = r.get("shadow_selector_v2")
        if sel is not None:
            bb = sel.get("best_shadow_bet")
            elig = sel.get("eligible_count", 0)
            total = len(sel.get("markets", []))
            print(f"  [Selector v2] eligible={elig}/{total}  warnings={sel.get('warnings', [])}")
            if bb:
                print(f"    BEST: {bb.get('market')} {bb.get('label')}  "
                      f"model={bb.get('model_prob', 0):.3f}  "
                      f"edge={bb.get('edge', 0):+.3f}  "
                      f"score={bb.get('score', 0):.4f}  "
                      f"label={bb.get('confidence_label')}")
            else:
                print(f"    BEST: no eligible bet")
            cmp = r.get("shadow_selector_comparison")
            if cmp:
                print(f"    vs legacy: {cmp.get('decision_delta')}  legacy_market={cmp.get('legacy_market')}")
        print()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Graph shadow market simulation (Phase 4)")
    grp = ap.add_mutually_exclusive_group(required=True)
    grp.add_argument("--match-ids", help="Comma-separated match IDs")
    grp.add_argument("--scope", choices=["ready-matches"],
                     help="Scope: 'ready-matches' = scheduled + 1xBet odds available")
    ap.add_argument("--odds-bookmaker", default="1xBet",
                    help="Bookmaker filter label (informational, default 1xBet)")
    ap.add_argument("--snapshot-json", default=None,
                    help="Materialized shadow snapshots JSON (from materialize tool)")
    ap.add_argument("--require-real-legacy-lambda", action="store_true",
                    help="Skip matches without real legacy λ (no placeholder fallback)")
    ap.add_argument("--trace-version", default="v1",
                    help="Comma-separated trace versions: v1,v2 (default: v1)")
    ap.add_argument("--prob-engine", default="simple_poisson_v1",
                    help="Probability engine: simple_poisson_v1 (default) or shadow_v2")
    ap.add_argument("--selector", default="none", choices=sorted(_VALID_SELECTORS),
                    help="Shadow market selector: none (default) or shadow_v2")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    trace_versions = [v.strip() for v in args.trace_version.split(",") if v.strip()]
    _validate_trace_versions(trace_versions)
    _pe = args.prob_engine.strip()
    if _pe not in _VALID_PROB_ENGINES:
        print(f"Error: --prob-engine must be one of {sorted(_VALID_PROB_ENGINES)}", file=sys.stderr)
        sys.exit(1)

    if args.scope == "ready-matches":
        from backend.models.database import SessionLocal
        db = SessionLocal()
        try:
            ids = _resolve_ready_match_ids(db)
        finally:
            db.close()
        logger.info(f"[scope=ready-matches] Found {len(ids)} scheduled matches with 1xBet odds")
    else:
        ids = [int(x.strip()) for x in args.match_ids.split(",")]

    report = run(ids,
                 snapshot_json=args.snapshot_json,
                 output_json=args.output_json,
                 require_real_lambda=args.require_real_legacy_lambda,
                 trace_versions=trace_versions,
                 prob_engine=_pe,
                 selector=args.selector)
    if not args.quiet:
        _print_report(report)
        _print_summary(report)
    if report["error_count"] > 0:
        sys.exit(1)


def _print_summary(report: dict) -> None:
    s = report.get("summary", {})
    v2s = report.get("v2_summary", {})
    print(f"\n{'='*65}")
    print("Summary:")
    print(f"  Matches: {s.get('match_count', 0)}  "
          f"Real λ: {s.get('with_real_legacy_lambda', 0)}  "
          f"With 1xBet odds: {s.get('with_1xbet_odds', 0)}")
    print(f"  Decision delta: {s.get('decision_delta_count', 0)}  "
          f"Value flag delta: {s.get('value_flag_delta_count', 0)}")
    print(f"  Avg |Δλ| home: {s.get('avg_abs_lambda_delta_pct', 0):.2f}%  "
          f"Avg |Δp| home_win: {s.get('avg_abs_home_win_prob_delta', 0):.4f}")
    if v2s:
        print(f"\n  V2 guardrails:")
        print(f"    max |Δλ|v2: {v2s.get('max_abs_lambda_delta_v2', 'N/A')}")
        print(f"    avg |Δλ|v2: {v2s.get('avg_abs_lambda_delta_v2', 'N/A')}")
        print(f"    hard cap applied: {v2s.get('matches_with_hard_cap_applied', 0)}")
        print(f"    odds warnings: {v2s.get('matches_with_odds_warning', 0)}")
        print(f"    low reliability team_strength: {v2s.get('matches_with_low_reliability_team_strength', 0)}")
        print(f"    any odds_sanity adj≠0: {v2s.get('any_odds_sanity_adj_nonzero', False)}")
    sel_s = report.get("shadow_selector_summary")
    if sel_s:
        print(f"\n  Shadow Selector v2:")
        print(f"    Bets found: {sel_s.get('shadow_bet_count', 0)}  "
              f"No bet: {sel_s.get('no_bet_count', 0)}")
        if sel_s.get("ineligible_reasons"):
            for k, cnt in sorted(sel_s["ineligible_reasons"].items()):
                print(f"    {k}: {cnt}")
    print(f"  used_for_final_prediction=False | not_used_for_market_selection=True")
    print(f"{'='*65}\n")


if __name__ == "__main__":
    main()
