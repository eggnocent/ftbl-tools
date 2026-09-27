"""
Legacy lambda computation — replicates llm_service.predict_match() steps 1–7
WITHOUT calling the LLM. Input: enriched stats dicts already processed by
prediction_service (cup blend, HA-Cal, adj_lambda, dc_lambda pre-populated).

Used exclusively by shadow/audit tools. NOT imported by production prediction path.
"""
from __future__ import annotations

import math
import os

from backend.core.math.poisson import _apply_l5_momentum, _first_not_none
from backend.core.config import _UEFA_COMPETITIONS, _DOMESTIC_CUPS, _NT_COMPETITIONS
from backend.core.prediction.offensive_efficiency import evaluate_offensive_efficiency

_NT_MEAN_ATK = 1.35
_NT_MEAN_DEF = 1.35

_UEFA_DAMPEN: dict[str, tuple[float, float]] = {
    "Champions League":  (0.97, 0.94),
    "Europa League":     (0.95, 0.90),
    "Conference League": (0.93, 0.88),
}

_HIGH_VARIANCE_LEAGUES = {"Premier League", "Serie A", "La Liga"}


def _recent_xg_ready(stats: dict) -> bool:
    """Respect production's early-season L5 availability contract."""
    recent = (stats.get("seasonal_blend") or {}).get("recent_xg")
    return True if recent is None else bool(recent.get("available"))


def compute_legacy_lambda(
    home_stats: dict,
    away_stats: dict,
    match_league: str,
    *,
    market_odds: dict | None = None,
    include_trace: bool = False,
) -> tuple[float, float, dict]:
    """Return (lam_home, lam_away, meta) — same math as llm_service, no LLM.

    If include_trace=True, meta["trace"] contains a per-step dict:
      {raw_lambda, cup_dampen, nt_shrinkage, offeff_correction,
       l5_momentum, l5_defensive_momentum, dc_blend, final_lambda}

    Requires:
      home_stats / away_stats already enriched by prediction_service
      (cup venue blend, HA-Cal, adj_lambda, dc_lambda, dc_blend_w pre-set).

    Returns meta dict explaining each adjustment step.
    """
    meta: dict = {"steps": [], "warnings": []}
    _home_l5_ready = _recent_xg_ready(home_stats)
    _away_l5_ready = _recent_xg_ready(away_stats)

    # Step 1: Raw λ selection
    _home_keys = (
        "adj_lambda",
        "xg_home_pm",
        "xg_per_match",
    )
    _away_keys = (
        "adj_lambda",
        "xg_away_pm",
        "xg_per_match",
    )
    _home_value = _first_not_none(*(
        home_stats.get(key) if ("last5" not in key or _home_l5_ready) else None
        for key in _home_keys
    ))
    _away_value = _first_not_none(*(
        away_stats.get(key) if ("last5" not in key or _away_l5_ready) else None
        for key in _away_keys
    ))
    lam_home_raw = float(_first_not_none(_home_value, 1.3))
    lam_away_raw = float(_first_not_none(_away_value, 1.3))
    _raw_source_h = next(
        (key for key in _home_keys if home_stats.get(key) is not None
         and ("last5" not in key or _home_l5_ready)),
        "default_1_3",
    )
    _raw_source_a = next(
        (key for key in _away_keys if away_stats.get(key) is not None
         and ("last5" not in key or _away_l5_ready)),
        "default_1_3",
    )
    meta["steps"].append({
        "name": "raw_lambda_selection",
        "home": lam_home_raw, "away": lam_away_raw,
        "source_home": _raw_source_h, "source_away": _raw_source_a,
    })
    if _raw_source_h == "default_1_3" or _raw_source_a == "default_1_3":
        meta["warnings"].append("LAMBDA_PLACEHOLDER_1_3")

    lam_home = lam_home_raw
    lam_away = lam_away_raw

    # Step 2: Cup dampen
    if match_league in _UEFA_COMPETITIONS:
        h_src = home_stats.get("stats_source", home_stats.get("league", ""))
        a_src = away_stats.get("stats_source", away_stats.get("league", ""))
        fh, fa = _UEFA_DAMPEN.get(match_league, (0.93, 0.88))
        if h_src != match_league:
            lam_home = round(lam_home * fh, 3)
        if a_src != match_league:
            lam_away = round(lam_away * fa, 3)
        if lam_home != lam_home_raw or lam_away != lam_away_raw:
            meta["steps"].append({"name": "cup_dampen_uefa", "league": match_league,
                                   "home": lam_home, "away": lam_away})
    elif match_league in _DOMESTIC_CUPS:
        lam_home = round(lam_home * 0.93, 3)
        lam_away = round(lam_away * 0.90, 3)
        meta["steps"].append({"name": "cup_dampen_domestic", "league": match_league,
                               "home": lam_home, "away": lam_away})

    # Step 3: NT shrinkage
    if match_league in _NT_COMPETITIONS:
        _h_has_shots = bool(home_stats.get("avg_shots"))
        _a_has_shots = bool(away_stats.get("avg_shots"))
        _shrink_h = 0.10 if _h_has_shots else 0.18
        _shrink_a = 0.10 if _a_has_shots else 0.18
        _pre_h, _pre_a = lam_home, lam_away
        lam_home = round(lam_home * (1 - _shrink_h) + _NT_MEAN_ATK * _shrink_h, 3)
        lam_away = round(lam_away * (1 - _shrink_a) + _NT_MEAN_DEF * _shrink_a, 3)
        meta["steps"].append({"name": "nt_shrinkage",
                               "home_before": _pre_h, "home_after": lam_home,
                               "away_before": _pre_a, "away_after": lam_away,
                               "shrink_h": _shrink_h, "shrink_a": _shrink_a})

    # Step 4: Finishing efficiency (OffEff)
    _gf_h = home_stats.get("avg_goals_for")
    _xg_h = home_stats.get("xg_per_match")
    if (
        _gf_h is not None
        and _xg_h is not None
        and home_stats.get("adj_lambda") is None
    ):
        _off_eff_h = evaluate_offensive_efficiency(
            _gf_h, _xg_h,
            score_matches=home_stats.get("matches_played"),
            xg_matches=home_stats.get("_current_xg_matches"),
        )
        if _off_eff_h.applied:
            _ph = lam_home
            lam_home = round(lam_home * _off_eff_h.factor, 3)
            meta["steps"].append({"name": "off_eff_home", "factor": _off_eff_h.factor,
                                   "raw_factor": _off_eff_h.raw_factor,
                                   "before": _ph, "after": lam_home})
        elif _off_eff_h.reason != "OFFEFF_WITHIN_NEUTRAL_BAND":
            meta["warnings"].append(_off_eff_h.reason)
    _gf_a = away_stats.get("avg_goals_for")
    _xg_a = away_stats.get("xg_per_match")
    if (
        _gf_a is not None
        and _xg_a is not None
        and away_stats.get("adj_lambda") is None
    ):
        _off_eff_a = evaluate_offensive_efficiency(
            _gf_a, _xg_a,
            score_matches=away_stats.get("matches_played"),
            xg_matches=away_stats.get("_current_xg_matches"),
        )
        if _off_eff_a.applied:
            _pa = lam_away
            lam_away = round(lam_away * _off_eff_a.factor, 3)
            meta["steps"].append({"name": "off_eff_away", "factor": _off_eff_a.factor,
                                   "raw_factor": _off_eff_a.raw_factor,
                                   "before": _pa, "after": lam_away})
        elif _off_eff_a.reason != "OFFEFF_WITHIN_NEUTRAL_BAND":
            meta["warnings"].append(_off_eff_a.reason)

    # Step 5: L5 momentum
    _l5_w = 0.50 if match_league in _HIGH_VARIANCE_LEAGUES else 0.30
    _ph, _pa = lam_home, lam_away
    lam_home = _apply_l5_momentum(
        lam_home, home_stats.get("xg_home_last5"), home_stats.get("xg_home_pm"),
        l5_weight=_l5_w if _home_l5_ready else 0.0,
    )
    lam_away = _apply_l5_momentum(
        lam_away, away_stats.get("xg_away_last5"), away_stats.get("xg_away_pm"),
        l5_weight=_l5_w if _away_l5_ready else 0.0,
    )
    if lam_home != _ph or lam_away != _pa:
        meta["steps"].append({"name": "l5_momentum", "l5_w": _l5_w,
                               "home_before": _ph, "home_after": lam_home,
                               "away_before": _pa, "away_after": lam_away})

    # Step 6: L5 defensive momentum
    _l5def_enabled = os.getenv("L5_DEF_MOMENTUM_ENABLED", "true").lower() in ("1", "true", "yes")
    if _l5def_enabled and (_home_l5_ready or _away_l5_ready):
        _is_nt_l5 = match_league in _NT_COMPETITIONS
        _cap = float(os.getenv("L5_DEF_MOMENTUM_NT_CAP", "0.02") if _is_nt_l5
                     else os.getenv("L5_DEF_MOMENTUM_CAP", "0.03"))
        _beta = 0.03

        def _def_mult(xga_l5, xga_base):
            if xga_l5 is None or xga_base is None or xga_base <= 0:
                return 1.0
            ratio = max(-1.0, min(1.0, (xga_l5 - xga_base) / max(xga_base, 0.25)))
            return max(1 - _cap, min(1 + _cap, math.exp(_beta * ratio)))

        _hd = _def_mult(
            _first_not_none(
                home_stats.get("xga_home_last5"),
                home_stats.get("xga_last5"),
            ),
            _first_not_none(
                home_stats.get("xga_home_pm"),
                home_stats.get("xga_per_match"),
                home_stats.get("xga_pm"),
            ),
        )
        _ad = _def_mult(
            _first_not_none(
                away_stats.get("xga_away_last5"),
                away_stats.get("xga_last5"),
            ),
            _first_not_none(
                away_stats.get("xga_away_pm"),
                away_stats.get("xga_per_match"),
                away_stats.get("xga_pm"),
            ),
        )
        _lh_b, _la_b = lam_home, lam_away
        lam_away = round(lam_away * _hd, 3)
        lam_home = round(lam_home * _ad, 3)
        if abs(_hd - 1) > 1e-6 or abs(_ad - 1) > 1e-6:
            meta["steps"].append({"name": "l5_def_momentum", "cap": _cap,
                                   "home_mult": _ad, "away_mult": _hd,
                                   "home_before": _lh_b, "home_after": lam_home,
                                   "away_before": _la_b, "away_after": lam_away})
    elif _l5def_enabled:
        meta["steps"].append({"name": "l5_defensive_momentum_disabled",
                              "reason": "INSUFFICIENT_CURRENT_SEASON_XG"})

    # Step 7: DC ratings blend (production parity: adaptive NT weight + league guard).
    # llm_service.predict_match applies both the DC-NT adaptive weight and, for
    # league DC, `guard_dc_lambdas` (ratio clamp + reliability ramp + total cap)
    # according to DC_LEAGUE_GUARD_MODE.  Replicating only the unguarded legacy
    # blend here made shadow/audit λ drift from production (measured mean 0.46
    # goals, max 2.0, across league matches with apps<8).  Keep the two paths on
    # the same code so a guard-mode change cannot silently fork them again.
    _dc_w = home_stats.get("dc_blend_w")
    _dc_lh = home_stats.get("dc_lambda")
    _dc_la = away_stats.get("dc_lambda")
    _dc_source = home_stats.get("dc_source")
    if _dc_w and _dc_lh is not None and _dc_la is not None:
        if _dc_source == "nt":
            _dc_lh_f, _dc_la_f = float(_dc_lh), float(_dc_la)
            if _dc_lh_f > 0 and _dc_la_f > 0:
                _dc_ratio_nt = max(_dc_lh_f, _dc_la_f) / max(0.01, min(_dc_lh_f, _dc_la_f))
                if _dc_ratio_nt >= 5.0:
                    _dc_w = min(0.90, _dc_w + 0.15)
                elif _dc_ratio_nt >= 3.0:
                    _dc_w = min(0.85, _dc_w + 0.10)
        _pre_h, _pre_a = lam_home, lam_away
        _legacy_h = round((1 - _dc_w) * lam_home + _dc_w * float(_dc_lh), 3)
        _legacy_a = round((1 - _dc_w) * lam_away + _dc_w * float(_dc_la), 3)
        if _dc_source == "league":
            from backend.core.math import dc_ratings as _dcr
            if _dcr.DC_LEAGUE_GUARD_MODE != "legacy":
                _guarded_h, _guarded_a, _guard_meta = _dcr.guard_dc_lambdas(
                    lam_home, lam_away, float(_dc_lh), float(_dc_la),
                    int(home_stats.get("dc_apps") or 0),
                    int(away_stats.get("dc_apps") or 0),
                    float(_dc_w),
                )
                if _dcr.DC_LEAGUE_GUARD_MODE == "on":
                    lam_home, lam_away = _guarded_h, _guarded_a
                else:
                    lam_home, lam_away = _legacy_h, _legacy_a
            else:
                lam_home, lam_away = _legacy_h, _legacy_a
        else:
            lam_home, lam_away = _legacy_h, _legacy_a
        meta["steps"].append({"name": "dc_ratings_blend", "dc_w": _dc_w,
                               "dc_lambda_home": _dc_lh, "dc_lambda_away": _dc_la,
                               "dc_source": _dc_source,
                               "home_before": _pre_h, "home_after": lam_home,
                               "away_before": _pre_a, "away_after": lam_away})

    # Step 8: (NT market anchor — skip: complex, requires market_service import + full odds)
    # The anchor only fires for x-confed NT with full odds; rare (~5/366 cases).
    if home_stats.get("dc_source") == "nt" and market_odds:
        meta["steps"].append({"name": "nt_market_anchor_skipped",
                               "reason": "lambda_computer_does_not_replicate_anchor"})
        meta["warnings"].append("NT_MARKET_ANCHOR_SKIPPED")

    meta["lambda_home_final"] = lam_home
    meta["lambda_away_final"] = lam_away
    meta["lambda_source"] = "legacy_prediction_pipeline"

    if include_trace:
        meta["trace"] = _build_trace(meta["steps"], lam_home_raw, lam_away_raw,
                                     lam_home, lam_away)

    return lam_home, lam_away, meta


def _build_trace(steps: list[dict], raw_h: float, raw_a: float,
                 final_h: float, final_a: float) -> dict:
    """Build per-step trace dict from steps list."""
    def _find(name, key_h="home_after", key_a="away_after"):
        for s in steps:
            if s["name"] == name:
                return {
                    "home": s.get(key_h, s.get("home", raw_h)),
                    "away": s.get(key_a, s.get("away", raw_a)),
                    "applied": True,
                }
        return {"applied": False}

    cup_step = next((s for s in steps if "cup_dampen" in s["name"]), None)
    offeff_h = next((s for s in steps if s["name"] == "off_eff_home"), None)
    offeff_a = next((s for s in steps if s["name"] == "off_eff_away"), None)
    offeff = None
    if offeff_h or offeff_a:
        offeff = {
            "home": {"factor": offeff_h["factor"] if offeff_h else 1.0,
                     "before": offeff_h["before"] if offeff_h else None,
                     "after":  offeff_h["after"]  if offeff_h else None},
            "away": {"factor": offeff_a["factor"] if offeff_a else 1.0,
                     "before": offeff_a["before"] if offeff_a else None,
                     "after":  offeff_a["after"]  if offeff_a else None},
            "applied": True,
        }

    l5_step = next((s for s in steps if s["name"] == "l5_momentum"), None)
    l5def_step = next((s for s in steps if s["name"] == "l5_def_momentum"), None)
    dc_step = next((s for s in steps if s["name"] == "dc_ratings_blend"), None)

    return {
        "raw_lambda": {"home": raw_h, "away": raw_a},
        "cup_dampen": {
            "home": cup_step.get("home") if cup_step else raw_h,
            "away": cup_step.get("away") if cup_step else raw_a,
            "applied": cup_step is not None,
            "league": cup_step.get("league") if cup_step else None,
        },
        "nt_shrinkage": _find("nt_shrinkage", "home_after", "away_after"),
        "offeff_correction": offeff or {"applied": False},
        "l5_momentum": {
            "home_before": l5_step["home_before"] if l5_step else None,
            "home_after":  l5_step["home_after"]  if l5_step else None,
            "away_before": l5_step["away_before"] if l5_step else None,
            "away_after":  l5_step["away_after"]  if l5_step else None,
            "l5_weight":   l5_step["l5_w"]        if l5_step else None,
            "applied":     l5_step is not None,
        },
        "l5_defensive_momentum": {
            "home_mult": l5def_step["home_mult"] if l5def_step else None,
            "away_mult": l5def_step["away_mult"] if l5def_step else None,
            "home_before": l5def_step["home_before"] if l5def_step else None,
            "home_after":  l5def_step["home_after"]  if l5def_step else None,
            "away_before": l5def_step["away_before"] if l5def_step else None,
            "away_after":  l5def_step["away_after"]  if l5def_step else None,
            "applied":     l5def_step is not None,
        },
        "dc_blend": {
            "dc_weight":       dc_step["dc_w"]          if dc_step else None,
            "dc_lambda_home":  dc_step["dc_lambda_home"] if dc_step else None,
            "dc_lambda_away":  dc_step["dc_lambda_away"] if dc_step else None,
            "home_before": dc_step["home_before"] if dc_step else None,
            "home_after":  dc_step["home_after"]  if dc_step else None,
            "away_before": dc_step["away_before"] if dc_step else None,
            "away_after":  dc_step["away_after"]  if dc_step else None,
            "applied":     dc_step is not None,
        },
        "final_lambda": {"home": final_h, "away": final_a},
    }
