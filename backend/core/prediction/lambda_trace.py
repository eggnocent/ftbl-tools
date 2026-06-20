"""
Lambda trace + graph shadow adjustment (Phase 2 — shadow only).

build_lambda_trace() reads graph_features_v1 (already built by feature_builder.py)
and computes a shadow lambda alongside the legacy lambda. The shadow lambda is
NEVER used for the final prediction — it exists for audit and future calibration.

Components:
  A. team_strength_signal   — xG/xGA delta adjustment (cap ±5%)
  B. venue_condition_signal — home/away venue boost (cap ±3%)
  C. fifa_ranking_signal    — NT rank gap prior (cap ±4%)
  D. manager_context_signal — trace-only, no λ adjustment
  E. player_shadow_signal   — trace-only, no λ adjustment (shadow mode)

Total hard cap: ±15% from legacy.
"""
from __future__ import annotations

import logging
import math
import os
from typing import Any

logger = logging.getLogger(__name__)

# ── Hard caps ────────────────────────────────────────────────────────────────
_CAP_TEAM_STRENGTH = 0.05   # ±5% per component
_CAP_VENUE         = 0.03   # ±3%
_CAP_FIFA          = 0.04   # ±4%
_CAP_TOTAL         = 0.15   # ±15% total shadow delta

# ── FIFA rank tier helper ─────────────────────────────────────────────────────
def _rank_gap_adjustment(rank_home: int | None, rank_away: int | None) -> tuple[float, float]:
    """Return (home_adj_pct, away_adj_pct) from FIFA rank gap.

    Lower rank = better. Gap = home − away. Negative gap = home is stronger.
    Scale: each 10 rank points ≈ 0.5% adjustment, capped at ±_CAP_FIFA.
    """
    if rank_home is None or rank_away is None:
        return 0.0, 0.0
    gap = rank_home - rank_away  # negative = home stronger
    raw = -gap * 0.0005          # ±0.5pp per 10 ranks
    adj = max(-_CAP_FIFA, min(_CAP_FIFA, raw))
    return round(adj, 4), round(-adj, 4)


# ── Component builders ────────────────────────────────────────────────────────

def _team_strength_component(gf: dict) -> dict:
    """Component A: xG/xGA delta from team_strength section."""
    ts = gf.get("team_strength", {})
    home = ts.get("home", {}) or {}
    away = ts.get("away", {}) or {}

    xg_h  = home.get("xg_per_match")
    xga_h = home.get("xga_per_match")
    xg_a  = away.get("xg_per_match")
    xga_a = away.get("xga_per_match")

    # Need at least xG for one side to be useful
    if not any([xg_h, xg_a, xga_h, xga_a]):
        return {
            "name": "team_strength_signal",
            "enabled": False,
            "home_adjustment_pct": 0.0,
            "away_adjustment_pct": 0.0,
            "cap_pct": _CAP_TEAM_STRENGTH,
            "reason": "insufficient_team_strength_fields",
            "data_quality": {
                "home_apps": home.get("apps"),
                "away_apps": away.get("apps"),
                "home_confidence": home.get("provider_confidence"),
                "away_confidence": away.get("provider_confidence"),
            },
        }

    home_adj = 0.0
    away_adj = 0.0
    reasons = []

    # xG delta: home xG vs away xGA → home attack vs away defense
    if xg_h is not None and xga_a is not None:
        # If home xG > away xGA, home has attacking edge
        delta = (float(xg_h) - float(xga_a)) / max(float(xga_a), 0.5)
        home_adj += max(-_CAP_TEAM_STRENGTH, min(_CAP_TEAM_STRENGTH, delta * 0.10))
        reasons.append("xg_h_vs_xga_a")

    # xG delta: away xG vs home xGA
    if xg_a is not None and xga_h is not None:
        delta = (float(xg_a) - float(xga_h)) / max(float(xga_h), 0.5)
        away_adj += max(-_CAP_TEAM_STRENGTH, min(_CAP_TEAM_STRENGTH, delta * 0.10))
        reasons.append("xg_a_vs_xga_h")

    home_adj = max(-_CAP_TEAM_STRENGTH, min(_CAP_TEAM_STRENGTH, home_adj))
    away_adj = max(-_CAP_TEAM_STRENGTH, min(_CAP_TEAM_STRENGTH, away_adj))

    return {
        "name": "team_strength_signal",
        "enabled": bool(reasons),
        "home_adjustment_pct": round(home_adj, 4),
        "away_adjustment_pct": round(away_adj, 4),
        "cap_pct": _CAP_TEAM_STRENGTH,
        "reason": "_".join(reasons) if reasons else "no_data",
        "data_quality": {
            "home_xg": xg_h,
            "home_xga": xga_h,
            "away_xg": xg_a,
            "away_xga": xga_a,
            "home_apps": home.get("apps"),
            "away_apps": away.get("apps"),
            "home_confidence": home.get("provider_confidence"),
            "away_confidence": away.get("provider_confidence"),
        },
    }


def _venue_condition_component(gf: dict) -> dict:
    """Component B: home/away venue condition signal."""
    tc = gf.get("team_stats_condition", {})
    home_cond = (tc.get("home") or {}).get("selected_condition", "")
    away_cond = (tc.get("away") or {}).get("selected_condition", "")

    # Neutral blend: no venue boost — adjustment is 0
    if "neutral" in home_cond or "neutral" in away_cond:
        return {
            "name": "venue_condition_signal",
            "enabled": True,
            "home_adjustment_pct": 0.0,
            "away_adjustment_pct": 0.0,
            "cap_pct": _CAP_VENUE,
            "reason": "neutral_blend_no_venue_boost",
            "home_condition": home_cond,
            "away_condition": away_cond,
        }

    home_adj = 0.0
    away_adj = 0.0
    reason_parts = []

    # Club match: home condition with sufficient apps → small home advantage boost
    home_data = tc.get("home") or {}
    away_data = tc.get("away") or {}
    home_apps_venue = home_data.get("apps_available_venue")
    away_apps_venue = away_data.get("apps_available_venue")

    if home_cond == "home" and home_apps_venue and int(home_apps_venue) >= 5:
        home_adj = 0.015  # +1.5% home venue boost (venue split confirmed)
        reason_parts.append("home_venue_split_ok")

    if away_cond == "away" and away_apps_venue and int(away_apps_venue) >= 5:
        away_adj = 0.010  # +1.0% away form boost
        reason_parts.append("away_venue_split_ok")

    home_adj = max(-_CAP_VENUE, min(_CAP_VENUE, home_adj))
    away_adj = max(-_CAP_VENUE, min(_CAP_VENUE, away_adj))

    return {
        "name": "venue_condition_signal",
        "enabled": bool(reason_parts),
        "home_adjustment_pct": round(home_adj, 4),
        "away_adjustment_pct": round(away_adj, 4),
        "cap_pct": _CAP_VENUE,
        "reason": "_".join(reason_parts) if reason_parts else "venue_stats_insufficient",
        "home_condition": home_cond,
        "away_condition": away_cond,
        "home_apps_venue": home_apps_venue,
        "away_apps_venue": away_apps_venue,
    }


def _fifa_ranking_component(gf: dict) -> dict:
    """Component C: FIFA ranking signal for NT matches."""
    nt = gf.get("national_team_context", {})
    is_nt = nt.get("is_national_team_match", False)

    if not is_nt:
        return {
            "name": "fifa_ranking_signal",
            "enabled": False,
            "home_adjustment_pct": 0.0,
            "away_adjustment_pct": 0.0,
            "reason": "not_national_team_match",
        }

    rank_h = nt.get("home_fifa_rank")
    rank_a = nt.get("away_fifa_rank")

    if rank_h is None or rank_a is None:
        return {
            "name": "fifa_ranking_signal",
            "enabled": False,
            "home_adjustment_pct": 0.0,
            "away_adjustment_pct": 0.0,
            "reason": "fifa_rank_missing",
            "home_rank": rank_h,
            "away_rank": rank_a,
        }

    gap = nt.get("fifa_rank_gap")  # home − away; negative = home stronger
    h_adj, a_adj = _rank_gap_adjustment(rank_h, rank_a)

    return {
        "name": "fifa_ranking_signal",
        "enabled": True,
        "home_adjustment_pct": h_adj,
        "away_adjustment_pct": a_adj,
        "cap_pct": _CAP_FIFA,
        "reason": f"rank_gap_{gap}",
        "home_rank": rank_h,
        "away_rank": rank_a,
        "fifa_rank_gap": gap,
        "home_tier": nt.get("home_fifa_tier"),
        "away_tier": nt.get("away_fifa_tier"),
    }


def _manager_context_component(gf: dict) -> dict:
    """Component D: manager context — trace only, no λ adjustment."""
    mc = gf.get("manager_context", {})
    home_mgr = (mc.get("home") or {}).get("manager_name")
    away_mgr = (mc.get("away") or {}).get("manager_name")
    return {
        "name": "manager_context_signal",
        "enabled": False,
        "home_adjustment_pct": 0.0,
        "away_adjustment_pct": 0.0,
        "reason": "manager_profile_context_trace_only",
        "home_manager": home_mgr,
        "away_manager": away_mgr,
        "home_profile_available": (mc.get("home") or {}).get("profile_available", False),
        "away_profile_available": (mc.get("away") or {}).get("profile_available", False),
    }


def _player_shadow_component(gf: dict) -> dict:
    """Component E: player shadow signal — trace only, no λ adjustment."""
    pc = gf.get("player_context", {})
    pred = pc.get("prediction_stats", {}) or {}
    return {
        "name": "player_shadow_signal",
        "enabled": False,
        "home_adjustment_pct": 0.0,
        "away_adjustment_pct": 0.0,
        "reason": "player_features_shadow_only",
        "shadow_allowed": pred.get("shadow_allowed", False),
        "production_allowed": pred.get("production_allowed", False),
        "joined_season_stats": pred.get("joined_season_stats", 0),
        "provider_exact_coverage": pred.get("provider_exact_coverage", 0.0),
        "heuristic_coverage": pred.get("heuristic_coverage", 0.0),
    }


# ── Shadow lambda computation ─────────────────────────────────────────────────

def _apply_components(
    base_home: float,
    base_away: float,
    components: list[dict],
) -> tuple[float, float, list[str]]:
    """Apply enabled components multiplicatively. Returns (shadow_h, shadow_a, warnings)."""
    sh = base_home
    sa = base_away
    warnings: list[str] = []

    for comp in components:
        if not comp.get("enabled"):
            continue
        h_adj = comp.get("home_adjustment_pct", 0.0)
        a_adj = comp.get("away_adjustment_pct", 0.0)
        if h_adj == 0.0 and a_adj == 0.0:
            continue
        sh = sh * (1 + h_adj)
        sa = sa * (1 + a_adj)

    # Hard cap ±15% from base
    lo_h, hi_h = base_home * (1 - _CAP_TOTAL), base_home * (1 + _CAP_TOTAL)
    lo_a, hi_a = base_away * (1 - _CAP_TOTAL), base_away * (1 + _CAP_TOTAL)
    if sh < lo_h or sh > hi_h:
        warnings.append(f"shadow_home_clamped_{sh:.3f}_to_{max(lo_h, min(hi_h, sh)):.3f}")
        sh = max(lo_h, min(hi_h, sh))
    if sa < lo_a or sa > hi_a:
        warnings.append(f"shadow_away_clamped_{sa:.3f}_to_{max(lo_a, min(hi_a, sa)):.3f}")
        sa = max(lo_a, min(hi_a, sa))

    return round(sh, 3), round(sa, 3), warnings


def _shadow_probabilities(lam_h: float, lam_a: float) -> dict:
    """Compute 1x2 probabilities from Poisson(λ_h) × Poisson(λ_a) on a 7×7 matrix."""
    max_goals = 7
    p_home = p_draw = p_away = 0.0
    for i in range(max_goals):
        ph = math.exp(-lam_h) * (lam_h ** i) / math.factorial(i)
        for j in range(max_goals):
            pa = math.exp(-lam_a) * (lam_a ** j) / math.factorial(j)
            cell = ph * pa
            if i > j:
                p_home += cell
            elif i == j:
                p_draw += cell
            else:
                p_away += cell
    # Normalise truncation residual
    total = p_home + p_draw + p_away
    if total > 0:
        p_home /= total
        p_draw /= total
        p_away /= total
    return {
        "home_win": round(p_home, 4),
        "draw":     round(p_draw, 4),
        "away_win": round(p_away, 4),
    }


# ── Validity flag helpers ─────────────────────────────────────────────────────

def _has_input(comp: dict) -> bool:
    """Return True when the component had valid input data (even if disabled)."""
    name = comp.get("name", "")
    if name == "team_strength_signal":
        dq = comp.get("data_quality") or {}
        return any(dq.get(k) is not None for k in ("home_xg", "away_xg", "home_xga", "away_xga"))
    if name == "venue_condition_signal":
        # Always has input (condition is always present)
        return comp.get("home_condition") is not None
    if name == "fifa_ranking_signal":
        return comp.get("home_rank") is not None and comp.get("away_rank") is not None
    if name == "manager_context_signal":
        return comp.get("home_manager") is not None or comp.get("away_manager") is not None
    if name == "player_shadow_signal":
        return comp.get("joined_season_stats", 0) > 0
    return False


def _cap_was_applied(comp: dict) -> bool:
    """Return True if the component's adjustment was clamped by its cap."""
    cap = comp.get("cap_pct")
    if cap is None:
        return False
    h = abs(comp.get("home_adjustment_pct", 0.0))
    a = abs(comp.get("away_adjustment_pct", 0.0))
    eps = 1e-6
    return h >= cap - eps or a >= cap - eps


# ── Public API ────────────────────────────────────────────────────────────────

def build_lambda_trace(
    *,
    match_id: int,
    legacy_lambda_home: float | None,
    legacy_lambda_away: float | None,
    graph_features: dict,
    mode: str = "shadow",
    include_shadow_probabilities: bool = True,
    skip_components: frozenset[str] | set[str] = frozenset(),
) -> dict:
    """Build lambda trace + graph shadow adjustment.

    Args:
        match_id: for logging
        legacy_lambda_home/away: final λ from the legacy pipeline (post DC-ratings blend)
        graph_features: output of build_prediction_features() (graph_features_v1)
        mode: always "shadow" in Phase 2 — shadow lambda not applied to production
        include_shadow_probabilities: compute simple Poisson 1x2 from shadow λ
        skip_components: set of component names to disable (for ablation)
            valid names: "team_strength_signal", "venue_condition_signal",
            "fifa_ranking_signal", "manager_context_signal", "player_shadow_signal"

    Returns:
        dict with keys: mode, legacy, graph_shadow, delta, components, warnings,
        and optionally graph_shadow_probabilities / legacy_probabilities.
    """
    gf = graph_features or {}

    # ── Components ────────────────────────────────────────────────────────────
    _all_comps: list[dict] = [
        _team_strength_component(gf),
        _venue_condition_component(gf),
        _fifa_ranking_component(gf),
        _manager_context_component(gf),
        _player_shadow_component(gf),
    ]
    # Ablation: mark skipped components as disabled with override reason
    comps: list[dict] = []
    for c in _all_comps:
        if c["name"] in skip_components:
            c = dict(c)
            c["enabled"] = False
            c["ablation_skipped"] = True
            c["ablation_reason"] = f"ablation_disabled_{c['name']}"
        else:
            c = dict(c)
            c["ablation_skipped"] = False
        # Enrich with validity flags for Phase 3
        c["input_available"] = c.get("enabled", False) or _has_input(c)
        c["cap_applied"] = _cap_was_applied(c)
        c["production_allowed"] = False  # always False in Phase 2/3
        comps.append(c)

    # ── Legacy base ───────────────────────────────────────────────────────────
    lam_h = legacy_lambda_home if legacy_lambda_home is not None else 1.3
    lam_a = legacy_lambda_away if legacy_lambda_away is not None else 1.3
    has_legacy = legacy_lambda_home is not None and legacy_lambda_away is not None

    # ── Shadow computation ────────────────────────────────────────────────────
    shadow_h, shadow_a, cap_warnings = _apply_components(lam_h, lam_a, comps)

    delta_h_abs = round(shadow_h - lam_h, 4)
    delta_a_abs = round(shadow_a - lam_a, 4)
    delta_h_pct = round(delta_h_abs / lam_h, 4) if lam_h else 0.0
    delta_a_pct = round(delta_a_abs / lam_a, 4) if lam_a else 0.0

    # ── Shadow probabilities (simple Poisson, no DC correction) ──────────────
    shadow_probs = legacy_probs = None
    if include_shadow_probabilities:
        shadow_probs = _shadow_probabilities(shadow_h, shadow_a)
        legacy_probs = _shadow_probabilities(lam_h, lam_a)

    result: dict[str, Any] = {
        "mode": mode,
        "used_for_final_prediction": False,
        "legacy": {
            "lambda_home": lam_h if has_legacy else None,
            "lambda_away": lam_a if has_legacy else None,
            "source": "legacy_pipeline",
            "has_legacy": has_legacy,
        },
        "graph_shadow": {
            "lambda_home": shadow_h,
            "lambda_away": shadow_a,
            "used_for_final_prediction": False,
            "cap_total_pct": _CAP_TOTAL,
        },
        "delta": {
            "home_abs": delta_h_abs,
            "away_abs": delta_a_abs,
            "home_pct": delta_h_pct,
            "away_pct": delta_a_pct,
        },
        "components": comps,
        "warnings": cap_warnings,
    }

    if include_shadow_probabilities and shadow_probs and legacy_probs:
        result["legacy_probabilities"] = legacy_probs
        result["graph_shadow_probabilities"] = shadow_probs
        result["probability_delta"] = {
            "home_win": round(shadow_probs["home_win"] - legacy_probs["home_win"], 4),
            "draw":     round(shadow_probs["draw"]     - legacy_probs["draw"], 4),
            "away_win": round(shadow_probs["away_win"] - legacy_probs["away_win"], 4),
        }

    return result
