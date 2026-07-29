"""
Graph shadow lambda evaluation harness (Phase 3).

Usage:
    venv/bin/python -m backend.tools.evaluate_graph_shadow_lambda \\
        --match-ids 15796,15789,15786,15787 \\
        --include-ablation \\
        --output-json /tmp/graph_shadow_eval.json

Output JSON structure per match:
    legacy_lambda, shadow_lambda, lambda_delta_pct,
    legacy_market_probs, shadow_market_probs, market_delta,
    lambda_trace_components, ablation (if requested), warnings,
    used_for_final_prediction (always False)

Shadow probability engine: simple_poisson_v1 — NOT equivalent to production
ensemble (NB 65%/Poisson 35% + Dixon-Coles). For audit only.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# Ablation variants: full trace + 5 "without-X" variants (v1 component names)
_ABLATION_VARIANTS: list[tuple[str, frozenset[str]]] = [
    ("full_trace",                frozenset()),
    ("without_team_strength",     frozenset({"team_strength_signal"})),
    ("without_venue_condition",   frozenset({"venue_condition_signal"})),
    ("without_fifa_ranking",      frozenset({"fifa_ranking_signal"})),
    ("without_manager_context",   frozenset({"manager_context_signal"})),
    ("without_player_shadow",     frozenset({"player_shadow_signal"})),
]

# Ablation variants for v2 (different component name prefixes)
_ABLATION_VARIANTS_V2: list[tuple[str, frozenset[str]]] = [
    ("full_trace",                frozenset()),
    ("without_team_strength",     frozenset({"team_strength_v2"})),
    ("without_venue_condition",   frozenset({"venue_condition_v2"})),
    ("without_fifa_ranking",      frozenset({"fifa_ranking_v2"})),
    ("without_player_starter",    frozenset({"player_starter_aggregate_v2"})),
    ("without_manager_context",   frozenset({"manager_context_v2"})),
]


def _stored_lambdas(db, match_id: int) -> tuple[float | None, float | None]:
    """Read legacy λ from last stored 1x2 Prediction row.

    λ tersimpan di `feature_snapshot["lambda_trace_v1"]["legacy"]`. Dulu fungsi
    ini membaca `Prediction.poisson_data` — kolom yang TIDAK ADA di model → tiap
    pemanggilan melempar AttributeError, tertelan `except Exception` di
    `evaluate_match`, dan seluruh match ke-skip diam-diam (`match_count=0`).
    """
    from backend.models.database import Prediction
    row = (
        db.query(Prediction)
        .filter(Prediction.match_id == match_id, Prediction.prediction_type == "1x2")
        .order_by(Prediction.created_at.desc())
        .first()
    )
    if row is None or not row.feature_snapshot:
        return None, None
    try:
        snap = row.feature_snapshot
        if isinstance(snap, str):
            snap = json.loads(snap)
        legacy = ((snap or {}).get("lambda_trace_v1") or {}).get("legacy") or {}
        lh, la = legacy.get("lambda_home"), legacy.get("lambda_away")
        return (float(lh) if lh is not None else None,
                float(la) if la is not None else None)
    except Exception:
        return None, None


# Module-level cache for materialized snapshots loaded from --snapshot-json
_MATERIALIZED_SNAPSHOTS: dict[int, dict] = {}


def load_materialized_snapshots(path: str) -> None:
    """Load pre-computed real legacy lambdas from materialize tool output."""
    global _MATERIALIZED_SNAPSHOTS
    with open(path) as f:
        data = json.load(f)
    for r in data.get("results", []):
        mid = r.get("match_id")
        ll = r.get("legacy_lambda", {})
        if mid and ll.get("home") is not None and ll.get("away") is not None:
            _MATERIALIZED_SNAPSHOTS[int(mid)] = r


def _real_lambdas(db, match_id: int, require_real: bool = False) -> tuple[float | None, float | None, str]:
    """Return (lam_h, lam_a, source). Checks materialized snapshots first."""
    # 1. Materialized snapshot (from materialize_shadow_prediction_snapshot tool)
    snap = _MATERIALIZED_SNAPSHOTS.get(int(match_id))
    if snap:
        ll = snap.get("legacy_lambda", {})
        lh, la = ll.get("home"), ll.get("away")
        if lh is not None and la is not None:
            return float(lh), float(la), "materialized_snapshot"
    # 2. Stored prediction row
    lh, la = _stored_lambdas(db, match_id)
    if lh is not None and la is not None:
        return lh, la, "stored_prediction"
    # 3. Fallback or fail
    if require_real:
        raise RuntimeError(
            f"Match {match_id}: real legacy λ not available. "
            "Run materialize_shadow_prediction_snapshot first, "
            "then pass --snapshot-json to the evaluator."
        )
    return None, None, "placeholder_1_3"


def _top_contributor(components: list[dict]) -> dict | None:
    """Return the enabled component with the largest absolute home_adjustment_pct."""
    enabled = [c for c in components if c.get("enabled") and not c.get("ablation_skipped")]
    if not enabled:
        return None
    return max(enabled, key=lambda c: abs(c.get("home_adjustment_pct", 0.0)))


def _component_validity_row(comp: dict) -> dict:
    """Format a component into a flattened validity report row."""
    name = comp.get("name", "")
    return {
        "component": name,
        "enabled": comp.get("enabled", False),
        "ablation_skipped": comp.get("ablation_skipped", False),
        "reason": comp.get("reason") or comp.get("ablation_reason"),
        "input_available": comp.get("input_available", False),
        "home_adjustment_pct": round(comp.get("home_adjustment_pct", 0.0) * 100, 3),
        "away_adjustment_pct": round(comp.get("away_adjustment_pct", 0.0) * 100, 3),
        "cap_pct": round((comp.get("cap_pct") or 0.0) * 100, 1),
        "cap_applied": comp.get("cap_applied", False),
        "production_allowed": comp.get("production_allowed", False),
        # Component-specific extras
        **({
            "home_rank": comp.get("home_rank"),
            "away_rank": comp.get("away_rank"),
            "fifa_rank_gap": comp.get("fifa_rank_gap"),
        } if "fifa_ranking" in name else {}),
        **({
            "home_manager": comp.get("home_manager"),
            "away_manager": comp.get("away_manager"),
        } if "manager" in name else {}),
        **({
            "shadow_allowed": comp.get("shadow_allowed"),
            "joined_season_stats": comp.get("joined_season_stats"),
            "provider_exact_coverage": comp.get("provider_exact_coverage"),
        } if "player" in name else {}),
        **({
            "home_condition": comp.get("home_condition"),
            "away_condition": comp.get("away_condition"),
        } if "venue" in name else {}),
    }


def build_prediction_features(db, match_id: int, mode: str = "snapshot") -> dict:
    """Thin wrapper — allows patching in tests."""
    from backend.core.prediction.feature_builder import build_prediction_features as _bpf
    return _bpf(db, match_id, mode=mode)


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


def get_odds_summary_v2(match_id: int, db) -> dict | None:
    """Get odds summary for v2 odds sanity check. Separate wrapper for testability."""
    try:
        from backend.services.odds_service import get_odds_summary
        return get_odds_summary(match_id, db)
    except Exception as e:
        logger.debug(f"get_odds_summary_v2 failed: {e}")
    return None


def _build_v2_prob_result(lam_h: float, lam_a: float, match_context: dict,
                          enriched: dict) -> dict:
    """Call shadow_probability_engine_v2 with variance context from enriched TeamStats."""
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


def _production_prob_parity(lam_h: float, lam_a: float,
                             match_context: dict, enriched: dict) -> dict:
    """Compare engine v2 output vs direct _compute_ensemble_markets call with same inputs.

    Since v2 delegates to ensemble, delta should be near-zero (sanity/parity check).
    Shadow-only — no DB write.
    """
    from backend.core.math.ensemble import _compute_ensemble_markets
    home_stats = enriched.get("home_stats") or {}
    away_stats = enriched.get("away_stats") or {}
    var_h  = home_stats.get("var_goals_overall") or home_stats.get("var_goals_home")
    var_a  = away_stats.get("var_goals_overall") or away_stats.get("var_goals_away")
    mp_h   = home_stats.get("matches_played")
    mp_a   = away_stats.get("matches_played")
    n_min  = min(mp_h, mp_a) if (mp_h and mp_a) else (mp_h or mp_a)
    is_cup = bool(match_context.get("is_cup", False))
    is_nt  = bool(match_context.get("is_nt", False))
    league = match_context.get("league")

    # Direct production ensemble call
    ens = _compute_ensemble_markets(
        lam_home=lam_h, lam_away=lam_a,
        var_home=var_h, var_away=var_a,
        is_cup=is_cup, is_nt=is_nt, n_matches=n_min, match_league=league,
    )
    prod_like = {
        "home_win": round(ens["p1x2"]["home"] / 100, 4),
        "draw":     round(ens["p1x2"]["draw"]  / 100, 4),
        "away_win": round(ens["p1x2"]["away"]  / 100, 4),
        "over_2_5": round(ens["ou_table"].get("2.5", 50.0) / 100, 4),
        "btts_yes": round(ens["p_btts"]["yes"] / 100, 4),
        "model_used": ens["model_used"],
    }

    # Engine v2 call (should match exactly, since it delegates to same function)
    v2r = _build_v2_prob_result(lam_h, lam_a, match_context, enriched)
    v2_out = {
        "home_win": v2r["markets"]["1x2"]["home"],
        "draw":     v2r["markets"]["1x2"]["draw"],
        "away_win": v2r["markets"]["1x2"]["away"],
        "over_2_5": v2r["markets"]["totals"].get("over_2_5"),
        "btts_yes": v2r["markets"]["btts"]["yes"],
        "distribution": v2r["metadata"]["distribution"],
    }

    def _delta(a, b):
        if a is None or b is None:
            return None
        return round(a - b, 6)

    return {
        "production_like_probs": prod_like,
        "shadow_engine_v2_probs_using_legacy_lambda": v2_out,
        "prob_delta": {
            "home_win": _delta(v2_out["home_win"], prod_like["home_win"]),
            "draw":     _delta(v2_out["draw"],     prod_like["draw"]),
            "away_win": _delta(v2_out["away_win"], prod_like["away_win"]),
            "over_2_5": _delta(v2_out["over_2_5"], prod_like["over_2_5"]),
            "btts_yes": _delta(v2_out["btts_yes"], prod_like["btts_yes"]),
        },
        "note": "delta≈0 confirms v2 faithfully delegates to production ensemble math",
        "used_for_final_prediction": False,
    }


def _evaluate_match_v2(db, match_id: int, match_info: dict,
                       lam_h: float, lam_a: float, lam_source: str,
                       gf: dict, include_ablation: bool,
                       prob_engines: list[str] | None = None,
                       include_production_prob_parity: bool = False) -> dict:
    """Run v2 shadow trace for one match. Called from evaluate_match when trace_version includes v2."""
    from backend.models.database import Match
    from backend.core.prediction.lambda_trace_v2 import build_lambda_trace_v2
    from backend.core.prediction.shadow_market_probs import compute_full_shadow_markets, market_delta

    # Fetch match ORM object for v2 (needs league etc.)
    match_orm = db.query(Match).filter(Match.id == match_id).first()

    # Use real TeamStats from DB (gf["team_strength"] is all-null for NT/WC matches)
    feature_snapshot = _enrich_stats_for_match_v2(db, match_orm or _FallbackMatch(match_info))

    # Fetch 1xBet odds for v2 sanity check
    odds_summary = get_odds_summary_v2(match_id, db)
    h2h = (odds_summary or {}).get("h2h") or {}
    odds_data_v2 = None
    if h2h.get("implied_home") is not None:
        odds_data_v2 = {
            "implied_home": h2h.get("implied_home"),
            "implied_draw": h2h.get("implied_draw"),
            "implied_away": h2h.get("implied_away"),
            "bookmaker": "1xBet",
        }

    trace_v2 = build_lambda_trace_v2(
        match=match_orm or _FallbackMatch(match_info),
        legacy_lambda={"home": lam_h, "away": lam_a},
        feature_snapshot=feature_snapshot,
        graph_data=gf,
        odds_data=odds_data_v2,
        include_trace=True,
    )

    shadow_h_v2 = trace_v2["shadow_lambda"]["home"]
    shadow_a_v2 = trace_v2["shadow_lambda"]["away"]
    _lam_h = lam_h if lam_h is not None else 1.3
    _lam_a = lam_a if lam_a is not None else 1.3

    legacy_mkts_v2  = compute_full_shadow_markets(_lam_h, _lam_a)
    shadow_mkts_v2  = compute_full_shadow_markets(shadow_h_v2, shadow_a_v2)
    mkt_delta_v2    = market_delta(legacy_mkts_v2, shadow_mkts_v2)

    # ── shadow_v2 prob engine comparison (if requested) ──────────────────────
    _engines = prob_engines or ["simple_poisson_v1"]
    prob_engine_comparison: dict = {}
    if "shadow_v2" in _engines:
        _mctx = {
            "is_nt":   bool(match_info.get("is_national_team_match")),
            "is_cup":  False,
            "league":  match_info.get("league"),
        }
        leg_v2e = _build_v2_prob_result(_lam_h, _lam_a, _mctx, feature_snapshot)
        sha_v2e = _build_v2_prob_result(shadow_h_v2, shadow_a_v2, _mctx, feature_snapshot)
        # Delta v2_engine(legacy) vs simple_poisson(legacy) for home_win
        leg_v1_hw = legacy_mkts_v2.get("1x2", {}).get("home_win", 0)
        leg_v2_hw = leg_v2e["markets"]["1x2"]["home"]
        sha_v1_hw = shadow_mkts_v2.get("1x2", {}).get("home_win", 0)
        sha_v2_hw = sha_v2e["markets"]["1x2"]["home"]
        prob_engine_comparison = {
            "legacy_lambda": {
                "simple_poisson_v1": {
                    "home_win": round(leg_v1_hw, 4),
                    "draw":     round(legacy_mkts_v2.get("1x2", {}).get("draw", 0), 4),
                    "away_win": round(legacy_mkts_v2.get("1x2", {}).get("away_win", 0), 4),
                    "over_2_5": round(legacy_mkts_v2.get("totals", {}).get("over_2_5", 0), 4),
                    "btts_yes": round(legacy_mkts_v2.get("btts", {}).get("yes", 0), 4),
                },
                "shadow_probability_engine_v2": {
                    "home_win": leg_v2e["markets"]["1x2"]["home"],
                    "draw":     leg_v2e["markets"]["1x2"]["draw"],
                    "away_win": leg_v2e["markets"]["1x2"]["away"],
                    "over_2_5": leg_v2e["markets"]["totals"].get("over_2_5"),
                    "btts_yes": leg_v2e["markets"]["btts"]["yes"],
                    "distribution": leg_v2e["metadata"]["distribution"],
                    "model_used":   leg_v2e["metadata"]["model_used"],
                    "warnings":     leg_v2e["warnings"],
                },
                "delta_v2_minus_v1_home_win": round(leg_v2_hw - leg_v1_hw, 4),
            },
            "shadow_lambda": {
                "simple_poisson_v1": {
                    "home_win": round(sha_v1_hw, 4),
                    "draw":     round(shadow_mkts_v2.get("1x2", {}).get("draw", 0), 4),
                    "away_win": round(shadow_mkts_v2.get("1x2", {}).get("away_win", 0), 4),
                    "over_2_5": round(shadow_mkts_v2.get("totals", {}).get("over_2_5", 0), 4),
                    "btts_yes": round(shadow_mkts_v2.get("btts", {}).get("yes", 0), 4),
                },
                "shadow_probability_engine_v2": {
                    "home_win": sha_v2e["markets"]["1x2"]["home"],
                    "draw":     sha_v2e["markets"]["1x2"]["draw"],
                    "away_win": sha_v2e["markets"]["1x2"]["away"],
                    "over_2_5": sha_v2e["markets"]["totals"].get("over_2_5"),
                    "btts_yes": sha_v2e["markets"]["btts"]["yes"],
                    "distribution": sha_v2e["metadata"]["distribution"],
                    "model_used":   sha_v2e["metadata"]["model_used"],
                    "warnings":     sha_v2e["warnings"],
                },
                "delta_v2_minus_v1_home_win": round(sha_v2_hw - sha_v1_hw, 4),
            },
            "engine_delta_shadow": {
                "home_win_v2_vs_v1": round(sha_v2_hw - sha_v1_hw, 4),
                "note": "shadow_v2_engine(shadow_lambda) − simple_poisson_v1(shadow_lambda)",
            },
            "shadow_v2_full_legacy":  leg_v2e,
            "shadow_v2_full_shadow":  sha_v2e,
        }

    ablation_v2: dict = {}
    if include_ablation:
        for variant_name, skip_set in _ABLATION_VARIANTS_V2:
            abl_t = build_lambda_trace_v2(
                match=match_orm or _FallbackMatch(match_info),
                legacy_lambda={"home": lam_h, "away": lam_a},
                feature_snapshot=feature_snapshot,
                graph_data=gf,
                odds_data=odds_data_v2,
                skip_components=skip_set,
                include_trace=False,
            )
            abl_sh = abl_t["shadow_lambda"]["home"]
            abl_sa = abl_t["shadow_lambda"]["away"]
            ablation_v2[variant_name] = {
                "skip_components": sorted(skip_set),
                "shadow_lambda_home": abl_sh,
                "shadow_lambda_away": abl_sa,
                "delta_home_pct": round((abl_sh - _lam_h) / _lam_h * 100, 3) if _lam_h else 0.0,
                "delta_away_pct": round((abl_sa - _lam_a) / _lam_a * 100, 3) if _lam_a else 0.0,
                "used_for_final_prediction": False,
            }

        full_dh = ablation_v2.get("full_trace", {}).get("delta_home_pct", 0.0)
        full_da = ablation_v2.get("full_trace", {}).get("delta_away_pct", 0.0)
        contribs_v2: list[dict] = []
        for variant_name, skip_set in _ABLATION_VARIANTS_V2[1:]:
            comp_name = next(iter(skip_set))
            wo = ablation_v2.get(variant_name, {})
            wo_dh = wo.get("delta_home_pct", 0.0)
            wo_da = wo.get("delta_away_pct", 0.0)
            contribs_v2.append({
                "component": comp_name,
                "home_contribution_pp": round(full_dh - wo_dh, 4),
                "away_contribution_pp": round(full_da - wo_da, 4),
                "is_primary_contributor": False,
            })
        if contribs_v2:
            max_c = max(contribs_v2, key=lambda x: abs(x["home_contribution_pp"]))
            max_c["is_primary_contributor"] = True
        ablation_v2["contributions"] = contribs_v2

    return {
        "trace_version":          "v2",
        "shadow_lambda":          {"home": shadow_h_v2, "away": shadow_a_v2,
                                   "used_for_final_prediction": False},
        "lambda_delta_pct":       {
            "home": round((_lam_h and (shadow_h_v2 - _lam_h) / _lam_h * 100 or 0), 3),
            "away": round((_lam_a and (shadow_a_v2 - _lam_a) / _lam_a * 100 or 0), 3),
        },
        "shadow_market_probs":    shadow_mkts_v2,
        "market_delta":           mkt_delta_v2,
        "lambda_trace_v2":        trace_v2,
        "lambda_trace_components": [
            {
                "component": c.get("component"),
                "enabled":   c.get("enabled"),
                "input_mode": c.get("input_mode"),
                "reliability": c.get("reliability"),
                "home_adj_pct": round((c.get("home_adj_pct") or 0.0) * 100, 3),
                "away_adj_pct": round((c.get("away_adj_pct") or 0.0) * 100, 3),
                "cap_pct":    round((c.get("cap_pct") or 0.0) * 100, 1),
                "reason":     c.get("reason"),
            }
            for c in trace_v2.get("components", [])
        ],
        "ablation_v2":            ablation_v2 if include_ablation else {},
        "cap_summary":            trace_v2.get("cap_summary"),
        "warnings":               trace_v2.get("warnings", []),
        "prob_engine_comparison": prob_engine_comparison,
        "production_prob_parity": (
            _production_prob_parity(_lam_h, _lam_a, _mctx, feature_snapshot)
            if include_production_prob_parity else None
        ),
        "used_for_final_prediction": False,
    }


class _FallbackMatch:
    """Minimal stand-in for ORM Match when DB object unavailable."""
    def __init__(self, match_info: dict):
        self.league     = match_info.get("league", "")
        self.home_team  = match_info.get("home_team", "")
        self.away_team  = match_info.get("away_team", "")
        self.match_date = None


def evaluate_match(db, match_id: int, include_ablation: bool = True,
                   require_real_lambda: bool = False,
                   trace_versions: list[str] | None = None,
                   prob_engines: list[str] | None = None,
                   include_production_prob_parity: bool = False) -> dict:
    """Run full shadow lambda evaluation for one match."""
    from backend.core.prediction.lambda_trace import build_lambda_trace
    from backend.core.prediction.shadow_market_probs import compute_full_shadow_markets, market_delta

    # 1. Build graph features
    gf = build_prediction_features(db, match_id, mode="snapshot")
    match_info = gf.get("match", {})

    # 2. Read legacy λ (materialized snapshot > stored prediction > placeholder/fail)
    lam_h, lam_a, lam_source = _real_lambdas(db, match_id, require_real=require_real_lambda)
    has_real_lambda = lam_source != "placeholder_1_3"

    # 3. Full trace
    trace = build_lambda_trace(
        match_id=match_id,
        legacy_lambda_home=lam_h,
        legacy_lambda_away=lam_a,
        graph_features=gf,
        mode="shadow",
        include_shadow_probabilities=False,   # we use shadow_market_probs instead
    )

    _lam_h_use = lam_h if lam_h is not None else 1.3
    _lam_a_use = lam_a if lam_a is not None else 1.3
    shadow_h = trace["graph_shadow"]["lambda_home"]
    shadow_a = trace["graph_shadow"]["lambda_away"]

    # 4. Full market probabilities (shadow engine, not production)
    legacy_mkts = compute_full_shadow_markets(_lam_h_use, _lam_a_use)
    shadow_mkts = compute_full_shadow_markets(shadow_h, shadow_a)
    mkt_delta   = market_delta(legacy_mkts, shadow_mkts)

    top_comp = _top_contributor(trace["components"])

    # 5. Ablation
    ablation: dict[str, dict] = {}
    if include_ablation:
        for variant_name, skip_set in _ABLATION_VARIANTS:
            abl_trace = build_lambda_trace(
                match_id=match_id,
                legacy_lambda_home=lam_h,
                legacy_lambda_away=lam_a,
                graph_features=gf,
                mode="shadow",
                include_shadow_probabilities=False,
                skip_components=skip_set,
            )
            abl_sh = abl_trace["graph_shadow"]["lambda_home"]
            abl_sa = abl_trace["graph_shadow"]["lambda_away"]
            ablation[variant_name] = {
                "skip_components": sorted(skip_set),
                "shadow_lambda_home": abl_sh,
                "shadow_lambda_away": abl_sa,
                "delta_home_pct": round((abl_sh - _lam_h_use) / _lam_h_use * 100, 3) if _lam_h_use else 0.0,
                "delta_away_pct": round((abl_sa - _lam_a_use) / _lam_a_use * 100, 3) if _lam_a_use else 0.0,
                "used_for_final_prediction": False,
            }

        # Ablation contribution: delta(full) - delta(without_X) = contribution of X
        full_dh = ablation.get("full_trace", {}).get("delta_home_pct", 0.0)
        full_da = ablation.get("full_trace", {}).get("delta_away_pct", 0.0)
        ablation_contributions: list[dict] = []
        for variant_name, skip_set in _ABLATION_VARIANTS[1:]:   # skip full_trace
            comp_name = next(iter(skip_set))
            wo = ablation.get(variant_name, {})
            wo_dh = wo.get("delta_home_pct", 0.0)
            wo_da = wo.get("delta_away_pct", 0.0)
            ablation_contributions.append({
                "component": comp_name,
                "home_contribution_pp": round(full_dh - wo_dh, 4),
                "away_contribution_pp": round(full_da - wo_da, 4),
                "is_primary_contributor": False,  # filled below
            })
        if ablation_contributions:
            max_contrib = max(ablation_contributions, key=lambda x: abs(x["home_contribution_pp"]))
            max_contrib["is_primary_contributor"] = True
        ablation["contributions"] = ablation_contributions  # type: ignore[assignment]

    versions_to_run = trace_versions or ["v1"]

    result: dict = {
        "match_id": match_id,
        "home_team": match_info.get("home_team"),
        "away_team": match_info.get("away_team"),
        "league": match_info.get("league"),
        "is_national_team_match": match_info.get("is_national_team_match"),
        "is_neutral_or_tournament_context": match_info.get("is_neutral_or_tournament_context"),
        "legacy_lambda": {
            "home": _lam_h_use,
            "away": _lam_a_use,
            "source": lam_source,
        },
        "shadow_probability_engine": "simple_poisson_v1",
        "not_used_for_market_selection": True,
        "used_for_final_prediction": False,
    }

    # v1 results
    if "v1" in versions_to_run:
        result.update({
            "shadow_lambda":     {"home": shadow_h, "away": shadow_a,
                                  "used_for_final_prediction": False},
            "lambda_delta_pct":  {"home": round(trace["delta"]["home_pct"] * 100, 3),
                                  "away": round(trace["delta"]["away_pct"] * 100, 3)},
            "legacy_market_probs": legacy_mkts,
            "shadow_market_probs": shadow_mkts,
            "market_delta":      mkt_delta,
            "top_contributor":   top_comp["name"] if top_comp else None,
            "top_contributor_home_adj_pct": round(
                top_comp["home_adjustment_pct"] * 100, 3) if top_comp else 0.0,
            "lambda_trace_components": [_component_validity_row(c) for c in trace["components"]],
            "warnings":          trace.get("warnings", []),
            "ablation":          ablation if include_ablation else {},
        })

    # v2 results (appended alongside v1)
    if "v2" in versions_to_run:
        v2 = _evaluate_match_v2(
            db=db, match_id=match_id, match_info=match_info,
            lam_h=_lam_h_use, lam_a=_lam_a_use, lam_source=lam_source,
            gf=gf, include_ablation=include_ablation,
            prob_engines=prob_engines,
            include_production_prob_parity=include_production_prob_parity,
        )
        result["lambda_trace_v2_result"] = v2

    return result


def run(match_ids: list[int], include_ablation: bool = True,
        output_json: str | None = None,
        require_real_lambda: bool = False,
        snapshot_json: str | None = None,
        trace_versions: list[str] | None = None,
        prob_engines: list[str] | None = None,
        include_production_prob_parity: bool = False) -> dict:
    """Run evaluation for all match_ids, return full report dict."""
    from backend.models.database import SessionLocal

    if snapshot_json:
        load_materialized_snapshots(snapshot_json)

    versions = trace_versions or ["v1"]
    db = SessionLocal()
    results: list[dict] = []
    errors: list[dict] = []

    try:
        for mid in match_ids:
            try:
                result = evaluate_match(db, mid, include_ablation=include_ablation,
                                        require_real_lambda=require_real_lambda,
                                        trace_versions=versions,
                                        prob_engines=prob_engines,
                                        include_production_prob_parity=include_production_prob_parity)
                results.append(result)
                logger.warning("  ✓ match %s (%s vs %s)", mid,
                               result.get("home_team"), result.get("away_team"))
            except Exception as e:
                logger.exception("  ✗ match %s failed", mid)
                errors.append({"match_id": mid, "error": str(e)})
    finally:
        db.close()

    # Ablation summary across all matches
    ablation_summary = _aggregate_ablation_summary(results)

    _engines = prob_engines or ["simple_poisson_v1"]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "shadow_probability_engines": _engines,
        "shadow_probability_engine": "simple_poisson_v1",  # backward compat
        "not_used_for_market_selection": True,
        "used_for_final_prediction": False,
        "match_count": len(results),
        "error_count": len(errors),
        "results": results,
        "errors": errors,
        "ablation_summary": ablation_summary,
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[EvalHarness] Report written to {output_json}")

    return report


def _aggregate_ablation_summary(results: list[dict]) -> dict:
    """Summarise ablation contributions across all matches."""
    comp_home: dict[str, list[float]] = {}
    comp_away: dict[str, list[float]] = {}

    for r in results:
        contribs = (r.get("ablation") or {}).get("contributions") or []
        for c in contribs:
            name = c.get("component", "")
            comp_home.setdefault(name, []).append(c.get("home_contribution_pp", 0.0))
            comp_away.setdefault(name, []).append(c.get("away_contribution_pp", 0.0))

    summary = {}
    for name in comp_home:
        h_vals = comp_home[name]
        a_vals = comp_away.get(name, [])
        summary[name] = {
            "mean_home_contribution_pp": round(sum(h_vals) / len(h_vals), 4) if h_vals else 0.0,
            "mean_away_contribution_pp": round(sum(a_vals) / len(a_vals), 4) if a_vals else 0.0,
            "max_abs_home_pp": round(max(abs(v) for v in h_vals), 4) if h_vals else 0.0,
            "n_matches": len(h_vals),
        }
    return summary


def _print_report(report: dict) -> None:
    """Print human-readable summary to stdout."""
    print(f"\n{'='*65}")
    print(f"Graph Shadow Lambda Evaluation — {report['generated_at'][:10]}")
    print(f"Engine: {report['shadow_probability_engine']} "
          f"| used_for_final_prediction=False")
    print(f"{'='*65}\n")

    for r in report["results"]:
        print(f"Match {r['match_id']}: {r['home_team']} vs {r['away_team']}")
        print(f"  NT={r['is_national_team_match']}  neutral={r['is_neutral_or_tournament_context']}")
        ll = r["legacy_lambda"]
        sl = r["shadow_lambda"]
        dp = r["lambda_delta_pct"]
        print(f"  Legacy  λ: home={ll['home']:.3f}  away={ll['away']:.3f}  source={ll['source']}")
        print(f"  Shadow  λ: home={sl['home']:.3f}  away={sl['away']:.3f}  used_final=False")
        print(f"  Delta %:   home={dp['home']:+.3f}%  away={dp['away']:+.3f}%")
        print(f"  Top contributor: {r.get('top_contributor')} "
              f"({r.get('top_contributor_home_adj_pct', 0):+.3f}%)")

        lm = r["legacy_market_probs"]
        sm = r["shadow_market_probs"]
        md = r["market_delta"]
        print(f"  1X2 legacy:  H={lm['1x2']['home_win']:.3f} D={lm['1x2']['draw']:.3f} "
              f"A={lm['1x2']['away_win']:.3f}")
        print(f"  1X2 shadow:  H={sm['1x2']['home_win']:.3f} D={sm['1x2']['draw']:.3f} "
              f"A={sm['1x2']['away_win']:.3f}")
        print(f"  1X2 Δ:       H={md.get('1x2.home_win',0):+.4f} D={md.get('1x2.draw',0):+.4f} "
              f"A={md.get('1x2.away_win',0):+.4f}")
        print(f"  O/U 2.5  legacy={lm['totals']['over_2_5']:.3f}  "
              f"shadow={sm['totals']['over_2_5']:.3f}  "
              f"Δ={md.get('totals.over_2_5',0):+.4f}")
        print(f"  BTTS yes legacy={lm['btts']['yes']:.3f}  "
              f"shadow={sm['btts']['yes']:.3f}  "
              f"Δ={md.get('btts.yes',0):+.4f}")
        print(f"  Warnings: {r['warnings']}")

        # Component table
        print("  Components:")
        for c in r["lambda_trace_components"]:
            status = "ON " if c["enabled"] else "OFF"
            ablated = "[ablated]" if c.get("ablation_skipped") else ""
            print(f"    {status} {c['component']:<30} h={c['home_adjustment_pct']:+.3f}%"
                  f"  a={c['away_adjustment_pct']:+.3f}%"
                  f"  cap={c['cap_pct']}%  input={c['input_available']}"
                  f"  {ablated}  {c.get('reason','')}")

        # Ablation contributions
        contribs = (r.get("ablation") or {}).get("contributions") or []
        if contribs:
            print("  Ablation contributions (home λ % shift from full trace):")
            for c in sorted(contribs, key=lambda x: -abs(x["home_contribution_pp"])):
                star = " ★" if c.get("is_primary_contributor") else "  "
                print(f"  {star} {c['component']:<35} h_contrib={c['home_contribution_pp']:+.4f}pp")
        print()

    abl_sum = report.get("ablation_summary") or {}
    if abl_sum:
        print("Ablation summary (mean across matches):")
        for comp, vals in sorted(abl_sum.items(), key=lambda x: -abs(x[1]["mean_home_contribution_pp"])):
            print(f"  {comp:<35} mean_home={vals['mean_home_contribution_pp']:+.4f}pp"
                  f"  max={vals['max_abs_home_pp']:.4f}pp"
                  f"  n={vals['n_matches']}")
    print()


# ── CLI ───────────────────────────────────────────────────────────────────────
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Graph shadow lambda evaluation harness (Phase 3 — shadow only)"
    )
    parser.add_argument(
        "--match-ids", required=True,
        help="Comma-separated match IDs, e.g. 15796,15789,15786,15787"
    )
    parser.add_argument(
        "--include-ablation", action="store_true", default=False,
        help="Run per-component ablation (adds ~5× runtime)"
    )
    parser.add_argument(
        "--output-json", default=None,
        help="Write JSON report to this path"
    )
    parser.add_argument(
        "--quiet", action="store_true", default=False,
        help="Suppress human-readable output"
    )
    parser.add_argument(
        "--require-real-legacy-lambda", action="store_true", default=False,
        help="Fail if real legacy λ is not available (no stored prediction or materialized snapshot)"
    )
    parser.add_argument(
        "--snapshot-json", default=None,
        help="Path to JSON output from materialize_shadow_prediction_snapshot (provides real λ)"
    )
    parser.add_argument(
        "--trace-version", default="v1",
        help="Comma-separated trace versions to run: v1,v2 (default: v1)"
    )
    parser.add_argument(
        "--include-production-prob-parity", action="store_true", default=False,
        help="Add production_prob_parity section: v2 output vs direct ensemble call (delta should ≈0)"
    )
    parser.add_argument(
        "--prob-engine", default="simple_poisson_v1",
        help="Comma-separated probability engines: simple_poisson_v1,shadow_v2 (default: simple_poisson_v1)"
    )
    args = parser.parse_args()

    match_ids = [int(x.strip()) for x in args.match_ids.split(",") if x.strip()]
    trace_versions = [v.strip() for v in args.trace_version.split(",") if v.strip()]
    prob_engines   = [e.strip() for e in args.prob_engine.split(",") if e.strip()]
    report = run(match_ids, include_ablation=args.include_ablation, output_json=args.output_json,
                 require_real_lambda=args.require_real_legacy_lambda,
                 snapshot_json=args.snapshot_json,
                 trace_versions=trace_versions,
                 prob_engines=prob_engines,
                 include_production_prob_parity=args.include_production_prob_parity)

    if not args.quiet:
        _print_report(report)

    if report["error_count"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
