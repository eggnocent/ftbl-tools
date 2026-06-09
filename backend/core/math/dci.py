"""
Defensive Convergence Index (DCI) — per-match tactical equilibrium predictor.

Conceptual basis: goal events are not independent Poisson processes, they are
SOCIAL EQUILIBRIA shaped by the asymmetric utility function of both managers
(Kahneman-Tversky 1979 prospect theory applied to coaching). When two mid-table
sides face each other in a single-points-system fixture, marginal disutility of
conceding at 1-1 (loss aversion: 1pt → 0pt) far exceeds marginal utility of
scoring at 1-1 to make 2-1 (gain: 1pt → 3pt). Optimal strategy: protect the
equilibrium, accept draw, run out the clock.

Empirically this manifests as ~22% of 2.Bundesliga matches ending 1-1 vs.
Poisson prediction ~17% with mean λ_sum ≈ 2.8. DC ρ absorbs only a fraction.

DCI ∈ [0, 1] is meant to feed two corrections downstream:
    1. Tactical-Conditional Rho:     ρ_match = ρ_league + DCI × 0.10
    2. Equilibrium Score Premium:    P_O25_corr = P_O25_blend × (1 - DCI × λ_dampener)

This module is a PURE FUNCTION — no DB, no I/O. Caller assembles inputs.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class DCIResult:
    score: float                   # final DCI in [0, 1]
    components: dict               # raw per-component scores (None if missing)
    weights_used: dict             # weights actually applied (after renorm for missing)
    n_components: int              # how many components contributed


# Default weights — initial researcher prior; recalibrate with λ_dampener fit.
_DEFAULT_WEIGHTS = {
    "ppda_passivity":  0.25,
    "xg_suppression":  0.30,
    "standing_mid":    0.25,
    "h2h_low_score":   0.20,
}


def _ppda_passivity(home_ppda: Optional[float], away_ppda: Optional[float]) -> Optional[float]:
    """High PPDA = more opp passes per defensive action = passive low-block.
    PPDA < 8 = aggressive press (Klopp-style). PPDA > 14 = passive sit-back.
    Returns score [0,1] or None if both missing.
    """
    vals = [v for v in (home_ppda, away_ppda) if v is not None and v > 0]
    if not vals:
        return None
    mean_ppda = sum(vals) / len(vals)
    return max(0.0, min(1.0, (mean_ppda - 8.0) / 8.0))


def _xg_suppression(
    home_xg_home_pm: Optional[float],
    away_xg_away_pm: Optional[float],
    fallback_gf_home: Optional[float] = None,
    fallback_gf_away: Optional[float] = None,
) -> Optional[float]:
    """Low expected attacking output of the matchup.
    Uses venue-relevant xG (home's home xG + away's away xG). Falls back to raw
    goals-for if xG unavailable.
    Combined ≥ 3.0 = high-scoring matchup (DCI=0). Combined ≤ 1.5 = suppressed (DCI=1).
    """
    h = home_xg_home_pm if home_xg_home_pm is not None else fallback_gf_home
    a = away_xg_away_pm if away_xg_away_pm is not None else fallback_gf_away
    if h is None or a is None:
        return None
    combined = float(h) + float(a)
    return max(0.0, min(1.0, (3.0 - combined) / 1.5))


def _standing_mid(
    home_position: Optional[int],
    away_position: Optional[int],
    league_size: Optional[int],
) -> Optional[float]:
    """Non-top × non-top battle.

    Defensive equilibrium (Kahneman-Tversky 1979) emerges in TWO regimes:
      - Mid-table fixtures: low-urgency, draw is acceptable for both.
      - Bottom-table fixtures: survival mode, NOT LOSING is the priority.
    Both share the property that NEITHER team is a top attacker forcing the
    game open. Top-3 sides break the equilibrium because their cost of
    drawing (vs winning) is high — they push for goals.

    Score: 1.0 if both teams outside top quartile (q ≥ 0.30),
           0.5 if one team outside top quartile,
           0.0 if both in top quartile (top-vs-top: separate dynamic).
    """
    if home_position is None or away_position is None or not league_size or league_size < 8:
        return None

    def is_non_top(pos: int) -> bool:
        return (pos / league_size) >= 0.30  # outside top 30%

    h_nt = is_non_top(home_position)
    a_nt = is_non_top(away_position)
    if h_nt and a_nt:
        return 1.0
    if h_nt or a_nt:
        return 0.5
    return 0.0


def _h2h_low_score(h2h: list[dict]) -> Optional[float]:
    """Rate of H2H matches with total ≤ 2. Neutral prior 0.5 if n < 3."""
    if not h2h:
        return 0.5
    totals = [
        (m.get("home_score") or 0) + (m.get("away_score") or 0)
        for m in h2h
        if m.get("home_score") is not None and m.get("away_score") is not None
    ]
    if len(totals) < 3:
        return 0.5
    low_rate = sum(1 for t in totals if t <= 2) / len(totals)
    return max(0.0, min(1.0, low_rate))


def compute_dci(
    *,
    home_ppda: Optional[float] = None,
    away_ppda: Optional[float] = None,
    home_xg_home_pm: Optional[float] = None,
    away_xg_away_pm: Optional[float] = None,
    home_gf_pm: Optional[float] = None,
    away_gf_pm: Optional[float] = None,
    home_position: Optional[int] = None,
    away_position: Optional[int] = None,
    league_size: Optional[int] = None,
    h2h: Optional[list[dict]] = None,
    weights: Optional[dict] = None,
) -> DCIResult:
    """Compute Defensive Convergence Index ∈ [0, 1].

    Higher DCI → match is structurally biased toward low-scoring equilibrium
    outcomes (1-1, 1-0, 0-1, 0-0) beyond what mean-Poisson + DC ρ predict.

    Components default-weighted; missing components are skipped and remaining
    weights re-normalized. Returns DCIResult with full breakdown for logging.
    """
    weights = weights or _DEFAULT_WEIGHTS

    components = {
        "ppda_passivity":  _ppda_passivity(home_ppda, away_ppda),
        "xg_suppression":  _xg_suppression(
            home_xg_home_pm, away_xg_away_pm, home_gf_pm, away_gf_pm
        ),
        "standing_mid":    _standing_mid(home_position, away_position, league_size),
        "h2h_low_score":   _h2h_low_score(h2h or []),
    }

    # Renormalize weights over present components.
    present = {k: v for k, v in components.items() if v is not None}
    if not present:
        return DCIResult(score=0.0, components=components, weights_used={}, n_components=0)

    w_total = sum(weights[k] for k in present)
    weights_used = {k: weights[k] / w_total for k in present}
    score = sum(present[k] * weights_used[k] for k in present)

    return DCIResult(
        score=round(score, 4),
        components={k: (round(v, 3) if v is not None else None) for k, v in components.items()},
        weights_used={k: round(w, 3) for k, w in weights_used.items()},
        n_components=len(present),
    )
