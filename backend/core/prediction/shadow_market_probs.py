"""
Shadow market probability engine — simple Poisson v1.

Label: shadow_probability_engine = "simple_poisson_v1"
NOT used for market selection. NOT equivalent to production ensemble
(production uses NB 65%/Poisson 35% + Dixon-Coles tau correction).

Used exclusively for audit/ablation of graph shadow lambda.
"""
from __future__ import annotations

import math

_ENGINE = "simple_poisson_v1"
_MAX_GOALS = 7


def _pmf(lam: float, k: int) -> float:
    """Poisson PMF P(X=k | λ)."""
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _score_matrix(lam_h: float, lam_a: float) -> list[list[float]]:
    """Return 7×7 score probability matrix P[i][j] = P(home=i, away=j)."""
    mat = [[_pmf(lam_h, i) * _pmf(lam_a, j)
            for j in range(_MAX_GOALS)]
           for i in range(_MAX_GOALS)]
    # Normalise truncation residual
    total = sum(mat[i][j] for i in range(_MAX_GOALS) for j in range(_MAX_GOALS))
    if total > 0:
        mat = [[mat[i][j] / total for j in range(_MAX_GOALS)] for i in range(_MAX_GOALS)]
    return mat


def compute_full_shadow_markets(lam_h: float, lam_a: float) -> dict:
    """Compute all shadow market probabilities from a Poisson score matrix.

    Returns a dict with:
      engine, 1x2, totals, btts, ah_proxy
    All probabilities are from simple Poisson — not for production use.
    """
    mat = _score_matrix(lam_h, lam_a)

    # 1x2
    p_home = sum(mat[i][j] for i in range(_MAX_GOALS) for j in range(_MAX_GOALS) if i > j)
    p_draw = sum(mat[i][j] for i in range(_MAX_GOALS) for j in range(_MAX_GOALS) if i == j)
    p_away = sum(mat[i][j] for i in range(_MAX_GOALS) for j in range(_MAX_GOALS) if i < j)

    # Totals: P(home+away > N)
    def _p_over(n: float) -> float:
        threshold = int(n) + 1  # integer threshold for over n.5 lines
        return sum(mat[i][j] for i in range(_MAX_GOALS) for j in range(_MAX_GOALS)
                   if i + j >= threshold)

    # AH proxy — full win probability (no push correction, not for production)
    def _p_ah(handicap: float, side: str) -> float:
        """P(side wins after applying handicap). Approximate, no quarter-ball averaging."""
        results = []
        for i in range(_MAX_GOALS):
            for j in range(_MAX_GOALS):
                p = mat[i][j]
                if side == "home":
                    margin = i + handicap - j
                else:
                    margin = j - handicap - i
                if margin > 0:
                    results.append(p)
        return sum(results)

    # BTTS: both teams score ≥1
    p_btts_yes = sum(mat[i][j] for i in range(_MAX_GOALS) for j in range(_MAX_GOALS)
                     if i >= 1 and j >= 1)
    p_btts_no = 1.0 - p_btts_yes

    return {
        "engine": _ENGINE,
        "not_used_for_market_selection": True,
        "lambda_home": round(lam_h, 3),
        "lambda_away": round(lam_a, 3),
        "1x2": {
            "home_win": round(p_home, 4),
            "draw":     round(p_draw, 4),
            "away_win": round(p_away, 4),
        },
        "totals": {
            "over_1_5": round(_p_over(1.5), 4),
            "over_2_5": round(_p_over(2.5), 4),
            "over_3_5": round(_p_over(3.5), 4),
            "under_2_5": round(1 - _p_over(2.5), 4),
        },
        "btts": {
            "yes": round(p_btts_yes, 4),
            "no":  round(p_btts_no,  4),
        },
        "ah_proxy": {
            "note": "full_win_only_no_push_correction_not_for_production",
            "home_minus_0_5": round(_p_ah(-0.5, "home"), 4),
            "away_plus_0_5":  round(_p_ah(+0.5, "away"), 4),
            "home_0":         round(_p_ah(0.0,  "home"), 4),
            "away_0":         round(_p_ah(0.0,  "away"), 4),
        },
    }


def market_delta(legacy: dict, shadow: dict) -> dict:
    """Compute per-market delta (shadow − legacy). Returns flattened dict."""
    out: dict[str, float | None] = {}
    for mkt in ("1x2", "totals", "btts"):
        lg = legacy.get(mkt, {}) or {}
        sh = shadow.get(mkt, {}) or {}
        for key in set(list(lg.keys()) + list(sh.keys())):
            if key in ("note",):
                continue
            lv = lg.get(key)
            sv = sh.get(key)
            if isinstance(lv, (int, float)) and isinstance(sv, (int, float)):
                out[f"{mkt}.{key}"] = round(sv - lv, 4)
            else:
                out[f"{mkt}.{key}"] = None
    # AH proxy delta
    for key in ("home_minus_0_5", "away_plus_0_5", "home_0", "away_0"):
        lv = (legacy.get("ah_proxy") or {}).get(key)
        sv = (shadow.get("ah_proxy") or {}).get(key)
        if isinstance(lv, (int, float)) and isinstance(sv, (int, float)):
            out[f"ah_proxy.{key}"] = round(sv - lv, 4)
    return out
