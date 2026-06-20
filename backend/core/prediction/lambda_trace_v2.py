"""
Lambda trace v2 — improved graph shadow signals.

build_lambda_trace_v2() augments the legacy lambda with 6 improved components:

  A. team_strength_v2     — xG fallback to goals/shots; reliability-aware caps
  B. venue_condition_v2   — xg_home_pm/xg_away_pm split; 0 for neutral venues
  C. fifa_ranking_v2      — points gap preferred; log saturation; NT only
  D. player_starter_v2    — aggregate from coverage + avg_rating; gated ≥50%
  E. manager_context_v2   — trace-only unless win_rate available; tiny cap ±1%
  F. odds_sanity_v2       — WARNING only, never adjusts λ; 1xBet only

Key improvements over v1:
  - team_strength_v2 does NOT disable when xG null → handles WC/NT matches
  - fifa_ranking_v2 uses FIFA points gap (soft saturation) not just rank gap
  - player_starter_v2 actually computes something (v1 always 0)
  - odds_sanity_v2 is new (v1 had no sanity check)
  - reliability-aware caps per component + hard ±15% total

Rules:
  - used_for_final_prediction=False ALWAYS
  - production_write=False ALWAYS
  - 1xBet only (no sharp/consensus wording)
  - null fields skipped, never treated as 0
  - all signals traceable and ablation-friendly
  - v1 and v2 coexist in snapshots (different keys)

Usage:
    from backend.core.prediction.lambda_trace_v2 import build_lambda_trace_v2
    trace = build_lambda_trace_v2(
        match=match,
        legacy_lambda={"home": 2.720, "away": 0.754},
        feature_snapshot={"home_stats": home_stats, "away_stats": away_stats},
        graph_data=graph_features,  # from build_prediction_features()
        odds_data=odds,             # 1xBet h2h dict (optional)
    )
"""
from __future__ import annotations

import logging
import math
from typing import Any

logger = logging.getLogger(__name__)

_TRACE_VERSION    = "lambda_trace_v2"
_ENGINE           = "simple_poisson_v1"

try:
    from backend.core.config import _NT_COMPETITIONS as _NT_COMPETITIONS  # noqa: PLC0414
except Exception:  # pragma: no cover
    _NT_COMPETITIONS: frozenset = frozenset()

# Per-component caps (fraction, not percent)
_CAP_TEAM_STR   = 0.05   # ±5%, reliability can reduce to ±2%
_CAP_VENUE      = 0.03   # ±3% (±1.5% if split apps < 3)
_CAP_FIFA       = 0.05   # ±5% (v1 was ±4%)
_CAP_PLAYER     = 0.04   # ±4% (gated by coverage)
_CAP_MANAGER    = 0.01   # ±1%
_CAP_ODDS       = 0.00   # 0% — sanity only
_CAP_TOTAL      = 0.15   # ±15% hard total

# League-average reference values for normalisation
_AVG_XG        = 1.35
_AVG_GOALS     = 1.35
_AVG_SHOTS     = 12.0
_AVG_SOT       = 4.5
_AVG_POSS      = 50.0

# Neutral tournament set (no home-venue boost)
_FULLY_NEUTRAL: frozenset[str] = frozenset({
    "FIFA World Cup", "Copa America", "EURO",
    "Africa Cup of Nations", "AFC Asian Cup", "FIFA Friendlies",
})


# ── Poisson helper ────────────────────────────────────────────────────────────

def _poisson_1x2(lam_h: float, lam_a: float, n: int = 7) -> dict:
    ph = pd = pa = 0.0
    for i in range(n):
        pi = math.exp(-lam_h) * (lam_h ** i) / math.factorial(i)
        for j in range(n):
            pj = math.exp(-lam_a) * (lam_a ** j) / math.factorial(j)
            p = pi * pj
            if i > j:
                ph += p
            elif i == j:
                pd += p
            else:
                pa += p
    tot = ph + pd + pa or 1
    return {"home_win": round(ph / tot, 4),
            "draw":     round(pd / tot, 4),
            "away_win": round(pa / tot, 4)}


def _clamp(val: float, cap: float) -> float:
    return max(-cap, min(cap, val))


# ── Component A: team_strength_v2 ─────────────────────────────────────────────

def _team_strength_v2(home_stats: dict, away_stats: dict, is_nt: bool = False) -> dict:
    """
    Attack/defense strength delta vs league average.

    Priority:
      A. xG/xGA  (sensitivity 0.10)
      B. goals    (sensitivity 0.07)
      C. shots    (sensitivity 0.04)
      D. DISABLED if no field available

    Cap scales down with low apps:
      apps >= 10: ±5%   (HIGH)
      apps >= 5:  ±4%   (MEDIUM)
      apps >= 3:  ±2.5% (LOW)
      apps > 0:   ±2%   (LOW)
      apps = 0:   DISABLED
    """
    comp = "team_strength_v2"
    h_apps = int(home_stats.get("matches_played") or 0)
    a_apps = int(away_stats.get("matches_played") or 0)
    min_apps = min(h_apps, a_apps)

    if min_apps >= 10:
        reliability, cap = "HIGH",   _CAP_TEAM_STR
    elif min_apps >= 5:
        reliability, cap = "MEDIUM", 0.04
    elif min_apps >= 3:
        reliability, cap = "LOW",    0.025
    elif min_apps > 0:
        reliability, cap = "LOW",    0.02
    else:
        return {"component": comp, "enabled": False,
                "input_mode": "DISABLED", "reliability": "NOT_AVAILABLE",
                "home_apps": h_apps, "away_apps": a_apps,
                "home_adj_pct": 0.0, "away_adj_pct": 0.0,
                "cap_pct": 0.0, "reason": "NO_STATS_AVAILABLE"}

    # Determine input mode (don't use 0 fallback for null fields)
    h_xg  = home_stats.get("xg_per_match")
    a_xg  = away_stats.get("xg_per_match")
    h_xga = home_stats.get("xga_per_match")
    a_xga = away_stats.get("xga_per_match")
    h_gf  = home_stats.get("avg_goals_for")
    a_gf  = away_stats.get("avg_goals_for")
    h_ga  = home_stats.get("avg_goals_against")
    a_ga  = away_stats.get("avg_goals_against")
    h_sh  = home_stats.get("avg_shots") or home_stats.get("sc_shots_per_match")
    a_sh  = away_stats.get("avg_shots") or away_stats.get("sc_shots_per_match")

    if h_xg is not None and a_xg is not None:
        input_mode   = "XG"
        sensitivity  = 0.10
        h_att, h_def = float(h_xg), float(h_xga) if h_xga is not None else _AVG_XG
        a_att, a_def = float(a_xg), float(a_xga) if a_xga is not None else _AVG_XG
        reason = "XG_AVAILABLE"
        avg_ref = _AVG_XG

    elif h_gf is not None and a_gf is not None:
        input_mode   = "GOALS_FALLBACK" if not (h_sh and a_sh) else "GOALS_SHOTS_FALLBACK"
        sensitivity  = 0.07
        h_att, h_def = float(h_gf), float(h_ga) if h_ga is not None else _AVG_GOALS
        a_att, a_def = float(a_gf), float(a_ga) if a_ga is not None else _AVG_GOALS
        reason = "XG_NULL_USED_GOALS_SHOTS_POSSESSION_FALLBACK"
        avg_ref = _AVG_GOALS

    elif h_sh is not None and a_sh is not None:
        input_mode   = "SHOTS_ONLY"
        sensitivity  = 0.04
        # Normalise shots to goal-units for consistent delta scale
        h_att = float(h_sh) / _AVG_SHOTS * _AVG_GOALS
        a_att = float(a_sh) / _AVG_SHOTS * _AVG_GOALS
        h_def = a_def = _AVG_GOALS  # no shot-against available → neutral
        reason = "XG_NULL_GOALS_NULL_SHOTS_ONLY"
        avg_ref = _AVG_GOALS

    else:
        return {"component": comp, "enabled": False,
                "input_mode": "DISABLED", "reliability": reliability,
                "home_apps": h_apps, "away_apps": a_apps,
                "home_adj_pct": 0.0, "away_adj_pct": 0.0,
                "cap_pct": 0.0, "reason": "INSUFFICIENT_STATS"}

    # Delta calculation:
    #   home_adj driven by home attack strength + away defensive weakness
    #   away_adj driven by away attack strength + home defensive weakness
    ref = max(avg_ref, 0.1)
    h_att_delta = (h_att - ref) / ref    # > 0 = above avg attack
    a_def_delta = (a_def - ref) / ref    # > 0 = above avg goals conceded (weak defense)
    a_att_delta = (a_att - ref) / ref
    h_def_delta = (h_def - ref) / ref

    # Blend: 60% own attack, 40% opponent defensive weakness
    h_raw = (h_att_delta * 0.60 + a_def_delta * 0.40) * sensitivity
    a_raw = (a_att_delta * 0.60 + h_def_delta * 0.40) * sensitivity

    h_adj = round(_clamp(h_raw, cap), 4)
    a_adj = round(_clamp(a_raw, cap), 4)

    return {
        "component":    comp,
        "enabled":      True,
        "input_mode":   input_mode,
        "reliability":  reliability,
        "home_apps":    h_apps,
        "away_apps":    a_apps,
        "home_att":     round(h_att, 3),
        "away_att":     round(a_att, 3),
        "home_def":     round(h_def, 3),
        "away_def":     round(a_def, 3),
        "home_adj_raw": round(h_raw, 4),
        "away_adj_raw": round(a_raw, 4),
        "home_adj_pct": h_adj,
        "away_adj_pct": a_adj,
        "cap_pct":      cap,
        "reason":       reason,
        "adjustment_pct": round((abs(h_adj) + abs(a_adj)) / 2, 4),
    }


# ── Component B: venue_condition_v2 ──────────────────────────────────────────

def _venue_condition_v2(home_stats: dict, away_stats: dict, is_neutral: bool,
                         league: str = "") -> dict:
    """
    Home/away venue performance split.
    0 adjustment for neutral venues.
    Uses xg_home_pm (for home team) and xg_away_pm (for away team).
    """
    comp = "venue_condition_v2"

    if is_neutral:
        return {
            "component": comp, "enabled": True,
            "neutral_venue": True, "adjustment_pct": 0.0,
            "home_adj_pct": 0.0, "away_adj_pct": 0.0,
            "cap_pct": _CAP_VENUE, "reason": "NEUTRAL_VENUE_NO_SPLIT",
        }

    h_adj = a_adj = 0.0
    reasons = []

    # Home team at home vs their overall
    h_xg_home   = home_stats.get("xg_home_pm")   # home team's home-xG
    h_xg_overall = home_stats.get("xg_per_match") or home_stats.get("avg_goals_for")
    h_apps_home  = home_stats.get("home_matches_played") or home_stats.get("matches_played") or 0

    # Away team away vs their overall
    a_xg_away   = away_stats.get("xg_away_pm")   # away team's away-xG
    a_xg_overall = away_stats.get("xg_per_match") or away_stats.get("avg_goals_for")
    a_apps_away  = away_stats.get("away_matches_played") or away_stats.get("matches_played") or 0

    # Cap scaled by split apps
    cap = _CAP_VENUE
    if int(h_apps_home) < 3 or int(a_apps_away) < 3:
        cap = 0.015  # ±1.5%

    # Home team's home advantage (positive = performs better at home)
    if h_xg_home is not None and h_xg_overall is not None and float(h_xg_overall) > 0.1:
        ratio_h = float(h_xg_home) / float(h_xg_overall)
        h_adj = round(_clamp((ratio_h - 1.0) * 0.08, cap), 4)
        reasons.append(f"home_xg_split_ratio_{ratio_h:.2f}")

    # Away team's away performance (negative ratio = performs worse away → suppresses away λ)
    if a_xg_away is not None and a_xg_overall is not None and float(a_xg_overall) > 0.1:
        ratio_a = float(a_xg_away) / float(a_xg_overall)
        a_adj = round(_clamp((ratio_a - 1.0) * 0.08, cap), 4)
        reasons.append(f"away_xg_split_ratio_{ratio_a:.2f}")

    enabled = bool(reasons)
    return {
        "component":   comp,
        "enabled":     enabled,
        "neutral_venue": False,
        "home_adj_pct": h_adj,
        "away_adj_pct": a_adj,
        "cap_pct":     cap,
        "apps_home_split": int(h_apps_home),
        "apps_away_split": int(a_apps_away),
        "split_available": bool(h_xg_home or a_xg_away),
        "reason": ("; ".join(reasons)) if reasons else "VENUE_SPLIT_UNAVAILABLE",
        "adjustment_pct": round((abs(h_adj) + abs(a_adj)) / 2, 4),
    }


# ── Component C: fifa_ranking_v2 ──────────────────────────────────────────────

def _fifa_ranking_v2(graph_data: dict, is_nt: bool) -> dict:
    """
    FIFA ranking / points gap for national team matches.

    Priority:
      1. points_gap normalized (soft saturation via tanh)
      2. rank_gap fallback (log saturation)
    """
    comp = "fifa_ranking_v2"

    if not is_nt:
        return {"component": comp, "enabled": False,
                "home_adj_pct": 0.0, "away_adj_pct": 0.0,
                "reason": "NOT_NATIONAL_TEAM_MATCH"}

    nt = graph_data.get("national_team_context", {})
    rank_h = nt.get("home_fifa_rank")
    rank_a = nt.get("away_fifa_rank")
    pts_h  = nt.get("home_fifa_points")
    pts_a  = nt.get("away_fifa_points")

    if rank_h is None and rank_a is None and pts_h is None and pts_a is None:
        return {"component": comp, "enabled": False,
                "home_adj_pct": 0.0, "away_adj_pct": 0.0,
                "reason": "FIFA_DATA_MISSING",
                "home_rank": None, "away_rank": None}

    cap = _CAP_FIFA

    if pts_h is not None and pts_a is not None:
        # Points gap: positive = home has more points (stronger)
        pts_gap   = float(pts_h) - float(pts_a)
        # Soft saturation: tanh(gap / 400) maps [−800, +800] to ~[−0.97, +0.97]
        # scale to cap
        raw       = math.tanh(pts_gap / 400.0) * cap
        h_adj     = round(_clamp(raw, cap), 4)
        a_adj     = round(_clamp(-raw, cap), 4)
        input_mode = "POINTS_GAP"
        reason    = "NATIONAL_TEAM_MATCH"
        pts_gap_  = round(pts_gap, 1)
        rank_gap_ = None
    elif rank_h is not None and rank_a is not None:
        # Rank gap: positive gap = home ranked lower (weaker) → negative adj for home
        rank_gap_ = int(rank_h) - int(rank_a)  # negative = home stronger
        # Log saturation: scale magnitude, sign = boost home when gap negative
        sign  = 1 if rank_gap_ < 0 else -1   # home stronger (gap<0) → +adj
        raw   = sign * math.log1p(abs(rank_gap_) / 10.0) * 0.008
        h_adj = round(_clamp(raw, cap), 4)
        a_adj = round(_clamp(-raw, cap), 4)
        input_mode = "RANK_GAP_FALLBACK"
        reason    = "NATIONAL_TEAM_MATCH"
        pts_gap_  = None
    else:
        return {"component": comp, "enabled": False,
                "home_adj_pct": 0.0, "away_adj_pct": 0.0,
                "reason": "FIFA_PARTIAL_DATA",
                "home_rank": rank_h, "away_rank": rank_a}

    return {
        "component":    comp,
        "enabled":      True,
        "input_mode":   input_mode,
        "home_rank":    rank_h,
        "away_rank":    rank_a,
        "home_points":  pts_h,
        "away_points":  pts_a,
        "points_gap":   pts_gap_,
        "rank_gap":     rank_gap_,
        "home_adj_pct": h_adj,
        "away_adj_pct": a_adj,
        "cap_pct":      cap,
        "reason":       reason,
        "adjustment_pct": round(abs(h_adj), 4),
    }


# ── Component D: player_starter_aggregate_v2 ─────────────────────────────────

def _player_starter_v2(graph_data: dict) -> dict:
    """
    Starter aggregate quality signal.

    Inputs from player_context:
      - heuristic_coverage (must be >= 0.50 to enable)
      - provider_exact_coverage
      - home/away avg_rating from PlayerStats rows
      - joined_season_stats count

    Caps:
      coverage >= 0.75: ±4%
      coverage >= 0.50: ±1% (trace-level)
      coverage < 0.50:  DISABLED
    """
    comp = "player_starter_aggregate_v2"
    pc   = graph_data.get("player_context", {})
    pred = (pc.get("prediction_stats") or {})

    cov_h = pred.get("heuristic_coverage") or 0.0
    cov_a_key = "heuristic_coverage_away"  # may not exist
    # Approximate: average if available, else single value
    cov = float(cov_h)

    if cov < 0.50:
        return {
            "component": comp, "enabled": False,
            "production_allowed": False,
            "coverage_home": cov, "coverage_away": cov,
            "home_adj_pct": 0.0, "away_adj_pct": 0.0,
            "cap_pct": 0.0,
            "reason": "COVERAGE_BELOW_50_PCT_DISABLED",
        }

    cap = _CAP_PLAYER if cov >= 0.75 else 0.01

    # If provider_exact_coverage available, use it (more reliable)
    exact_cov = pred.get("provider_exact_coverage") or 0.0
    eff_cov   = exact_cov if exact_cov > 0 else cov

    # Rating differential (from graph_data if available)
    home_ratings = pc.get("home_avg_rating")
    away_ratings = pc.get("away_avg_rating")

    has_ratings = home_ratings is not None and away_ratings is not None
    if has_ratings:
        # Rating range roughly 5.0-8.5; normalize around 6.5 mean
        h_norm = (float(home_ratings) - 6.5) / 1.5
        a_norm = (float(away_ratings) - 6.5) / 1.5
        # Positive h_norm = home players above avg → boost home λ
        h_adj = round(_clamp(h_norm * 0.02 * eff_cov, cap), 4)
        a_adj = round(_clamp(a_norm * 0.02 * eff_cov, cap), 4)
        reason = "STARTER_PROFILE_COVERAGE_OK"
    else:
        h_adj = a_adj = 0.0
        reason = "PLAYER_RATING_NOT_AVAILABLE_TRACE_ONLY"
        cap    = 0.0  # no data → adj=0, but component still active for trace

    joined = int(pred.get("joined_season_stats") or 0)

    return {
        "component":        comp,
        # enabled=True when coverage >= 0.50 (component is trace-active regardless of ratings)
        # Use adjustment_active to check whether λ is actually modified
        "enabled":          True,
        "adjustment_active": bool(h_adj != 0.0 or a_adj != 0.0),
        "production_allowed": False,
        "coverage_home":    round(cov, 3),
        "coverage_away":    round(cov, 3),
        "provider_exact_coverage": round(exact_cov, 3),
        "joined_season_stats": joined,
        "has_ratings":      has_ratings,
        "home_avg_rating":  home_ratings,
        "away_avg_rating":  away_ratings,
        "home_adj_pct":     h_adj,
        "away_adj_pct":     a_adj,
        "cap_pct":          cap,
        "reason":           reason,
        "adjustment_pct":   round((abs(h_adj) + abs(a_adj)) / 2, 4),
    }


# ── Component E: manager_context_v2 ──────────────────────────────────────────

def _manager_context_v2(graph_data: dict) -> dict:
    """
    Manager context — trace-only unless win_rate profile available.
    Max adjustment ±1% (rare; only if win_rate and tenure in profile).
    """
    comp = "manager_context_v2"
    mc   = graph_data.get("manager_context", {})
    home_mgr_data = mc.get("home") or {}
    away_mgr_data = mc.get("away") or {}

    home_mgr  = home_mgr_data.get("manager_name")
    away_mgr  = away_mgr_data.get("manager_name")
    home_prof = home_mgr_data.get("profile_available", False)
    away_prof = away_mgr_data.get("profile_available", False)
    h_wr  = home_mgr_data.get("win_rate")
    a_wr  = away_mgr_data.get("win_rate")

    h_adj = a_adj = 0.0
    input_mode = "PROFILE_BASIC"
    reason = "INSUFFICIENT_MANAGER_PERFORMANCE_FEATURES_TRACE_ONLY"

    if h_wr is not None and a_wr is not None:
        wr_delta = float(h_wr) - float(a_wr)  # +ve = home manager has better win rate
        h_adj = round(_clamp(wr_delta * _CAP_MANAGER, _CAP_MANAGER), 4)
        a_adj = round(_clamp(-wr_delta * _CAP_MANAGER, _CAP_MANAGER), 4)
        input_mode = "WIN_RATE_PROFILE"
        reason = "MANAGER_WIN_RATE_AVAILABLE"

    return {
        "component":        comp,
        "enabled":          (abs(h_adj) + abs(a_adj)) > 0,
        "production_allowed": False,
        "input_mode":       input_mode,
        "home_manager":     home_mgr,
        "away_manager":     away_mgr,
        "home_profile_available": home_prof,
        "away_profile_available": away_prof,
        "home_win_rate":    h_wr,
        "away_win_rate":    a_wr,
        "home_adj_pct":     h_adj,
        "away_adj_pct":     a_adj,
        "cap_pct":          _CAP_MANAGER,
        "reason":           reason,
        "adjustment_pct":   0.0,  # always 0 in current data state
    }


# ── Component F: odds_sanity_v2 ───────────────────────────────────────────────

def _odds_sanity_v2(shadow_h: float, shadow_a: float, odds_data: dict | None) -> dict:
    """
    1xBet implied probability sanity check.

    Never adjusts λ. Adds warnings if shadow 1x2 probs diverge > 15pp from 1xBet implied.
    1xBet only — no sharp/consensus wording.
    """
    comp = "odds_sanity_1xbet_v2"

    if not odds_data:
        return {
            "component": comp, "enabled": True,
            "adjustment_pct": 0.0, "home_adj_pct": 0.0, "away_adj_pct": 0.0,
            "reason": "SANITY_CHECK_ONLY",
            "warnings": ["NO_1XBET_ODDS_AVAILABLE"],
        }

    implied_h = odds_data.get("implied_home")
    implied_d = odds_data.get("implied_draw")
    implied_a = odds_data.get("implied_away")

    if any(v is None for v in [implied_h, implied_d, implied_a]):
        return {
            "component": comp, "enabled": True,
            "adjustment_pct": 0.0, "home_adj_pct": 0.0, "away_adj_pct": 0.0,
            "reason": "SANITY_CHECK_ONLY",
            "warnings": ["1XBET_IMPLIED_INCOMPLETE"],
        }

    shadow_probs  = _poisson_1x2(shadow_h, shadow_a)
    shadow_ph     = shadow_probs["home_win"]
    shadow_pd     = shadow_probs["draw"]
    shadow_pa     = shadow_probs["away_win"]

    warnings: list[str] = []
    _WARN_THRESH = 0.15  # 15pp

    if abs(shadow_ph - float(implied_h)) > _WARN_THRESH:
        pp = round((shadow_ph - float(implied_h)) * 100, 1)
        tag = "ABOVE" if pp > 0 else "BELOW"
        warnings.append(f"SHADOW_HOME_PROB_{abs(pp):.0f}PP_{tag}_1XBET")

    if abs(shadow_pd - float(implied_d)) > _WARN_THRESH:
        pp = round((shadow_pd - float(implied_d)) * 100, 1)
        tag = "ABOVE" if pp > 0 else "BELOW"
        warnings.append(f"SHADOW_DRAW_PROB_{abs(pp):.0f}PP_{tag}_1XBET")

    if abs(shadow_pa - float(implied_a)) > _WARN_THRESH:
        pp = round((shadow_pa - float(implied_a)) * 100, 1)
        tag = "ABOVE" if pp > 0 else "BELOW"
        warnings.append(f"SHADOW_AWAY_PROB_{abs(pp):.0f}PP_{tag}_1XBET")

    return {
        "component":     comp,
        "enabled":       True,
        "adjustment_pct": 0.0,
        "home_adj_pct":  0.0,
        "away_adj_pct":  0.0,
        "reason":        "SANITY_CHECK_ONLY",
        "shadow_probs":  shadow_probs,
        "implied_1xbet": {"home": implied_h, "draw": implied_d, "away": implied_a},
        "bookmaker":     odds_data.get("bookmaker", "1xBet"),
        "warnings":      warnings,
    }


# ── Cap aggregation ───────────────────────────────────────────────────────────

def _aggregate_adjustments(
    base_h: float, base_a: float, components: list[dict]
) -> tuple[float, float, dict, list[str]]:
    """
    Apply all component adjustments multiplicatively, then enforce hard cap.

    Returns (shadow_h, shadow_a, cap_summary, cap_warnings).
    """
    sh, sa = base_h, base_a
    raw_adj_h = raw_adj_a = 0.0
    component_caps: dict[str, dict] = {}
    warnings: list[str] = []

    for comp in components:
        name  = comp.get("component", "unknown")
        h_adj = comp.get("home_adj_pct", 0.0)
        a_adj = comp.get("away_adj_pct", 0.0)
        cap   = comp.get("cap_pct", 0.0)

        if not comp.get("enabled") or (h_adj == 0.0 and a_adj == 0.0):
            continue

        sh = sh * (1 + h_adj)
        sa = sa * (1 + a_adj)
        raw_adj_h += h_adj
        raw_adj_a += a_adj

        component_caps[name] = {
            "home_adj_pct": h_adj,
            "away_adj_pct": a_adj,
            "cap_pct": cap,
            "cap_applied": abs(h_adj) >= cap - 1e-6 or abs(a_adj) >= cap - 1e-6,
        }

    # Hard cap ±15% from base
    lo_h, hi_h = base_h * (1 - _CAP_TOTAL), base_h * (1 + _CAP_TOTAL)
    lo_a, hi_a = base_a * (1 - _CAP_TOTAL), base_a * (1 + _CAP_TOTAL)
    hard_cap_applied = False

    if sh < lo_h or sh > hi_h:
        warnings.append(f"HARD_CAP_HOME:{sh:.3f}→{max(lo_h, min(hi_h, sh)):.3f}")
        sh = max(lo_h, min(hi_h, sh))
        hard_cap_applied = True

    if sa < lo_a or sa > hi_a:
        warnings.append(f"HARD_CAP_AWAY:{sa:.3f}→{max(lo_a, min(hi_a, sa)):.3f}")
        sa = max(lo_a, min(hi_a, sa))
        hard_cap_applied = True

    cap_summary = {
        "raw_total_adj_home": round(raw_adj_h, 4),
        "raw_total_adj_away": round(raw_adj_a, 4),
        "capped_total_adj_home": round((sh - base_h) / base_h, 4) if base_h else 0.0,
        "capped_total_adj_away": round((sa - base_a) / base_a, 4) if base_a else 0.0,
        "hard_cap_applied": hard_cap_applied,
        "hard_cap_pct":     _CAP_TOTAL,
        "component_caps":   component_caps,
    }

    return round(sh, 3), round(sa, 3), cap_summary, warnings


# ── Public API ────────────────────────────────────────────────────────────────

def build_lambda_trace_v2(
    match,
    legacy_lambda: dict,
    feature_snapshot: dict,
    graph_data: dict,
    odds_data: dict | None = None,
    include_trace: bool = True,
    skip_components: frozenset[str] | set[str] = frozenset(),
) -> dict:
    """
    Build lambda trace v2 — improved graph shadow signals.

    Args:
        match:            Match ORM object (home_team, away_team, league, match_date)
        legacy_lambda:    {"home": float, "away": float} from legacy pipeline
        feature_snapshot: {"home_stats": {...}, "away_stats": {...}}
        graph_data:       from build_prediction_features() — manager, player, NT context
        odds_data:        1xBet h2h dict for sanity check (optional)
        include_trace:    include per-component detail (default True)
        skip_components:  set of component names to ablate

    Returns:
        dict with version, legacy_lambda, shadow_lambda, delta, cap_summary,
        components, warnings, used_for_final_prediction=False
    """
    gd = graph_data or {}
    fs = feature_snapshot or {}
    home_stats = fs.get("home_stats", {}) or {}
    away_stats = fs.get("away_stats", {}) or {}

    league    = getattr(match, "league", "") or ""
    is_nt     = league in (_NT_COMPETITIONS or set())
    is_neutral = league in _FULLY_NEUTRAL

    lam_h = float(legacy_lambda.get("home") or 1.3)
    lam_a = float(legacy_lambda.get("away") or 1.3)
    has_legacy = ("home" in legacy_lambda and legacy_lambda["home"] is not None)

    # ── Build all components ─────────────────────────────────────────────────
    raw_components: list[dict] = [
        _team_strength_v2(home_stats, away_stats, is_nt=is_nt),
        _venue_condition_v2(home_stats, away_stats, is_neutral=is_neutral, league=league),
        _fifa_ranking_v2(gd, is_nt=is_nt),
        _player_starter_v2(gd),
        _manager_context_v2(gd),
    ]

    # Ablation: disable flagged components
    components: list[dict] = []
    for c in raw_components:
        c = dict(c)
        c_name = c.get("component", "")
        if c_name in skip_components:
            c["enabled"]         = False
            c["ablation_skipped"] = True
            c["ablation_reason"] = f"ablation_disabled_{c_name}"
        else:
            c["ablation_skipped"] = False
        c["production_allowed"] = False
        components.append(c)

    # ── Aggregate adjustments + hard cap ─────────────────────────────────────
    shadow_h, shadow_a, cap_summary, cap_warns = _aggregate_adjustments(
        lam_h, lam_a, components)

    # ── Odds sanity (post-shadow, never adjusts λ) ────────────────────────────
    sanity = _odds_sanity_v2(shadow_h, shadow_a, odds_data)
    sanity["ablation_skipped"] = "odds_sanity_1xbet_v2" in skip_components
    sanity["production_allowed"] = False
    components.append(sanity)

    # ── All warnings ─────────────────────────────────────────────────────────
    all_warnings = list(cap_warns)
    all_warnings.extend(sanity.get("warnings", []))

    # ── Delta ────────────────────────────────────────────────────────────────
    delta_h_abs = round(shadow_h - lam_h, 4)
    delta_a_abs = round(shadow_a - lam_a, 4)
    delta_h_pct = round(delta_h_abs / lam_h, 4) if lam_h else 0.0
    delta_a_pct = round(delta_a_abs / lam_a, 4) if lam_a else 0.0

    # ── Probabilities ─────────────────────────────────────────────────────────
    legacy_probs = _poisson_1x2(lam_h, lam_a)
    shadow_probs = _poisson_1x2(shadow_h, shadow_a)

    result: dict[str, Any] = {
        "version":                "lambda_trace_v2",
        "trace_version":          _TRACE_VERSION,
        "engine":                 _ENGINE,
        "used_for_final_prediction": False,
        "production_write":       False,
        "legacy_lambda":          {"home": lam_h, "away": lam_a},
        "shadow_lambda":          {"home": shadow_h, "away": shadow_a},
        "has_legacy":             has_legacy,
        "delta": {
            "home_abs": delta_h_abs,
            "away_abs": delta_a_abs,
            "home_pct": delta_h_pct,
            "away_pct": delta_a_pct,
        },
        "hard_cap_pct":   _CAP_TOTAL,
        "cap_summary":    cap_summary,
        "warnings":       all_warnings,
        "legacy_probs":   legacy_probs,
        "shadow_probs":   shadow_probs,
    }

    if include_trace:
        result["components"] = components

    return result
