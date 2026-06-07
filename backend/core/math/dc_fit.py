"""
Dixon-Coles rho fitting dari historical match data.

Fits the correlation parameter rho via MLE, maximizing:
  L(rho) = Σ log[ P(h|λ_h) × P(a|λ_a) × τ(h, a, λ_h, λ_a, rho) ]

where τ is the Dixon-Coles low-score correction for {0-0, 1-0, 0-1, 1-1}.

Result persisted to dc_rho.json at project root.
Reload via load_dc_rho() — called at startup of poisson.py and ensemble.py.
"""
from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path

from backend.scraper.espn import canonical_season

logger = logging.getLogger(__name__)

_DC_RHO_PATH = Path(__file__).resolve().parents[3] / "dc_rho.json"
_MIN_SAMPLES = 50  # rho fitting butuh cukup low-scoring matches untuk reliable estimate


def load_dc_rho() -> tuple[float, float]:
    """
    Load fitted rho values from dc_rho.json.
    Returns (rho_league, rho_cup).
    Falls back to defaults from config if file not found.
    """
    from backend.core.config import DC_RHO_DEFAULT, DC_RHO_CUP_DEFAULT
    if _DC_RHO_PATH.exists():
        try:
            data = json.loads(_DC_RHO_PATH.read_text())
            rho_l = float(data.get("rho_league", DC_RHO_DEFAULT))
            rho_c = float(data.get("rho_cup", DC_RHO_CUP_DEFAULT))
            logger.debug(f"[DC] Loaded rho from {_DC_RHO_PATH}: league={rho_l} cup={rho_c}")
            return rho_l, rho_c
        except Exception as e:
            logger.warning(f"[DC] Could not load dc_rho.json: {e} — using defaults")
    from backend.core.config import DC_RHO_DEFAULT, DC_RHO_CUP_DEFAULT
    return DC_RHO_DEFAULT, DC_RHO_CUP_DEFAULT


def _dc_log_likelihood(rho: float, samples: list[tuple]) -> float:
    """
    Negative log-likelihood for Dixon-Coles correction.
    samples: list of (h, a, lam_h, lam_a) — goals and expected goals per match.
    Returns negative LL (for minimization).
    """
    from .poisson import _poisson_prob

    nll = 0.0
    for h, a, lam_h, lam_a in samples:
        p_h = _poisson_prob(h, lam_h)
        p_a = _poisson_prob(a, lam_a)

        # Dixon-Coles tau for low-scoring cells
        if h == 0 and a == 0:
            tau = 1.0 - lam_h * lam_a * rho
        elif h == 1 and a == 0:
            tau = 1.0 + lam_a * rho
        elif h == 0 and a == 1:
            tau = 1.0 + lam_h * rho
        elif h == 1 and a == 1:
            tau = 1.0 - rho
        else:
            tau = 1.0

        # Guard: tau must be positive
        joint = p_h * p_a * max(tau, 1e-10)
        if joint > 0:
            nll -= math.log(joint)
        else:
            nll += 20.0  # penalize invalid rho

    return nll


def fit_dc_rho(db, cutoff_date=None, season: str | None = None) -> dict:
    """
    Fit Dixon-Coles rho from finished matches in DB.

    Uses lambda = average goals per match (xg_per_match if available, else avg_goals_for)
    as a proxy for expected goals at time of match. This is a simplification —
    for full DC fitting you'd need team-level attack/defense parameters per match.

    cutoff_date: if provided, only use matches before this date (train set).
    Returns dict with fitted rho values + metadata.
    """
    try:
        from scipy.optimize import minimize_scalar
    except ImportError:
        logger.error("[DC fit] scipy not installed")
        return {"error": "scipy not installed"}

    from backend.models.database import Match, TeamStats

    match_filter = [
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
    ]
    if cutoff_date is not None:
        match_filter.append(Match.match_date < cutoff_date)

    matches = db.query(Match).filter(*match_filter).all()
    logger.info(f"[DC fit] {len(matches)} finished matches found")

    if len(matches) < _MIN_SAMPLES:
        logger.warning(f"[DC fit] Only {len(matches)} matches (< {_MIN_SAMPLES}), keeping current rho")
        rho_l, rho_c = load_dc_rho()
        return {"rho_league": rho_l, "rho_cup": rho_c, "note": f"insufficient data ({len(matches)} < {_MIN_SAMPLES})"}

    def _get_lambda(team_name: str, league: str) -> float | None:
        base = db.query(TeamStats).filter(
            TeamStats.team_name == team_name, TeamStats.league == league
        )
        s = season or canonical_season(league)
        ts = base.filter(TeamStats.season == s).first()
        if ts is None:  # fallback (NT / season belum di-scrape)
            ts = base.order_by(TeamStats.matches_played.desc()).first()
        if not ts:
            return None
        return (
            ts.xg_per_match or
            ts.avg_goals_for or
            None
        )

    from backend.core.config import _UEFA_COMPETITIONS, _DOMESTIC_CUPS
    _cup_leagues: set = _UEFA_COMPETITIONS | _DOMESTIC_CUPS

    league_samples: list[tuple] = []
    cup_samples: list[tuple] = []

    for m in matches:
        lam_h = _get_lambda(m.home_team, m.league)
        lam_a = _get_lambda(m.away_team, m.league)
        if lam_h is None or lam_a is None or lam_h <= 0 or lam_a <= 0:
            continue

        sample = (int(m.home_score), int(m.away_score), float(lam_h), float(lam_a))
        if m.league in _cup_leagues:
            cup_samples.append(sample)
        else:
            league_samples.append(sample)

    logger.info(f"[DC fit] {len(league_samples)} league samples, {len(cup_samples)} cup samples")

    results = {}

    # Fit league rho
    if len(league_samples) >= _MIN_SAMPLES:
        res = minimize_scalar(
            lambda rho: _dc_log_likelihood(rho, league_samples),
            bounds=(-0.1, 0.20),
            method="bounded",
        )
        rho_league = round(float(res.x), 4)
        logger.info(f"[DC fit] League rho fitted: {rho_league} (n={len(league_samples)})")
        results["rho_league"] = rho_league
        results["n_league"] = len(league_samples)
    else:
        from backend.core.config import DC_RHO_DEFAULT
        rho_league = DC_RHO_DEFAULT
        logger.warning(f"[DC fit] Not enough league samples ({len(league_samples)}), using default {rho_league}")
        results["rho_league"] = rho_league
        results["n_league"] = len(league_samples)
        results["note_league"] = f"insufficient data ({len(league_samples)} < {_MIN_SAMPLES})"

    # Fit cup rho (or fallback to league rho + offset)
    if len(cup_samples) >= _MIN_SAMPLES:
        res_cup = minimize_scalar(
            lambda rho: _dc_log_likelihood(rho, cup_samples),
            bounds=(-0.1, 0.25),
            method="bounded",
        )
        rho_cup = round(float(res_cup.x), 4)
        logger.info(f"[DC fit] Cup rho fitted: {rho_cup} (n={len(cup_samples)})")
        results["rho_cup"] = rho_cup
        results["n_cup"] = len(cup_samples)
    else:
        from backend.core.config import DC_RHO_CUP_DEFAULT
        # Not enough cup data — use league rho + empirical 0.06 offset
        rho_cup = round(min(rho_league + 0.06, DC_RHO_CUP_DEFAULT), 4)
        logger.warning(f"[DC fit] Not enough cup samples ({len(cup_samples)}), using {rho_cup}")
        results["rho_cup"] = rho_cup
        results["n_cup"] = len(cup_samples)
        results["note_cup"] = f"insufficient data ({len(cup_samples)} < {_MIN_SAMPLES})"

    results["fitted_at"] = __import__("datetime").datetime.utcnow().isoformat()
    if cutoff_date:
        results["cutoff_date"] = cutoff_date.isoformat()

    # Persist
    _DC_RHO_PATH.write_text(json.dumps(results, indent=2))
    logger.info(f"[DC fit] Saved to {_DC_RHO_PATH}: {results}")
    return results
