"""
Shadow probability engine v2.

Uses production NB/Poisson blend + Dixon-Coles correction (core/math/ensemble.py).
Shadow-only — never used for final prediction or market selection.

Label: engine = "shadow_probability_engine_v2"
"""
from __future__ import annotations

import math
import logging

logger = logging.getLogger(__name__)

_ENGINE = "shadow_probability_engine_v2"
_MAX_GOALS = 7
_SANITY_TOL = 0.015        # sum-to-1 tolerance (matrix truncation)
_EXTREME_VAR_MULT = 5.0    # var > 5×mean → flag as extreme
_BTTS_SHIFT_WARN_PP = 0.08 # BTTS shift vs Poisson baseline above this → warning


# ── Helpers ───────────────────────────────────────────────────────────────────

def _poisson_pmf(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _poisson_btts(lam_h: float, lam_a: float) -> float:
    """Poisson-independence BTTS yes = P(H≥1) × P(A≥1)."""
    ph0 = math.exp(-lam_h) if lam_h > 0 else 1.0
    pa0 = math.exp(-lam_a) if lam_a > 0 else 1.0
    return round((1.0 - ph0) * (1.0 - pa0), 4)


def _resolve_dc_rho(is_cup: bool, is_nt: bool, league: str | None) -> tuple[float, str, str, bool, str | None]:
    """Return (rho, competition_key, source, fallback_used, fallback_reason).

    Replicates ensemble.py rho resolution for diagnostic purposes only.
    Does not influence any prediction — shadow diagnostic only.
    """
    from backend.core.config import DC_RHO_DEFAULT, DC_RHO_CUP_DEFAULT
    fallback_reason: str | None = None
    try:
        from backend.core.math.dc_fit import load_dc_rho
        rho_league, rho_cup = load_dc_rho()
        rho_source = "dc_rho_json"
        fallback_used = False
    except Exception as e:
        rho_league, rho_cup = DC_RHO_DEFAULT, DC_RHO_CUP_DEFAULT
        rho_source = "dc_rho_config_fallback"
        fallback_used = True
        fallback_reason = str(e)

    if is_nt:
        from backend.core.config import DC_RHO_NT_DEFAULT
        return DC_RHO_NT_DEFAULT, "nt", "dc_rho_config", False, None
    if league:
        from backend.core.config import DC_RHO_UEFA_CLUB
        if league in DC_RHO_UEFA_CLUB:
            return DC_RHO_UEFA_CLUB[league], f"UEFA_{league}", "dc_rho_config", False, None
        elif is_cup:
            return rho_cup, "cup", rho_source, fallback_used, fallback_reason
        else:
            return rho_league, "league", rho_source, fallback_used, fallback_reason
    if is_cup:
        return rho_cup, "cup", rho_source, fallback_used, fallback_reason
    return rho_league, "league", rho_source, fallback_used, fallback_reason


def _truncation_mass(lam_h: float, lam_a: float, max_goals: int = _MAX_GOALS) -> float:
    """Probability mass outside max_goals×max_goals Poisson grid."""
    inside = sum(
        _poisson_pmf(h, lam_h) * _poisson_pmf(a, lam_a)
        for h in range(max_goals)
        for a in range(max_goals)
    )
    return round(max(0.0, 1.0 - inside), 6)


def _sanity_check(probs: dict[str, float], label: str, warnings: list[str]) -> None:
    total = sum(probs.values())
    if abs(total - 1.0) > _SANITY_TOL:
        warnings.append(f"SANITY_{label.upper()}_SUM={round(total, 4)}_EXPECTED_1.0")
    for k, v in probs.items():
        if v < -_SANITY_TOL:
            warnings.append(f"SANITY_NEGATIVE_{label.upper()}_{k}={round(v, 6)}")
        if v > 1.0 + _SANITY_TOL:
            warnings.append(f"SANITY_ABOVE_1_{label.upper()}_{k}={round(v, 6)}")


def _ou_totals(ou_table: dict, ou_lines: list[float]) -> dict[str, float]:
    """Extract over/under probs for requested lines. Returns flat dict."""
    totals: dict[str, float] = {}
    for line in ou_lines:
        key = str(float(line))
        over_pct = ou_table.get(key)
        if over_pct is None:
            continue
        over_p  = round(over_pct / 100, 4)
        under_p = round(1.0 - over_p, 4)
        # Label: "2.5" → "over_2_5" / "under_2_5"
        label = f"{line:.1f}".replace(".", "_")
        totals[f"over_{label}"]  = over_p
        totals[f"under_{label}"] = under_p
    return totals


# ── Public API ────────────────────────────────────────────────────────────────

def build_shadow_probabilities_v2(
    lambda_home: float,
    lambda_away: float,
    match_context: dict | None = None,
    variance_context: dict | None = None,
    dc_context: dict | None = None,
    market_lines: dict | None = None,
) -> dict:
    """
    Compute shadow market probabilities using NB/Poisson blend + Dixon-Coles.

    Reuses production math from core/math/ensemble.py — shadow-only wrapper.
    No DB writes. No LLM. No production market selection.

    Args:
        lambda_home, lambda_away: expected goals (from legacy or shadow λ trace)
        match_context: {is_cup, is_nt, league} — controls NB weight + DC rho selection
        variance_context: {var_home, var_away, n_matches} — activates NB if available
        dc_context: {rho_override} — explicit rho (not yet passed through; noted in metadata)
        market_lines: {ou_lines: [1.5, 2.5, 3.5]} — totals lines to expose
    """
    from backend.core.math.ensemble import _compute_ensemble_markets

    warnings: list[str] = []
    ctx = match_context or {}
    var = variance_context or {}

    is_cup = bool(ctx.get("is_cup", False))
    is_nt  = bool(ctx.get("is_nt", False))
    league = ctx.get("league") or None

    var_home  = var.get("var_home")
    var_away  = var.get("var_away")
    n_matches = var.get("n_matches")

    # dc_context: rho_override not passed through (ensemble loads dc_rho.json internally)
    # Record in metadata if caller provided one.
    rho_override = (dc_context or {}).get("rho_override")

    # ── Variance diagnostics ──────────────────────────────────────────────────
    var_valid = (
        var_home is not None and var_home > 0
        and var_away is not None and var_away > 0
        and (n_matches is None or n_matches >= 10)
    )
    var_fallback_reason: str | None = None
    if var_home is None and var_away is None:
        var_fallback_reason = "no_variance_context"
    elif n_matches is not None and n_matches < 10:
        var_fallback_reason = f"n_matches={n_matches}_lt_10"
    elif var_home is not None and var_away is not None:
        if var_home <= 0 or var_away <= 0:
            var_fallback_reason = "variance_lte_zero"
        # NB params check (var <= mean → NB not applicable, Poisson is correct)
        elif (lambda_home > 0 and var_home is not None and var_home <= lambda_home) or \
             (lambda_away > 0 and var_away is not None and var_away <= lambda_away):
            var_fallback_reason = "variance_lte_mean_underdispersed"

    # Extreme variance guard
    if var_home is not None and lambda_home > 0 and var_home > _EXTREME_VAR_MULT * lambda_home:
        warnings.append(f"VARIANCE_EXTREME_HOME_var={round(var_home,3)}_gt_{_EXTREME_VAR_MULT}x_mean={round(lambda_home,3)}")
    if var_away is not None and lambda_away > 0 and var_away > _EXTREME_VAR_MULT * lambda_away:
        warnings.append(f"VARIANCE_EXTREME_AWAY_var={round(var_away,3)}_gt_{_EXTREME_VAR_MULT}x_mean={round(lambda_away,3)}")

    # ── NB params diagnostic ──────────────────────────────────────────────────
    nb_params_out: dict | None = None
    if var_home is not None and var_away is not None:
        from backend.core.math.poisson import _nb_params as _nbp
        _nbh = _nbp(lambda_home, var_home)
        _nba = _nbp(lambda_away, var_away)
        if _nbh and _nba:
            nb_params_out = {
                "home_r": round(_nbh[0], 4), "home_p": round(_nbh[1], 4),
                "away_r": round(_nba[0], 4), "away_p": round(_nba[1], 4),
            }

    # ── DC rho diagnostic (shadow audit only, does not affect ensemble call) ──
    _dc_rho, _dc_comp_key, _dc_source, _dc_fallback, _dc_fb_reason = _resolve_dc_rho(
        is_cup=is_cup, is_nt=is_nt, league=league
    )

    # ── Run production ensemble math (shadow-only call, no DB write) ──
    ens = _compute_ensemble_markets(
        lam_home=lambda_home,
        lam_away=lambda_away,
        var_home=var_home,
        var_away=var_away,
        is_cup=is_cup,
        is_nt=is_nt,
        n_matches=n_matches,
        match_league=league,
    )

    model_used   = ens.get("model_used", "Poisson+DixonColes")
    distribution = "nb_poisson_blend" if "NegBinomial" in model_used else "poisson_only"
    correction   = "dixon_coles"
    fallback     = None if distribution == "nb_poisson_blend" else "nb_unavailable_poisson_fallback"

    if distribution == "poisson_only":
        if var_home is None and var_away is None:
            warnings.append("NO_VARIANCE_CONTEXT_NB_FALLBACK_POISSON")
        elif n_matches is not None and n_matches < 10:
            warnings.append(f"N_MATCHES_TOO_LOW_NB_DISABLED_n={n_matches}")

    # ── 1x2 ──
    p1x2  = ens["p1x2"]
    home_p = round(p1x2["home"] / 100, 4)
    draw_p = round(p1x2["draw"] / 100, 4)
    away_p = round(p1x2["away"] / 100, 4)
    _sanity_check({"home": home_p, "draw": draw_p, "away": away_p}, "1x2", warnings)

    # ── Totals ──
    ou_lines_req = (market_lines or {}).get("ou_lines", [1.5, 2.5, 3.5])
    totals = _ou_totals(ens["ou_table"], ou_lines_req)
    # Sanity check each line
    for line in ou_lines_req:
        label = f"{line:.1f}".replace(".", "_")
        ok = totals.get(f"over_{label}")
        uk = totals.get(f"under_{label}")
        if ok is not None and uk is not None:
            _sanity_check({f"over_{label}": ok, f"under_{label}": uk},
                          f"ou_{label}", warnings)

    # ── BTTS ──
    btts  = ens["p_btts"]
    yes_p = round(btts["yes"] / 100, 4)
    no_p  = round(btts["no"]  / 100, 4)
    _sanity_check({"yes": yes_p, "no": no_p}, "btts", warnings)

    # BTTS shift vs Poisson independence baseline
    _poisson_btts_baseline = _poisson_btts(lambda_home, lambda_away)
    _btts_shift = round(abs(yes_p - _poisson_btts_baseline), 4)
    if _btts_shift > _BTTS_SHIFT_WARN_PP:
        warnings.append(
            f"BTTS_SHIFT_GT_{int(_BTTS_SHIFT_WARN_PP*100)}PP_REQUIRES_VARIANCE_REVIEW"
            f"_shift={round(_btts_shift*100,1)}pp_ensemble={round(yes_p*100,1)}"
            f"%_poisson={round(_poisson_btts_baseline*100,1)}%"
        )

    # ── AH proxy — from ensemble ah_table ──
    ah_table = ens.get("ah_table", {})
    home_m05_pct = ah_table.get("-0.50", 50.0)
    home_0_pct   = ah_table.get("+0.00", 50.0)
    ah_proxy = {
        "home_-0_5": round(home_m05_pct / 100, 4),
        "away_+0_5": round(1.0 - home_m05_pct / 100, 4),
        "home_0":    round(home_0_pct / 100, 4),
        "away_0":    round(1.0 - home_0_pct / 100, 4),
    }

    # ── Score matrix (top 8) ──
    score_matrix = {
        entry["score"]: round(entry["prob_pct"] / 100, 6)
        for entry in (ens.get("top_scores") or [])
    }

    # ── Truncation metadata ──
    trunc = _truncation_mass(lambda_home, lambda_away, _MAX_GOALS)

    return {
        "engine": _ENGINE,
        "used_for_final_prediction": False,
        "production_write": False,
        "lambda": {
            "home": round(lambda_home, 3),
            "away": round(lambda_away, 3),
        },
        "score_matrix": score_matrix,
        "margin_distribution": ens.get("margin_distribution", {}),
        "markets": {
            "1x2": {
                "home": home_p,
                "draw": draw_p,
                "away": away_p,
            },
            "totals": totals,
            "btts": {
                "yes": yes_p,
                "no":  no_p,
            },
            "ah_proxy": ah_proxy,
        },
        "variance_context": {
            "available":       var_home is not None and var_away is not None,
            "var_home":        var_home,
            "var_away":        var_away,
            "home_mean":       round(lambda_home, 3),
            "away_mean":       round(lambda_away, 3),
            "n_matches":       n_matches,
            "source":          "TeamStats.var_goals_overall_or_home_away",
            "valid":           var_valid,
            "fallback_reason": var_fallback_reason,
        },
        "nb_params": nb_params_out,
        "dc_context": {
            "enabled":          True,
            "rho":              round(_dc_rho, 4),
            "rho_source":       _dc_source,
            "competition_key":  _dc_comp_key,
            "fallback_used":    _dc_fallback,
            "fallback_reason":  _dc_fb_reason,
        },
        "btts_diagnostics": {
            "ensemble_btts_yes":  round(yes_p, 4),
            "poisson_btts_yes":   _poisson_btts_baseline,
            "shift_pp":           round(_btts_shift * 100, 2),
            "shift_flag":         _btts_shift > _BTTS_SHIFT_WARN_PP,
        },
        "metadata": {
            "matrix_size":   f"{_MAX_GOALS}x{_MAX_GOALS}",
            "correction":    correction,
            "distribution":  distribution,
            "model_used":    model_used,
            "fallback":      fallback,
            "rho_source":    _dc_source if rho_override is None else "caller_override_not_applied",
            "truncation_mass":              trunc,
            "matrix_sum_before_normalization": round(1.0 - trunc, 6),
            "margin_surface": "full_score_matrix",
            "normalized": True,
            "calibration": {
                "applied": False,
                "reason": "NO_VALIDATED_FORWARD_SAMPLE_YET",
                "future_supported": ["platt", "isotonic"],
            },
        },
        "warnings": warnings,
    }
