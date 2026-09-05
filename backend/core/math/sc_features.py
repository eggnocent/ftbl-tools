"""
Composite features dari Sofascore sc_* stats — quantify yang sebelumnya cuma
ditampilkan ke LLM, sekarang masuk math pipeline.

5 features (designed berdasarkan analysis_deep failure modes):

  1. DVI - Defensive Vulnerability Index
     (Errors-to-shot + errors-to-goal×3 + penalties_committed×2) / matches
     Use: boost λ_opponent kalau team prone to defensive errors
     Source: StatsPerform research — ELG correlates 0.42 dengan goals conceded

  2. SPT - Set-Piece Threat Score
     aerial_pct × crosses_pm × (1 + headed_goal_share)
     Use: BTTS/O/U boost saat set-piece-heavy team vs weak aerial defense
     Source: ~25-30% PL goals dari set-pieces (Opta)

  3. CAI - Counter-Attack Index
     fast_break_goals_pm × long_balls_pct × (1 + recovery_pm/league_avg)
     Use: Underdog AH conviction boost (Sunderland-style upset pattern)

  4. IBQ - In-Box Quality
     in_box_conv - out_box_conv × 3
     Use: λ_self refinement — clinical vs long-shot dependent

  5. TCI - Territorial Control Index
     opp_half_passes_pct - 0.5 × own_half_passes_pct + possession - 50
     Use: AH variance dampening (high TCI = lower upset risk)

Semua return raw values; kalibrasi (multiplier) di prediction_service.py.
"""
from __future__ import annotations
import logging
logger = logging.getLogger(__name__)


def _safe_get(stats: dict, key: str, default: float = 0.0) -> float:
    """Return float value, treating None/0/missing as default."""
    v = stats.get(key)
    if v is None:
        return default
    try:
        return float(v)
    except (ValueError, TypeError):
        return default


def _optional_float(stats: dict, key: str) -> float | None:
    """Return a numeric value without conflating a valid zero with missing."""
    value = stats.get(key)
    if value is None:
        return None
    try:
        number = float(value)
        return None if number != number else number
    except (ValueError, TypeError):
        return None


def _positive_float(stats: dict, key: str) -> float | None:
    value = _optional_float(stats, key)
    return value if value is not None and value > 0.0 else None


def _percentage_fraction(value: float | None) -> float | None:
    """Accept native Sofascore percentages and already-normalized legacy rows."""
    if value is None or value < 0.0 or value > 100.0:
        return None
    return value if value <= 1.0 else value / 100.0


def compute_sc_features(stats: dict | None) -> dict:
    """
    Compute 5 composite features. Returns dict with all features (None if data missing).
    """
    if not stats:
        return {"dvi": None, "spt": None, "cai": None, "ibq": None, "tci": None}

    # 1. Defensive Vulnerability Index
    # Goal-impact weighted: error-to-goal 3x, penalty 2x, error-to-shot 1x
    matches_played = _positive_float(
        stats, "sc_matches_played" if "sc_matches_played" in stats else "matches_played",
    )
    els = _optional_float(stats, "sc_errors_leading_to_shot")
    elg = _optional_float(stats, "sc_errors_leading_to_goal")
    pen_c = _optional_float(stats, "sc_penalties_committed")
    dvi_inputs = (els, elg, pen_c)
    dvi = None
    if matches_played is not None and any(value is not None for value in dvi_inputs):
        weighted_total = (els or 0.0) + (elg or 0.0) * 3 + (pen_c or 0.0) * 2
        dvi = weighted_total / matches_played

    # 2. Set-Piece Threat
    aerial = _safe_get(stats, "sc_aerial_duels_won_pct", default=50)
    crosses = _safe_get(stats, "sc_crosses_pm")
    headed_g = _safe_get(stats, "sc_headed_goals")
    total_g = max(_safe_get(stats, "goals_for", default=1), 1)
    headed_share = headed_g / total_g if total_g > 0 else 0
    spt = (aerial / 100) * crosses * (1 + headed_share) if (crosses > 0 and aerial > 0) else None

    # 3. Counter-Attack Index
    fb_goals = _optional_float(stats, "sc_fast_break_goals")
    long_share = _percentage_fraction(_optional_float(stats, "sc_long_balls_pct"))
    recovery = _optional_float(stats, "sc_ball_recovery_pm")
    cai = None
    if (
        matches_played is not None
        and fb_goals is not None
        and long_share is not None
        and recovery is not None
    ):
        fast_break_goals_pm = fb_goals / matches_played
        cai = fast_break_goals_pm * long_share * (1 + recovery / 50)

    # 4. In-Box Quality
    g_in = _safe_get(stats, "sc_goals_inside_box")
    s_in = max(_safe_get(stats, "sc_shots_inside_box", default=1), 1)
    g_out = _safe_get(stats, "sc_goals_outside_box")
    s_out = max(_safe_get(stats, "sc_shots_outside_box", default=1), 1)
    in_conv = g_in / s_in if s_in > 0 else 0
    out_conv = g_out / s_out if s_out > 0 else 0
    ibq = in_conv - out_conv * 3 if (g_in or g_out) else None

    # 5. Territorial Control Index
    opp_half = _safe_get(stats, "sc_opp_half_passes_pct", default=50)
    own_half = _safe_get(stats, "sc_own_half_passes_pct", default=50)
    possession = _safe_get(stats, "avg_possession", default=50)
    tci = opp_half - 0.5 * own_half + possession - 50 if opp_half > 0 else None

    return {
        "dvi": round(dvi, 3) if dvi is not None else None,
        "spt": round(spt, 3) if spt is not None else None,
        "cai": round(cai, 3) if cai is not None else None,
        "ibq": round(ibq, 3) if ibq is not None else None,
        "tci": round(tci, 3) if tci is not None else None,
    }


# ── Calibration constants (empirical priors, can be refined via backtest) ──

# DVI: average around 0.5 errors_pm league-wide. >1.5 = weak defense.
# λ_opponent multiplier: 1.0 + (DVI - 0.5) × 0.03  (range 0.97 - 1.10)
def dvi_lambda_factor(dvi: float | None) -> float:
    if dvi is None:
        return 1.0
    return max(0.95, min(1.10, 1.0 + (dvi - 0.5) * 0.03))


# IBQ: typical 0.05-0.15. Clinical teams 0.10-0.20.
# λ_self multiplier: 1.0 + IBQ × 0.5  (range 0.95-1.10)
def ibq_lambda_factor(ibq: float | None) -> float:
    if ibq is None:
        return 1.0
    return max(0.95, min(1.10, 1.0 + ibq * 0.5))


# SPT: typical 0.5-2.0. >2.5 = aerial threat.
# Returns BTTS_Yes prior boost (additive %)
def spt_btts_boost(spt: float | None, opp_aerial_def: float | None = None) -> float:
    if spt is None or spt < 1.5:
        return 0.0
    # Asymmetric boost: high SPT vs low opp aerial defense (< 50%)
    if opp_aerial_def is not None and opp_aerial_def < 50:
        return min(0.05, (spt - 1.5) * 0.02)  # max +5pp
    return min(0.02, (spt - 1.5) * 0.01)  # base +2pp


# CAI per-match empiris (n=1330 baris team_stats, 2026-07): median 0.10,
# p75 0.16, p90 0.24, p95 0.31, p99 0.50. Threshold lama 0.5 dikalibrasi di era
# implementasi season-total (median 2.03 — fire 78.5% tim, max-boost 62.2% =
# boost nyaris universal, bukan sinyal); pada skala per-match 0.5 ≈ p99 → boost
# mati struktural. Rekalibrasi ke intent "strong counter teams": fire ≥ p75,
# max +4pp di ≈ p95.
def cai_ah_underdog_boost(cai: float | None) -> float:
    if cai is None or cai < 0.15:
        return 0.0
    return min(0.04, (cai - 0.15) * 0.25)  # max +4pp tercapai di CAI ≈ 0.31 (p95)


# TCI: typical -10 to +20. >15 = dominant team.
# Returns AH conf adjustment for FAVOURITE side
def tci_ah_fav_boost(tci: float | None) -> float:
    if tci is None or tci < 10:
        return 0.0
    return min(0.03, (tci - 10) * 0.005)  # max +3pp conf for territorial dominance
