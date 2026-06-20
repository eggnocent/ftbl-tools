"""
Shadow Market Selector v2 — Phase 9.

Shadow-only market selector using:
  - shadow_probability_engine_v2 probabilities
  - 1xBet implied odds (from get_odds_summary)
  - explicit edge/reliability gates

Invariants:
  used_for_final_prediction = False ALWAYS
  production_write = False ALWAYS
  No DB writes. No LLM. No production market selection changes.
  Bookmaker: 1xBet only.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_SELECTOR = "shadow_market_selector_v2"
_BOOKMAKER = "1xBet"

# ── Gate thresholds (default, overridable via selector_config) ────────────────

_MIN_EDGE: dict[str, float] = {
    "1X2":     0.05,
    "TOTALS":  0.04,
    "BTTS":    0.04,
    "AH_PROXY": 0.05,
    "DC":      0.03,
}

_MIN_PROB: dict[str, float] = {
    "1X2":      0.35,
    "TOTALS":   0.52,
    "BTTS":     0.52,
    "AH_PROXY": 0.52,
    "DC":       0.65,
}

_MARKET_PRIOR: dict[str, float] = {
    "1X2":      1.00,
    "TOTALS":   0.95,
    "BTTS":     0.90,
    "AH_PROXY": 0.95,
    "DC":       0.70,
}

_RELIABILITY_MULT: dict[str, float] = {
    "HIGH":       1.00,
    "MEDIUM":     0.85,
    "LOW":        0.65,
    "TRACE_ONLY": 0.50,
}

# Reliability edge haircut: LOW stats → +2pp, medium player coverage → +1pp
_RELIABILITY_EDGE_HAIRCUT_LOW   = 0.02
_RELIABILITY_EDGE_HAIRCUT_PLAYER = 0.01
_PLAYER_COVERAGE_THRESHOLD      = 0.75


# ── Odds extraction helpers ───────────────────────────────────────────────────

def _h2h_implied(odds_summary: dict | None) -> dict[str, float | None]:
    h2h = (odds_summary or {}).get("h2h") or {}
    return {
        "home": h2h.get("implied_home"),
        "draw": h2h.get("implied_draw"),
        "away": h2h.get("implied_away"),
        "odds_home": h2h.get("home") or h2h.get("odds_home"),
        "odds_draw": h2h.get("draw") or h2h.get("odds_draw"),
        "odds_away": h2h.get("away") or h2h.get("odds_away"),
    }


def _totals_implied(odds_summary: dict | None, line: float) -> float | None:
    """Return de-vig implied over probability for a given O/U line."""
    for row in (odds_summary or {}).get("totals_lines") or []:
        if abs(float(row.get("line", -99)) - line) < 0.01:
            return row.get("implied_over")
    # Main totals fallback
    main = (odds_summary or {}).get("totals") or {}
    if abs(float(main.get("line", -99) or -99) - line) < 0.01:
        return main.get("implied_over")
    return None


def _btts_implied(odds_summary: dict | None) -> dict[str, float | None]:
    btts = (odds_summary or {}).get("btts") or {}
    return {"yes": btts.get("implied_yes"), "no": btts.get("implied_no")}


def _ah_implied_at(odds_summary: dict | None, line_home: float, side: str) -> float | None:
    """Interpolate implied probability from spreads_lines at `line_home` for given side."""
    lines = (odds_summary or {}).get("spreads_lines") or []
    field = "implied_home" if side == "home" else "implied_away"
    pts = sorted(
        (float(row["line"]), float(row[field]))
        for row in lines
        if row.get("line") is not None and row.get(field) is not None
    )
    if not pts:
        return None
    target = line_home
    for lv, val in pts:
        if abs(lv - target) < 0.01:
            return round(val, 4)
    if target <= pts[0][0]:
        return round(pts[0][1], 4)
    if target >= pts[-1][0]:
        return round(pts[-1][1], 4)
    for i in range(len(pts) - 1):
        x0, y0 = pts[i]; x1, y1 = pts[i + 1]
        if x0 <= target <= x1:
            t = (target - x0) / (x1 - x0) if x1 != x0 else 0.0
            return round(y0 + t * (y1 - y0), 4)
    return None


def _dc_implied(odds_summary: dict | None, pick: str, h2h_i: dict) -> float | None:
    """DC implied probability.

    Prefer explicit double_chance odds; derive from Shin de-vig h2h if absent.
    pick: '1X', 'X2', '12'
    """
    dc_raw = (odds_summary or {}).get("double_chance") or {}
    if dc_raw.get(pick):
        odds = dc_raw[pick]
        try:
            raw = 1.0 / float(odds)
            # Normalize: 3 DC selections with Σ=2 de-vig convention
            # individual implied ≈ raw / (raw_1X + raw_X2 + raw_12) * 2
            raw_1x = (1/dc_raw["1X"]) if dc_raw.get("1X") else None
            raw_x2 = (1/dc_raw["X2"]) if dc_raw.get("X2") else None
            raw_12 = (1/dc_raw["12"]) if dc_raw.get("12") else None
            total = sum(x for x in [raw_1x, raw_x2, raw_12] if x)
            if total > 0:
                return round(raw / total * 2, 4)
        except (ZeroDivisionError, TypeError):
            pass
    # Derive from Shin de-vig h2h implied (h2h already sums to 1.0)
    ih = h2h_i.get("home"); id_ = h2h_i.get("draw"); ia = h2h_i.get("away")
    if ih is None or id_ is None or ia is None:
        return None
    if pick == "1X":
        return round(ih + id_, 4)
    if pick == "X2":
        return round(id_ + ia, 4)
    if pick == "12":
        return round(ih + ia, 4)
    return None


# ── Market candidate builder ──────────────────────────────────────────────────

def _candidate(market_id: str, market_type: str, label: str,
               model_prob: float | None, implied_prob: float | None,
               odds: float | None, min_edge: float, min_prob: float,
               reliability_tier: str, haircut: float) -> dict:
    """Build one market candidate row."""
    effective_min_edge = min_edge + haircut

    if model_prob is None:
        return {
            "market": market_id, "market_type": market_type, "label": label,
            "model_prob": None, "implied_prob": implied_prob, "edge": None,
            "odds": odds, "eligible": False,
            "reason": "MODEL_PROB_MISSING",
        }
    if implied_prob is None:
        return {
            "market": market_id, "market_type": market_type, "label": label,
            "model_prob": round(model_prob, 4), "implied_prob": None, "edge": None,
            "odds": odds, "eligible": False,
            "reason": "ODDS_NOT_AVAILABLE",
        }

    edge = round(model_prob - implied_prob, 4)

    if edge < 0:
        reason = "NEGATIVE_EDGE"
    elif edge < effective_min_edge:
        reason = ("LOW_RELIABILITY_EDGE_HAIRCUT" if haircut > 0 and edge >= min_edge
                  else "EDGE_BELOW_THRESHOLD")
    elif model_prob < min_prob:
        reason = "PROB_BELOW_MIN"
    else:
        reason = "ELIGIBLE"

    return {
        "market": market_id, "market_type": market_type, "label": label,
        "model_prob": round(model_prob, 4),
        "implied_prob": round(implied_prob, 4),
        "edge": edge,
        "effective_min_edge": round(effective_min_edge, 4),
        "odds": odds,
        "eligible": (reason == "ELIGIBLE"),
        "reason": reason,
    }


# ── Main selector ─────────────────────────────────────────────────────────────

def select_shadow_markets_v2(
    shadow_probs: dict,
    odds_summary: dict | None,
    match_context: dict | None = None,
    reliability_context: dict | None = None,
    selector_config: dict | None = None,
) -> dict:
    """Shadow-only market selection. Never used for final prediction.

    Args:
        shadow_probs: output from build_shadow_probabilities_v2()
        odds_summary: output from get_odds_summary() — 1xBet only
        match_context: {is_nt, is_cup, league}
        reliability_context: {team_stats_tier, player_coverage, variance_warnings}
        selector_config: override edge thresholds, disable market types, etc.
    """
    warnings_out: list[str] = []
    cfg = selector_config or {}

    # ── Threshold overrides ───────────────────────────────────────────────────
    min_edge = {k: cfg.get(f"min_edge_{k.lower()}", v) for k, v in _MIN_EDGE.items()}
    min_prob = {k: cfg.get(f"min_prob_{k.lower()}", v) for k, v in _MIN_PROB.items()}

    # ── Reliability adjustments ───────────────────────────────────────────────
    rel = reliability_context or {}
    team_tier = (rel.get("team_stats_tier") or "MEDIUM").upper()
    player_cov = rel.get("player_coverage") or 0.0
    var_warns  = rel.get("variance_warnings") or []

    reliability_mult = _RELIABILITY_MULT.get(team_tier, _RELIABILITY_MULT["MEDIUM"])
    haircut = 0.0
    if team_tier == "LOW":
        haircut += _RELIABILITY_EDGE_HAIRCUT_LOW
        warnings_out.append("RELIABILITY_LOW_EDGE_HAIRCUT_APPLIED")
    if player_cov < _PLAYER_COVERAGE_THRESHOLD:
        haircut += _RELIABILITY_EDGE_HAIRCUT_PLAYER
    if any("VARIANCE_EXTREME" in w for w in var_warns):
        haircut += 0.01
        warnings_out.append("VARIANCE_EXTREME_EXTRA_HAIRCUT")

    # ── Extract probabilities from shadow engine v2 ───────────────────────────
    mkts = (shadow_probs or {}).get("markets") or {}
    p1x2    = mkts.get("1x2") or {}
    ptotals = mkts.get("totals") or {}
    pbtts   = mkts.get("btts") or {}
    pah     = mkts.get("ah_proxy") or {}

    # DC from 1x2 probs (coherent: pick = union of two 1x2 outcomes)
    p_home = p1x2.get("home"); p_draw = p1x2.get("draw"); p_away = p1x2.get("away")
    p_dc: dict[str, float | None] = {
        "1X": (round(p_home + p_draw, 4) if p_home is not None and p_draw is not None else None),
        "X2": (round(p_draw + p_away, 4) if p_draw is not None and p_away is not None else None),
        "12": (round(p_home + p_away, 4) if p_home is not None and p_away is not None else None),
    }

    # ── Extract implied probs from 1xBet odds (read-only) ────────────────────
    h2h_i = _h2h_implied(odds_summary)
    btts_i = _btts_implied(odds_summary)
    has_odds = bool(h2h_i.get("home"))
    if not has_odds:
        warnings_out.append("NO_1XBET_ODDS_AVAILABLE")

    # ── Build market candidates ───────────────────────────────────────────────
    candidates: list[dict] = []

    # 1x2
    for side, prob, impl, raw_odds_key in [
        ("HOME", p_home, h2h_i.get("home"), "odds_home"),
        ("DRAW", p_draw, h2h_i.get("draw"), "odds_draw"),
        ("AWAY", p_away, h2h_i.get("away"), "odds_away"),
    ]:
        candidates.append(_candidate(
            market_id=f"1X2_{side}", market_type="1X2", label=f"1X2 {side.title()}",
            model_prob=prob, implied_prob=impl,
            odds=h2h_i.get(raw_odds_key),
            min_edge=min_edge["1X2"], min_prob=min_prob["1X2"],
            reliability_tier=team_tier, haircut=haircut,
        ))

    # Totals
    for line in [1.5, 2.5, 3.5]:
        lbl = f"{line:.1f}".replace(".", "_")
        over_p  = ptotals.get(f"over_{lbl}")
        under_p = ptotals.get(f"under_{lbl}")
        over_i  = _totals_implied(odds_summary, line)
        under_i = (round(1.0 - over_i, 4) if over_i is not None else None)
        for direction, prob, impl in [("OVER", over_p, over_i), ("UNDER", under_p, under_i)]:
            candidates.append(_candidate(
                market_id=f"{direction}_{lbl}", market_type="TOTALS",
                label=f"{direction.title()} {line}",
                model_prob=prob, implied_prob=impl, odds=None,
                min_edge=min_edge["TOTALS"], min_prob=min_prob["TOTALS"],
                reliability_tier=team_tier, haircut=haircut,
            ))

    # BTTS
    for pick, prob, impl in [
        ("YES", pbtts.get("yes"), btts_i.get("yes")),
        ("NO",  pbtts.get("no"),  btts_i.get("no")),
    ]:
        candidates.append(_candidate(
            market_id=f"BTTS_{pick}", market_type="BTTS", label=f"BTTS {pick.title()}",
            model_prob=prob, implied_prob=impl, odds=None,
            min_edge=min_edge["BTTS"], min_prob=min_prob["BTTS"],
            reliability_tier=team_tier, haircut=haircut,
        ))

    # AH proxy
    ah_specs = [
        ("HOME_-0_5", "home_-0_5", -0.5, "home"),
        ("AWAY_+0_5", "away_+0_5", -0.5, "away"),
        ("HOME_0",    "home_0",     0.0, "home"),
        ("AWAY_0",    "away_0",     0.0, "away"),
    ]
    for market_id, prob_key, ah_line, side in ah_specs:
        prob = pah.get(prob_key)
        impl = _ah_implied_at(odds_summary, ah_line, side)
        candidates.append(_candidate(
            market_id=f"AH_{market_id}", market_type="AH_PROXY",
            label=f"AH {market_id.replace('_', ' ')}",
            model_prob=prob, implied_prob=impl, odds=None,
            min_edge=min_edge["AH_PROXY"], min_prob=min_prob["AH_PROXY"],
            reliability_tier=team_tier, haircut=haircut,
        ))

    # Double Chance (coherent with 1x2 direction)
    for pick, prob in p_dc.items():
        impl = _dc_implied(odds_summary, pick, h2h_i)
        candidates.append(_candidate(
            market_id=f"DC_{pick}", market_type="DC", label=f"Double Chance {pick}",
            model_prob=prob, implied_prob=impl, odds=None,
            min_edge=min_edge["DC"], min_prob=min_prob["DC"],
            reliability_tier=team_tier, haircut=haircut,
        ))

    # ── Score eligible markets ────────────────────────────────────────────────
    eligible = [c for c in candidates if c["eligible"]]
    for c in eligible:
        prior = _MARKET_PRIOR.get(c["market_type"], 0.80)
        edge  = max(c["edge"], 0.0)
        c["score"] = round(c["model_prob"] * edge * reliability_mult * prior, 6)

    # ── Best shadow bet ───────────────────────────────────────────────────────
    best_shadow_bet: dict | None = None
    if eligible:
        best = max(eligible, key=lambda x: x.get("score", 0.0))
        rel_label = team_tier.lower()
        best_shadow_bet = {
            "market":      best["market"],
            "market_type": best["market_type"],
            "model_prob":  best["model_prob"],
            "implied_prob": best["implied_prob"],
            "edge":        best["edge"],
            "score":       best.get("score", 0.0),
            "odds":        best["odds"],
            "confidence_label": f"shadow_uncalibrated_{rel_label}",
            "used_for_final_prediction": False,
        }

    # Ineligible reason summary
    ineligible_reasons: dict[str, int] = {}
    for c in candidates:
        if not c["eligible"]:
            r = c["reason"]
            ineligible_reasons[r] = ineligible_reasons.get(r, 0) + 1

    return {
        "selector":                "shadow_market_selector_v2",
        "used_for_final_prediction": False,
        "production_write":          False,
        "bookmaker":                 _BOOKMAKER,
        "markets":                   candidates,
        "eligible_count":            len(eligible),
        "best_shadow_bet":           best_shadow_bet,
        "ineligible_reasons":        ineligible_reasons,
        "warnings":                  warnings_out,
        "metadata": {
            "edge_threshold":      min_edge,
            "min_probability":     min_prob,
            "reliability_tier":    team_tier,
            "reliability_mult":    reliability_mult,
            "haircut_applied":     round(haircut, 4),
            "calibration_applied": False,
            "reason":              "SHADOW_ONLY_UNCALIBRATED",
        },
    }


# ── Legacy comparison ─────────────────────────────────────────────────────────

def compare_shadow_vs_legacy(shadow_result: dict, legacy_best_bet: dict | None) -> dict:
    """Compare shadow selector output to stored production best_bet.

    Read-only — no DB writes. For audit and divergence tracking.
    """
    sbest = shadow_result.get("best_shadow_bet")
    lbest = legacy_best_bet or {}

    l_market = lbest.get("market") or lbest.get("selection")
    s_market = sbest.get("market") if sbest else None

    if l_market is None and s_market is None:
        decision_delta = "BOTH_NO_BET"
    elif l_market is None:
        decision_delta = "SHADOW_BET_LEGACY_NO_BET"
    elif s_market is None:
        top_reason = max(shadow_result.get("ineligible_reasons", {}).items(),
                         key=lambda x: x[1], default=("UNKNOWN", 0))
        decision_delta = f"SHADOW_NO_BET_LEGACY_BET_{top_reason[0]}"
    elif l_market == s_market:
        decision_delta = "SAME_MARKET"
    else:
        decision_delta = "DIFFERENT_MARKET"

    return {
        "legacy_best_bet":  l_market,
        "shadow_best_bet":  s_market,
        "same_market":      (l_market == s_market and l_market is not None),
        "decision_delta":   decision_delta,
        "shadow_top_reason": (
            max(shadow_result.get("ineligible_reasons", {}).items(),
                key=lambda x: x[1], default=(None, 0))[0]
            if not sbest else None
        ),
        "used_for_final_prediction": False,
    }
