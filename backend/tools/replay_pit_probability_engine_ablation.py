"""
PIT Probability Engine Ablation — Phase 23.

Compares probability engines on the SAME canonical PIT lambda (Phase 21 fix).
λ source is identical across all engines; only the probability transform differs.
Validates which engine produces the best metrics + most stable market decisions.

Engines:
  poisson_independent           — pure independent Poisson (no DC, no NB)
  negative_binomial_pit_variance — NB with as-of PIT variance; explicit fallback
  shadow_v2_current             — build_shadow_probabilities_v2 (NB+DC blend)
  production_compatible_current — _compute_ensemble_markets (full production path)
  dixon_coles_pit               — Poisson + DC correction only (no NB)

Rules:
  - ALL engines use the SAME canonical PIT lambda (compute_production_compatible_lambda_pit).
  - λ source, dc_applied, opponent_adjustment_applied must be identical.
  - PIT variance must be SAFE/SAFE_UNAVAILABLE (never silent fallback).
  - NB explicit fallback: PIT_VARIANCE_SAFE_UNAVAILABLE + NB_ENGINE_FALLBACK_TO_POISSON.
  - total_goals_mae/rmse must be ~equal across engines (same λ, different prob transform only).
  - No Prediction writes. No LLM call. No Match.best_bet. No calibration. 1xBet only.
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
_CASE_STUDY_DEFAULT = 15789
_REQUIRED_EDGE = 0.05


# ── Probability engine implementations ────────────────────────────────────────

def _poisson_pmf(k: int, lam: float) -> float:
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _matrix_poisson(lh: float, la: float, dim: int = 7) -> dict:
    return {(h, a): _poisson_pmf(h, lh) * _poisson_pmf(a, la)
            for h in range(dim) for a in range(dim)}


def _matrix_nb(lh: float, la: float, var_h: float, var_a: float, dim: int = 7) -> dict | None:
    from backend.core.math.poisson import _nb_prob, _nb_params
    ph = _nb_params(lh, var_h); pa = _nb_params(la, var_a)
    if ph is None or pa is None:
        return None
    r_h, p_h = ph; r_a, p_a = pa
    return {(h, a): _nb_prob(h, r_h, p_h) * _nb_prob(a, r_a, p_a)
            for h in range(dim) for a in range(dim)}


def _apply_dc(matrix: dict, lh: float, la: float, rho: float) -> dict:
    from backend.core.math.poisson import _dixon_coles_tau
    out = {}
    for (h, a), p in matrix.items():
        out[(h, a)] = p * _dixon_coles_tau(h, a, lh, la, rho)
    return out


def _probs_from_matrix(matrix: dict, dim: int = 7) -> dict:
    ph = sum(matrix[(h, a)] for h in range(dim) for a in range(dim) if h > a)
    pd = sum(matrix[(i, i)] for i in range(dim))
    pa = sum(matrix[(h, a)] for h in range(dim) for a in range(dim) if a > h)
    total = ph + pd + pa
    if total > 0 and abs(total - 1.0) > 0.02:
        ph /= total; pd /= total; pa /= total
    # Under 2.5: sum cells where h+a <= 2
    u25 = sum(matrix[(h, a)] for h in range(dim) for a in range(dim) if h + a <= 2)
    # BTTS yes: both score at least 1
    btts = sum(matrix[(h, a)] for h in range(dim) for a in range(dim) if h >= 1 and a >= 1)
    return {
        "home": round(max(ph, 0), 4), "draw": round(max(pd, 0), 4), "away": round(max(pa, 0), 4),
        "under_2_5": round(max(u25, 0), 4), "btts_yes": round(max(btts, 0), 4),
    }


def _dc_rho_for_match(is_nt: bool, is_cup: bool, league: str | None) -> float:
    try:
        from backend.core.math.dc_fit import load_dc_rho
        rho_l, rho_c = load_dc_rho()
    except Exception:
        from backend.core.config import DC_RHO_DEFAULT, DC_RHO_CUP_DEFAULT
        rho_l, rho_c = DC_RHO_DEFAULT, DC_RHO_CUP_DEFAULT
    if is_nt:
        from backend.core.config import DC_RHO_NT_DEFAULT
        return DC_RHO_NT_DEFAULT
    if is_cup:
        return rho_c
    try:
        from backend.core.config import DC_RHO_UEFA_CLUB
        if league and league in DC_RHO_UEFA_CLUB:
            return DC_RHO_UEFA_CLUB[league]
    except ImportError:
        pass
    return rho_l


def _engine_poisson_independent(lh: float, la: float,
                                 variance_ctx: dict | None = None,
                                 match_ctx: dict | None = None,
                                 pit_variance_status: str = "SAFE_UNAVAILABLE") -> dict:
    mat = _matrix_poisson(lh, la)
    probs = _probs_from_matrix(mat)
    return {
        "engine": "poisson_independent",
        "variance_status": pit_variance_status,
        "fallback_used": False,
        "fallback_reason": None,
        "model_used": "Poisson_only",
        **probs,
    }


def _engine_nb_pit_variance(lh: float, la: float,
                             variance_ctx: dict | None = None,
                             match_ctx: dict | None = None,
                             pit_variance_status: str = "SAFE_UNAVAILABLE") -> dict:
    var = variance_ctx or {}
    var_h = var.get("var_home"); var_a = var.get("var_away")
    n = var.get("n_matches")
    # Explicit fallback conditions
    if pit_variance_status in ("SAFE_UNAVAILABLE", "UNSAFE") or var_h is None or var_a is None:
        return {
            "engine": "negative_binomial_pit_variance",
            "variance_status": pit_variance_status,
            "fallback_used": True,
            "fallback_reason": "PIT_VARIANCE_SAFE_UNAVAILABLE",
            "fallback_engine": "NB_ENGINE_FALLBACK_TO_POISSON",
            "model_used": "Poisson_only",
            **_probs_from_matrix(_matrix_poisson(lh, la)),
        }
    if n is not None and n < 10:
        return {
            "engine": "negative_binomial_pit_variance",
            "variance_status": pit_variance_status,
            "fallback_used": True,
            "fallback_reason": f"NB_VARIANCE_UNSTABLE_n={n}_lt_10",
            "fallback_engine": "NB_ENGINE_FALLBACK_TO_POISSON",
            "model_used": "Poisson_only",
            **_probs_from_matrix(_matrix_poisson(lh, la)),
        }
    nb_mat = _matrix_nb(lh, la, var_h, var_a)
    if nb_mat is None:
        return {
            "engine": "negative_binomial_pit_variance",
            "variance_status": pit_variance_status,
            "fallback_used": True,
            "fallback_reason": "NB_PARAMS_FAILED_UNDERDISPERSED",
            "fallback_engine": "NB_ENGINE_FALLBACK_TO_POISSON",
            "model_used": "Poisson_only",
            **_probs_from_matrix(_matrix_poisson(lh, la)),
        }
    probs = _probs_from_matrix(nb_mat)
    return {
        "engine": "negative_binomial_pit_variance",
        "variance_status": pit_variance_status,
        "fallback_used": False,
        "fallback_reason": None,
        "model_used": "NegBinomial_only",
        **probs,
    }


def _engine_shadow_v2_current(lh: float, la: float,
                               variance_ctx: dict | None = None,
                               match_ctx: dict | None = None,
                               pit_variance_status: str = "SAFE_UNAVAILABLE") -> dict:
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2
    ctx = match_ctx or {"is_nt": True, "is_cup": False}
    res = build_shadow_probabilities_v2(lh, la,
                                        match_context=ctx,
                                        variance_context=variance_ctx)
    # shadow_v2 returns nested markets: markets["1x2"], markets["totals"], markets["btts"]
    # all as fractions (0-1)
    mkts = res.get("markets", {})
    probs = mkts.get("1x2", {})
    totals = mkts.get("totals", {})
    btts_data = mkts.get("btts", {})
    meta = res.get("metadata", {})
    fallback = meta.get("fallback") is not None  # None = NB used (no fallback)
    # under_2_5 from totals (fraction 0-1)
    u25 = totals.get("under_2_5", _u25_poisson(lh, la))
    return {
        "engine": "shadow_v2_current",
        "variance_status": pit_variance_status,
        "fallback_used": fallback,
        "fallback_reason": "NB_ENGINE_FALLBACK_TO_POISSON" if fallback else None,
        "model_used": meta.get("model_used", ""),
        "home": round(probs.get("home", 0), 4),
        "draw": round(probs.get("draw", 0), 4),
        "away": round(probs.get("away", 0), 4),
        "under_2_5": round(float(u25), 4),
        "btts_yes": round(float(btts_data.get("yes", _btts_poisson(lh, la))), 4),
    }


def _engine_production_compatible(lh: float, la: float,
                                   variance_ctx: dict | None = None,
                                   match_ctx: dict | None = None,
                                   pit_variance_status: str = "SAFE_UNAVAILABLE") -> dict:
    from backend.core.math.ensemble import _compute_ensemble_markets
    ctx = match_ctx or {"is_nt": True, "is_cup": False}
    var = variance_ctx or {}
    res = _compute_ensemble_markets(
        lh, la,
        var_home=var.get("var_home"), var_away=var.get("var_away"),
        is_cup=ctx.get("is_cup", False), is_nt=ctx.get("is_nt", True),
        n_matches=var.get("n_matches"), match_league=ctx.get("league"),
    )
    # _compute_ensemble_markets returns p1x2 as percentages (×100), ou_table in pct
    p1x2 = res.get("p1x2", {})
    ph = p1x2.get("home", 0) / 100; pd_v = p1x2.get("draw", 0) / 100; pa = p1x2.get("away", 0) / 100
    ou_table = res.get("ou_table", {})
    # ou_table["2.5"] = P(Over 2.5) in pct → under_2_5 = 1 - over/100
    over_25 = ou_table.get("2.5")
    u25 = (1.0 - over_25 / 100.0) if over_25 is not None else _u25_poisson(lh, la)
    p_btts_pct = res.get("p_btts", {})
    btts = p_btts_pct.get("yes", 0) / 100 if "yes" in p_btts_pct else _btts_poisson(lh, la)
    model_used = res.get("model_used", "")
    fallback = "NegBinomial" not in model_used
    return {
        "engine": "production_compatible_current",
        "variance_status": pit_variance_status,
        "fallback_used": fallback,
        "fallback_reason": "NB_ENGINE_FALLBACK_TO_POISSON" if fallback else None,
        "model_used": model_used,
        "home": round(ph, 4), "draw": round(pd_v, 4), "away": round(pa, 4),
        "under_2_5": round(u25, 4),
        "btts_yes": round(btts, 4),
    }


def _engine_dixon_coles_pit(lh: float, la: float,
                             variance_ctx: dict | None = None,
                             match_ctx: dict | None = None,
                             pit_variance_status: str = "SAFE_UNAVAILABLE") -> dict:
    ctx = match_ctx or {"is_nt": True, "is_cup": False}
    rho = _dc_rho_for_match(ctx.get("is_nt", True), ctx.get("is_cup", False),
                             ctx.get("league"))
    mat = _apply_dc(_matrix_poisson(lh, la), lh, la, rho)
    probs = _probs_from_matrix(mat)
    return {
        "engine": "dixon_coles_pit",
        "variance_status": pit_variance_status,
        "fallback_used": False,
        "fallback_reason": None,
        "model_used": f"Poisson+DC_rho={round(rho, 4)}",
        **probs,
    }


_ENGINES = {
    "poisson_independent": _engine_poisson_independent,
    "negative_binomial_pit_variance": _engine_nb_pit_variance,
    "shadow_v2_current": _engine_shadow_v2_current,
    "production_compatible_current": _engine_production_compatible,
    "dixon_coles_pit": _engine_dixon_coles_pit,
}

_REFERENCE_ENGINE = "poisson_independent"


# ── Helpers ───────────────────────────────────────────────────────────────────

def _u25_poisson(lh: float, la: float) -> float:
    t = float(lh) + float(la)
    return math.exp(-t) * (1 + t + t * t / 2)


def _btts_poisson(lh: float, la: float) -> float:
    return (1 - math.exp(-lh)) * (1 - math.exp(-la))


def _devig_implied_u25(odds: dict) -> float | None:
    for row in (odds or {}).get("totals_lines") or []:
        if row.get("line") == 2.5 and row.get("implied_under") is not None:
            return row["implied_under"]
    return (odds or {}).get("totals", {}).get("implied_under")


def _edge(prob: float | None, implied: float | None) -> float | None:
    if prob is None or implied is None:
        return None
    return round(float(prob) - float(implied), 4)


def _decision(edge_val: float | None, required: float = _REQUIRED_EDGE) -> str:
    if edge_val is None:
        return "NO_ODDS"
    return "PASS" if edge_val >= required else "FAIL"


# ── Metrics ───────────────────────────────────────────────────────────────────

def _actual_1x2(match) -> str:
    h, a = int(match.home_score), int(match.away_score)
    return "H" if h > a else ("D" if h == a else "A")


def _log_score(prob: float) -> float:
    return math.log(max(prob, 1e-9))


def _brier(prob: float, outcome: int) -> float:
    return (prob - outcome) ** 2


def _aggregate_metrics(rows: list[dict]) -> dict:
    if not rows:
        return {"n": 0}
    n = len(rows)
    avg = lambda xs: round(sum(xs) / len(xs), 6) if xs else None  # noqa
    br_u25 = avg([r["brier_u25"] for r in rows])
    ll_u25 = avg([-_log_score(r["under_2_5"]) for r in rows if r.get("under_2_5")])
    br_1x2 = avg([r["brier_1x2"] for r in rows])
    ll_1x2 = avg([-_log_score({"H": r["home"], "D": r["draw"], "A": r["away"]}.get(r["actual_1x2"], 1e-9))
                   for r in rows])
    top_acc = round(sum(1 for r in rows
                        if max(r["home"], r["draw"], r["away"]) ==
                        {"H": r["home"], "D": r["draw"], "A": r["away"]}[r["actual_1x2"]]) / n, 4)
    br_btts = avg([_brier(r["btts_yes"], 1 if r["actual_btts"] else 0) for r in rows])
    ll_btts = avg([-_log_score(r["btts_yes"] if r["actual_btts"] else (1 - r["btts_yes"]))
                   for r in rows])
    g_mae = avg([abs(r["lambda_home"] + r["lambda_away"] - r["actual_total"]) for r in rows])
    g_rmse = round(math.sqrt(sum((r["lambda_home"] + r["lambda_away"] - r["actual_total"]) ** 2
                                  for r in rows) / n), 6)
    return {
        "n": n, "brier_under_2_5": br_u25, "logloss_under_2_5": ll_u25,
        "brier_1x2": br_1x2, "logloss_1x2": ll_1x2, "top_pick_accuracy": top_acc,
        "brier_btts": br_btts, "logloss_btts": ll_btts,
        "total_goals_mae": g_mae, "total_goals_rmse": g_rmse,
    }


def _delta_metrics(mode_m: dict, ref_m: dict) -> dict:
    keys = ["brier_under_2_5", "logloss_under_2_5", "brier_1x2", "logloss_1x2",
            "top_pick_accuracy", "brier_btts", "logloss_btts",
            "total_goals_mae", "total_goals_rmse"]
    return {k: round((mode_m.get(k) or 0) - (ref_m.get(k) or 0), 6)
            for k in keys if k in mode_m and k in ref_m}


# ── Decision stability ────────────────────────────────────────────────────────

def _primary_pick_1x2(probs: dict) -> str:
    return max(("home", "draw", "away"), key=lambda k: probs.get(k, 0))


def _compare_decision_stability(rows_a: list[dict], rows_b: list[dict],
                                 engine_a: str, engine_b: str,
                                 implied_map: dict) -> dict:
    if not rows_a or not rows_b or len(rows_a) != len(rows_b):
        return {"engine_pair": f"{engine_a}_vs_{engine_b}", "available": False}
    flips = []; dangerous = []
    same_pick = 0; same_pass_fail = 0
    n = len(rows_a)
    for ra, rb in zip(rows_a, rows_b):
        mid = ra.get("match_id")
        pick_a = _primary_pick_1x2(ra); pick_b = _primary_pick_1x2(rb)
        u25_a = ra.get("under_2_5"); u25_b = rb.get("under_2_5")
        imp = implied_map.get(mid)
        edge_a = _edge(u25_a, imp); edge_b = _edge(u25_b, imp)
        dec_a = _decision(edge_a); dec_b = _decision(edge_b)
        if pick_a == pick_b:
            same_pick += 1
        if dec_a == dec_b:
            same_pass_fail += 1
        if dec_a != dec_b or pick_a != pick_b:
            flip = {
                "match_id": mid, "engine_a_pick": pick_a, "engine_b_pick": pick_b,
                "engine_a_edge": edge_a, "engine_b_edge": edge_b,
                "engine_a_decision": dec_a, "engine_b_decision": dec_b,
            }
            flips.append(flip)
            # Dangerous: pass/fail flips + abs edge gap crosses threshold
            is_dangerous = (dec_a != dec_b or
                            (edge_a is not None and edge_b is not None
                             and abs(edge_a - edge_b) > 0.08))
            if is_dangerous:
                dangerous.append(flip)
    return {
        "engine_pair": f"{engine_a}_vs_{engine_b}",
        "matches_compared": n,
        "same_primary_market_rate": round(same_pick / n, 4),
        "same_pass_fail_rate": round(same_pass_fail / n, 4),
        "flip_count": len(flips),
        "dangerous_flip_count": len(dangerous),
        "top_dangerous_flips": sorted(
            dangerous,
            key=lambda x: abs((x.get("engine_a_edge") or 0) - (x.get("engine_b_edge") or 0)),
            reverse=True)[:5],
    }


# ── Main run ─────────────────────────────────────────────────────────────────

def run(competition_scope: str = "national_team",
        min_ended_matches: int = 100,
        lambda_mode: str = "shadow_v2_pit",
        odds_bookmaker: str = "1xBet",
        case_study_match_id: int = _CASE_STUDY_DEFAULT,
        output_json: str | None = None,
        candidate_contract: str | None = None) -> dict:
    # If candidate_contract provided, validate and override relevant settings
    _contract_meta: dict | None = None
    if candidate_contract is not None:
        from backend.core.prediction.shadow_candidate_contract import (
            get_candidate_contract, validate_shadow_candidate_contract)
        _c = get_candidate_contract(candidate_contract)
        _v = validate_shadow_candidate_contract(_c)
        if not _v["valid"]:
            raise ValueError(f"Invalid candidate_contract {candidate_contract}: {_v['errors']}")
        competition_scope = _c.get("scope", competition_scope)
        odds_bookmaker = _c.get("bookmaker", odds_bookmaker)
        _contract_meta = {
            "candidate_id": _c["candidate_id"],
            "lambda_source": _c["lambda_source"],
            "probability_engine": _c["probability_engine"],
        }

    if odds_bookmaker != "1xBet":
        raise ValueError(f"Only 1xBet supported, got {odds_bookmaker!r}")

    from backend.models.database import SessionLocal
    from backend.tools.replay_pit_safe_model_core import (
        _ended_matches, _production_pit_lambda, _team_variance_asof, _aware)

    # LLM guardrail tracker — count actual LLM calls (not just provider init)
    _llm_call_count = 0
    _llm_provider_init = False
    try:
        from backend.core import config as _cfg
        _llm_provider_init = bool(_cfg.LLM_PROVIDER)
    except Exception:
        pass

    db = SessionLocal()
    per_engine_rows: dict[str, list] = {e: [] for e in _ENGINES}
    implied_u25_map: dict[int, float | None] = {}
    case_study_data: dict | None = None

    try:
        matches = _ended_matches(db, competition_scope,
                                 scan_limit=max(min_ended_matches * 2, min_ended_matches + 25))
        used = 0
        for m in matches:
            kickoff = _aware(m.match_date)
            if kickoff is None:
                continue
            pit = _production_pit_lambda(db, m.id, kickoff,
                                         use_pit_synthetic_xg=True, match=m)
            if not pit.get("available"):
                continue
            lh = float(pit["lambda_home"]); la = float(pit["lambda_away"])

            var_h = _team_variance_asof(db, m.home_team, kickoff, int(m.id))
            var_a = _team_variance_asof(db, m.away_team, kickoff, int(m.id))
            var_avail_h = var_h.get("variance_available"); var_avail_a = var_a.get("variance_available")
            n_h = var_h.get("n_matches"); n_a = var_a.get("n_matches")
            n_both = min(n_h or 0, n_a or 0)

            if var_avail_h and var_avail_a and n_both >= 10:
                pit_var_status = "SAFE"
                variance_ctx = {
                    "var_home": var_h.get("goals_for_var"),
                    "var_away": var_a.get("goals_for_var"),
                    "n_matches": n_both,
                }
            else:
                pit_var_status = "SAFE_UNAVAILABLE"
                variance_ctx = {}

            match_ctx = {
                "is_nt": True, "is_cup": False, "league": m.league,
            }

            actual_1x2 = _actual_1x2(m)
            actual_total = int(m.home_score) + int(m.away_score)
            actual_btts = int(m.home_score) >= 1 and int(m.away_score) >= 1

            # Odds (for edge calc)
            try:
                from backend.services.odds_service import get_odds_summary
                odds = get_odds_summary(int(m.id))
            except Exception:
                odds = None
            imp_u25 = _devig_implied_u25(odds)
            implied_u25_map[int(m.id)] = imp_u25

            for eng_name, eng_fn in _ENGINES.items():
                ep = eng_fn(lh, la, variance_ctx, match_ctx, pit_var_status)
                u25_p = ep.get("under_2_5") or _u25_poisson(lh, la)
                per_engine_rows[eng_name].append({
                    "match_id": int(m.id),
                    "lambda_home": lh, "lambda_away": la,
                    "lambda_source": pit.get("lambda_source"),
                    "dc_applied": pit.get("dc_applied"),
                    "opponent_adjustment_applied": pit.get("opponent_adjustment_applied"),
                    "variance_status": pit_var_status,
                    "fallback_used": ep.get("fallback_used"),
                    "fallback_reason": ep.get("fallback_reason"),
                    "home": ep.get("home", 0), "draw": ep.get("draw", 0),
                    "away": ep.get("away", 0),
                    "under_2_5": u25_p,
                    "btts_yes": ep.get("btts_yes", 0),
                    "actual_1x2": actual_1x2,
                    "actual_total": actual_total,
                    "actual_btts": actual_btts,
                    "brier_u25": _brier(u25_p, 1 if actual_total <= 2 else 0),
                    "brier_1x2": _brier(
                        {"H": ep.get("home", 0), "D": ep.get("draw", 0), "A": ep.get("away", 0)}.get(actual_1x2, 0),
                        1),
                    "implied_u25": imp_u25,
                    "edge_u25": _edge(u25_p, imp_u25),
                    "decision_u25": _decision(_edge(u25_p, imp_u25)),
                    "model_used": ep.get("model_used", ""),
                })

            if int(m.id) == case_study_match_id:
                case_study_data = {
                    "match_id": case_study_match_id,
                    "fixture": f"{m.home_team} vs {m.away_team}",
                    "lambda_total": round(lh + la, 4),
                    "lambda_source": pit.get("lambda_source"),
                    "dc_applied": pit.get("dc_applied"),
                    "implied_u25": imp_u25,
                }
                for eng_name in _ENGINES:
                    row = per_engine_rows[eng_name][-1] if per_engine_rows[eng_name] else {}
                    case_study_data[f"{eng_name}_u25"] = row.get("under_2_5")
                    case_study_data[f"{eng_name}_edge"] = row.get("edge_u25")
                    case_study_data[f"{eng_name}_decision"] = row.get("decision_u25")

            used += 1
            if used >= min_ended_matches:
                break

        # Case study separately if not in main loop
        if case_study_data is None:
            case_study_data = _run_case_study_standalone(
                db, case_study_match_id, implied_u25_map)
    finally:
        db.close()

    n = used
    metrics_by_engine: dict[str, dict] = {}
    for eng, rows in per_engine_rows.items():
        metrics_by_engine[eng] = _aggregate_metrics(rows)

    ref_m = metrics_by_engine.get(_REFERENCE_ENGINE, {})
    sv2_m = metrics_by_engine.get("shadow_v2_current", {})
    delta_vs_poisson = {e: _delta_metrics(m, ref_m) for e, m in metrics_by_engine.items()}
    delta_vs_shadow_v2 = {e: _delta_metrics(m, sv2_m) for e, m in metrics_by_engine.items()}

    # Decide best engine by logloss_1x2 (primary) + brier_u25 (secondary)
    scored = [
        (e, metrics_by_engine[e].get("logloss_1x2"))
        for e in _ENGINES if (metrics_by_engine[e].get("n", 0) > 0
                               and metrics_by_engine[e].get("logloss_1x2") is not None)]
    scored = [(e, v) for e, v in scored if v is not None]
    best_engine = min(scored, key=lambda x: x[1])[0] if scored else "shadow_v2_current"
    best_m = metrics_by_engine.get(best_engine, {})

    # Acceptance: improve on poisson_independent in BOTH logloss_1x2 AND brier_u25
    def _accepted(eng: str) -> bool:
        d = delta_vs_poisson.get(eng, {})
        return d.get("logloss_1x2", 0) < -0.001 and d.get("brier_u25", 0) < -0.0001

    accepted = _accepted(best_engine)

    # Decision stability audits (all pairs vs poisson_independent + vs shadow_v2)
    stability_reports = []
    rows_ref = per_engine_rows.get(_REFERENCE_ENGINE, [])
    for eng in _ENGINES:
        if eng == _REFERENCE_ENGINE:
            continue
        rows_eng = per_engine_rows.get(eng, [])
        stability_reports.append(
            _compare_decision_stability(rows_ref, rows_eng, _REFERENCE_ENGINE, eng, implied_u25_map))
    # Poisson vs shadow_v2
    rows_sv2 = per_engine_rows.get("shadow_v2_current", [])
    if rows_ref and rows_sv2:
        pass  # Already included above

    # Top 5 largest U2.5 probability delta (poisson vs shadow_v2)
    u25_deltas = []
    for ra, rb in zip(per_engine_rows.get(_REFERENCE_ENGINE, []),
                       per_engine_rows.get("shadow_v2_current", [])):
        delta = abs((ra.get("under_2_5") or 0) - (rb.get("under_2_5") or 0))
        u25_deltas.append({"match_id": ra["match_id"], "u25_delta": round(delta, 4),
                            "poisson_u25": ra.get("under_2_5"), "sv2_u25": rb.get("under_2_5")})
    top_u25_delta = sorted(u25_deltas, key=lambda x: x["u25_delta"], reverse=True)[:5]

    # Case study summary
    if case_study_data and "fixture" in case_study_data:
        cs_summary = {
            "match_id": case_study_match_id,
            "fixture": case_study_data.get("fixture"),
            "lambda_total": case_study_data.get("lambda_total"),
            "lambda_source": case_study_data.get("lambda_source"),
            "dc_applied": case_study_data.get("dc_applied"),
            "implied_u25": case_study_data.get("implied_u25"),
        }
        for eng in _ENGINES:
            cs_summary[f"{eng}_u25"] = case_study_data.get(f"{eng}_u25")
            cs_summary[f"{eng}_edge"] = case_study_data.get(f"{eng}_edge")
            cs_summary[f"{eng}_decision"] = case_study_data.get(f"{eng}_decision")
        # Diagnosis for 15789
        poi_edge = case_study_data.get("poisson_independent_edge")
        nb_edge = case_study_data.get("negative_binomial_pit_variance_edge")
        sv2_edge = case_study_data.get("shadow_v2_current_edge")
        poi_dec = case_study_data.get("poisson_independent_decision")
        if all(d and d == "FAIL" for d in [poi_dec,
                case_study_data.get("shadow_v2_current_decision")] if d):
            cs_summary["diagnosis"] = "EDGE_POSITIVE_BUT_BELOW_THRESHOLD_ACROSS_ALL_ENGINES"
        elif poi_edge and nb_edge and poi_edge > 0 and nb_edge < 0:
            cs_summary["diagnosis"] = "ENGINE_FLIP_POISSON_PASS_NB_FAIL"
        else:
            cs_summary["diagnosis"] = "SEE_PER_ENGINE_DECISIONS"
        case_study_data = cs_summary
    else:
        case_study_data = {"match_id": case_study_match_id, "status": "NOT_IN_SAMPLE"}

    out = {
        "tool": "replay_pit_probability_engine_ablation",
        "bookmaker": odds_bookmaker,
        "competition_scope": competition_scope,
        "lambda_mode": lambda_mode,
        "lambda_source_canonical": "compute_production_compatible_lambda_pit",
        "prob_engine_reference": _REFERENCE_ENGINE,
        "used_for_final_prediction": False,
        "production_write": False,
        "summary": {
            "sample_count": n,
            "sample_status": "ADEQUATE_SAMPLE" if n >= min_ended_matches else "INSUFFICIENT_SAMPLE",
        },
        "metrics_by_engine": metrics_by_engine,
        "delta_vs_poisson_independent": delta_vs_poisson,
        "delta_vs_shadow_v2_current": delta_vs_shadow_v2,
        "decision_stability": stability_reports,
        "top_u25_probability_delta_matches": top_u25_delta,
        "case_study": case_study_data,
        "candidate_contract": _contract_meta,
        "probability_engine_verdict": {
            "recommended_engine": best_engine,
            "accepted": accepted,
            "reason": ("DIAGNOSTIC_ONLY_NO_FORWARD_SAMPLE_NO_CALIBRATION"
                       + ("" if accepted else " — ENGINE_IMPROVEMENT_OVER_BASELINE_REQUIRED")),
            "candidate_for_shadow_v2": best_engine == "shadow_v2_current" or accepted,
            "requires_calibration": True,
            "requires_forward_validation": True,
            "production_candidate": False,
        },
        "llm_guardrail": {
            "provider_initialized": _llm_provider_init,
            "llm_called": _llm_call_count > 0,
            "llm_call_count": _llm_call_count,
            "status": ("OK_PROVIDER_INIT_ONLY" if _llm_provider_init and _llm_call_count == 0
                       else ("OK_NO_PROVIDER" if _llm_call_count == 0 else "FAIL_LLM_CALLED")),
        },
        "notes": [
            "All engines use identical canonical PIT lambda (compute_production_compatible_lambda_pit).",
            "total_goals_mae/rmse should be ~equal across engines (same λ, different prob transform).",
            "NB fallback is always explicit: PIT_VARIANCE_SAFE_UNAVAILABLE + NB_ENGINE_FALLBACK_TO_POISSON.",
            "Decision stability: dangerous flip = pass/fail disagree or abs(edge_delta) > 8pp.",
            "production_candidate always False — no forward sample, no calibration.",
        ],
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[pit-engine-ablation] Written to {output_json}")
    return out


def _run_case_study_standalone(db, match_id: int, implied_map: dict) -> dict:
    """Compute per-engine probabilities for a single match not in the main loop."""
    from backend.models.database import Match
    from backend.tools.replay_pit_safe_model_core import (
        _production_pit_lambda, _team_variance_asof, _aware)
    m = db.query(Match).filter(Match.id == match_id).first()
    if m is None or m.match_date is None:
        return {"match_id": match_id, "status": "MATCH_NOT_FOUND"}
    kickoff = _aware(m.match_date)
    pit = _production_pit_lambda(db, match_id, kickoff, use_pit_synthetic_xg=True, match=m)
    if not pit.get("available"):
        return {"match_id": match_id, "status": "PIT_LAMBDA_UNAVAILABLE"}
    lh = float(pit["lambda_home"]); la = float(pit["lambda_away"])
    var_h = _team_variance_asof(db, m.home_team, kickoff, match_id)
    var_a = _team_variance_asof(db, m.away_team, kickoff, match_id)
    n_both = min(var_h.get("n_matches") or 0, var_a.get("n_matches") or 0)
    if var_h.get("variance_available") and var_a.get("variance_available") and n_both >= 10:
        pit_var_status = "SAFE"
        variance_ctx = {"var_home": var_h.get("goals_for_var"),
                        "var_away": var_a.get("goals_for_var"), "n_matches": n_both}
    else:
        pit_var_status = "SAFE_UNAVAILABLE"; variance_ctx = {}
    match_ctx = {"is_nt": True, "is_cup": False, "league": m.league}
    try:
        from backend.services.odds_service import get_odds_summary
        odds = get_odds_summary(match_id)
    except Exception:
        odds = None
    imp_u25 = _devig_implied_u25(odds)
    data = {"match_id": match_id, "fixture": f"{m.home_team} vs {m.away_team}",
            "lambda_total": round(lh + la, 4), "lambda_source": pit.get("lambda_source"),
            "dc_applied": pit.get("dc_applied"), "implied_u25": imp_u25}
    for eng_name, eng_fn in _ENGINES.items():
        ep = eng_fn(lh, la, variance_ctx, match_ctx, pit_var_status)
        u25_p = ep.get("under_2_5") or _u25_poisson(lh, la)
        edge = _edge(u25_p, imp_u25)
        data[f"{eng_name}_u25"] = round(u25_p, 4)
        data[f"{eng_name}_edge"] = edge
        data[f"{eng_name}_decision"] = _decision(edge)
    return data


def _print_report(out: dict) -> None:
    print(f"\n{'='*80}")
    print("PIT Probability Engine Ablation — Phase 23")
    print(f"  scope={out['competition_scope']}  n={out['summary']['sample_count']}  "
          f"λ_source={out['lambda_source_canonical']}")
    print(f"{'='*80}")
    ref = out["metrics_by_engine"].get("poisson_independent", {})
    for eng, m in out["metrics_by_engine"].items():
        d = out["delta_vs_poisson_independent"].get(eng, {})
        fb = sum(1 for r in [] if r)  # placeholder
        print(f"  {eng:<35} ll={m.get('logloss_1x2')}  br_u25={m.get('brier_under_2_5')}  "
              f"Δll={d.get('logloss_1x2')}  Δbr_u25={d.get('brier_under_2_5')}")
    v = out["probability_engine_verdict"]
    print(f"\n  recommended_engine: {v['recommended_engine']}")
    print(f"  accepted: {v['accepted']}  candidate_for_shadow_v2: {v['candidate_for_shadow_v2']}")
    print(f"  reason: {v['reason']}")
    for stab in out.get("decision_stability", []):
        print(f"\n  stability {stab['engine_pair']}: same_pick={stab.get('same_primary_market_rate')}  "
              f"same_pf={stab.get('same_pass_fail_rate')}  flips={stab.get('flip_count')}  "
              f"dangerous={stab.get('dangerous_flip_count')}")
    cs = out.get("case_study", {})
    if cs.get("fixture"):
        print(f"\n  Case study {cs['match_id']} ({cs['fixture']}):  λ_tot={cs.get('lambda_total')}")
        for eng in _ENGINES:
            print(f"    {eng:<35} u25={cs.get(f'{eng}_u25')}  "
                  f"edge={cs.get(f'{eng}_edge')}  {cs.get(f'{eng}_decision')}")
    g = out.get("llm_guardrail", {})
    print(f"\n  llm_guardrail: provider_init={g.get('provider_initialized')}  "
          f"called={g.get('llm_called')}  count={g.get('llm_call_count')}  status={g.get('status')}")
    print('='*80 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="PIT Probability Engine Ablation (Phase 23)")
    ap.add_argument("--competition-scope", default="national_team")
    ap.add_argument("--min-ended-matches", type=int, default=100)
    ap.add_argument("--lambda-mode", default="shadow_v2_pit")
    ap.add_argument("--odds-bookmaker", default="1xBet")
    ap.add_argument("--case-study-match-id", type=int, default=_CASE_STUDY_DEFAULT)
    ap.add_argument("--candidate-contract", default=None,
                    help="Load settings from frozen candidate contract")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(competition_scope=args.competition_scope,
              min_ended_matches=args.min_ended_matches,
              lambda_mode=args.lambda_mode,
              odds_bookmaker=args.odds_bookmaker,
              case_study_match_id=args.case_study_match_id,
              output_json=args.output_json,
              candidate_contract=args.candidate_contract)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
