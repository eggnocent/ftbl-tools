"""Asian Handicap margin surface and exact-quote selectors.

The target-matched exact selector is used by production to bind the existing
target-depth choice to an executable contract.  The price-aware selector stays
shadow-only and ranks every executable quote by settlement-aware profit.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable

from backend.core.ah_settlement import LOSS, HALF_LOSS, HALF_WIN, PUSH, WIN, settle_ah


_OUTCOMES = (WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS)
_DEFAULT_LINES = (-1.50, -1.25, -1.00, -0.75, -0.50, -0.25, 0.0, 0.25, 0.50, 0.75, 1.0, 1.25, 1.50)
TARGET_MATCHED_EXACT_SELECTOR_ARM = "target_matched_exact_v2"


def _normalise_distribution(margin_distribution: dict[Any, Any]) -> dict[int, float]:
    values: dict[int, float] = {}
    for raw_margin, raw_probability in (margin_distribution or {}).items():
        try:
            margin = int(raw_margin)
            probability = float(raw_probability)
        except (TypeError, ValueError):
            continue
        if probability >= 0.0:
            values[margin] = values.get(margin, 0.0) + probability
    total = sum(values.values())
    if total <= 0.0:
        return {}
    return {margin: probability / total for margin, probability in values.items()}


def _scores_for_margin(margin: int) -> tuple[int, int]:
    return (margin, 0) if margin >= 0 else (0, -margin)


def settlement_probabilities(
    margin_distribution: dict[Any, Any], side: str, line: float
) -> dict[str, float]:
    """Aggregate granular AH settlement probabilities from integer margins."""
    probabilities = _normalise_distribution(margin_distribution)
    result = Counter({outcome: 0.0 for outcome in _OUTCOMES})
    for margin, probability in probabilities.items():
        home_score, away_score = _scores_for_margin(margin)
        settlement = settle_ah(side, line, home_score, away_score)
        if settlement is not None:
            result[settlement.outcome] += probability
    return {outcome: round(result[outcome], 8) for outcome in _OUTCOMES}


def effective_cover_probability(probabilities: dict[str, float], line: float) -> float:
    """Return the canonical effective-cover probability for one AH contract.

    This is deliberately *not* raw ``P(full win)``.  ``ah_table`` and the
    implied probabilities assembled from the odds ladder represent a common
    effective-cover convention: an integer push counts as half, while a
    quarter line is the average of its two adjacent half-stake legs.  The
    previous surface used ``WIN + 0.5 * HALF_WIN`` for every contract.  That
    omitted pushes and treated the two quarter-line half outcomes
    asymmetrically, so a snapped exact quote could be compared with a market
    probability in a different unit.

    Expressing the quarter cases through their granular settlement outcomes is
    equivalent to averaging the adjacent legs, but keeps the calculation in
    the same surface used for expected profit and forward settlement.
    """
    try:
        value = float(line)
    except (TypeError, ValueError):
        return 0.0

    win = float(probabilities.get(WIN, 0.0))
    half_win = float(probabilities.get(HALF_WIN, 0.0))
    push = float(probabilities.get(PUSH, 0.0))
    half_loss = float(probabilities.get(HALF_LOSS, 0.0))
    frac = round(abs(value) % 1, 2)

    if frac == 0.0:
        return win + 0.5 * push
    if frac == 0.5:
        return win
    if frac == 0.25:
        # -0.25 = avg(-0.50, 0.00); +0.25 = avg(0.00, +0.50)
        return win + (0.25 * half_loss if value < 0 else 0.75 * half_win)
    if frac == 0.75:
        # -0.75 = avg(-1.00, -0.50); +0.75 = avg(+0.50, +1.00)
        return win + (0.75 * half_win if value < 0 else 0.25 * half_loss)
    return win


def _expected_profit(probabilities: dict[str, float], odds: float) -> float:
    return (
        probabilities[WIN] * (odds - 1.0)
        + probabilities[HALF_WIN] * 0.5 * (odds - 1.0)
        - probabilities[HALF_LOSS] * 0.5
        - probabilities[LOSS]
    )


def _display_line(side: str, line: float) -> str:
    return f"{side} {line:+.2f}" if line != 0 else f"{side} 0.00"


def build_margin_surface(
    margin_distribution: dict[Any, Any],
    *,
    lines: Iterable[float] = _DEFAULT_LINES,
) -> dict[str, dict[str, Any]]:
    """Build both Home and Away settlement surfaces for requested lines."""
    surface: dict[str, dict[str, Any]] = {}
    for raw_line in lines:
        line = float(raw_line)
        for side, selected_line in (("Home", line), ("Away", -line)):
            probabilities = settlement_probabilities(margin_distribution, side, selected_line)
            surface[_display_line(side, selected_line)] = {
                "side": side,
                "line": selected_line,
                "model_probability": round(
                    effective_cover_probability(probabilities, selected_line), 8
                ),
                "settlement_probabilities": probabilities,
            }
    return surface


def _quote_entries(odds_summary: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return each exact AH line once, including a standalone main quote.

    ``resolve_ah_quote`` accepts ``spreads`` as a fallback when a full ladder
    is absent.  The selector must see that same executable contract; otherwise
    a valid main-only quote is incorrectly treated as unselectable.
    """
    summary = odds_summary or {}
    entries: list[dict[str, Any]] = []
    seen_lines: set[float] = set()

    for item in summary.get("spreads_lines") or []:
        if not isinstance(item, dict):
            continue
        try:
            line = float(item["line"])
        except (KeyError, TypeError, ValueError):
            continue
        if line in seen_lines:
            continue
        entries.append(item)
        seen_lines.add(line)

    main = summary.get("spreads")
    if isinstance(main, dict):
        try:
            main_line = float(main["line"])
        except (KeyError, TypeError, ValueError):
            main_line = None
        if main_line is not None and main_line not in seen_lines:
            entries.append(main)
    return entries


def _quote_candidates(odds_summary: dict[str, Any] | None) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for item in _quote_entries(odds_summary):
        try:
            home_line = float(item["line"])
        except (KeyError, TypeError, ValueError):
            continue
        for side, selected_line, odds_key, implied_key in (
            ("Home", home_line, "home", "implied_home"),
            ("Away", -home_line, "away", "implied_away"),
        ):
            try:
                odds = float(item[odds_key])
                implied = float(item[implied_key])
            except (KeyError, TypeError, ValueError):
                continue
            if odds <= 1.0 or not 0.0 < implied < 1.0:
                continue
            candidates.append({
                "selection": _display_line(side, selected_line),
                "side": side,
                "line": selected_line,
                "raw_odds": odds,
                "implied_probability": implied,
                "quote_bound": True,
                "home_perspective_line": home_line,
            })
    return candidates


def select_price_aware_ah(
    margin_distribution: dict[Any, Any],
    odds_summary: dict[str, Any] | None,
    *,
    min_edge: float = 0.05,
    min_expected_profit: float = 0.0,
    uncertainty_haircut: float = 0.0,
) -> dict[str, Any]:
    """Select the best exact-quote AH line without any production writes."""
    quote_rows = _quote_candidates(odds_summary)
    surface = build_margin_surface(
        margin_distribution,
        lines=sorted({float(quote["home_perspective_line"]) for quote in quote_rows}),
    )
    candidates: list[dict[str, Any]] = []
    ineligible = Counter()

    for quote in quote_rows:
        model = surface.get(quote["selection"])
        if model is None:
            ineligible["MODEL_LINE_NOT_AVAILABLE"] += 1
            continue
        probabilities = model["settlement_probabilities"]
        model_probability = model["model_probability"]
        expected_profit = _expected_profit(probabilities, quote["raw_odds"])
        probability_edge = model_probability - quote["implied_probability"]
        # A binary probability edge is wrong for refund lines: it treats a push
        # as a loss of information even though the bet risks no stake there.
        # Normalize expected profit by payout price for a settlement-aware edge.
        edge = expected_profit / quote["raw_odds"]
        conservative_profit = expected_profit - uncertainty_haircut
        reason = "ELIGIBLE"
        if edge < min_edge:
            reason = "EDGE_BELOW_THRESHOLD"
        elif conservative_profit < min_expected_profit:
            reason = "EXPECTED_PROFIT_BELOW_THRESHOLD"
        candidate = {
            **quote,
            "model_probability": model_probability,
            "settlement_probabilities": probabilities,
            "edge": round(edge, 8),
            "probability_edge": round(probability_edge, 8),
            "expected_profit": round(expected_profit, 8),
            "conservative_expected_profit": round(conservative_profit, 8),
            "eligible": reason == "ELIGIBLE",
            "reason": reason,
        }
        candidates.append(candidate)
        if reason != "ELIGIBLE":
            ineligible[reason] += 1

    if not quote_rows:
        ineligible["RAW_ODDS_NOT_BOUND"] += 1

    eligible = [candidate for candidate in candidates if candidate["eligible"]]
    best = max(eligible, key=lambda candidate: candidate["conservative_expected_profit"], default=None)
    return {
        "selector": "ah_price_aware_selector_v1",
        "used_for_final_prediction": False,
        "production_write": False,
        "bookmaker": "1xBet",
        "best_candidate": best,
        "candidates": candidates,
        "eligible_count": len(eligible),
        "ineligible_reasons": dict(ineligible),
        "metadata": {
            "min_edge": min_edge,
            "min_expected_profit": min_expected_profit,
            "uncertainty_haircut": uncertainty_haircut,
            "margin_surface": "granular_settlement_v1",
            "quote_policy": "exact_ladder_or_main_quote",
        },
        "warning_banner": ["SHADOW_ONLY", "NOT_PRODUCTION", "DO_NOT_PLACE_BET_AUTOMATICALLY"],
    }


def select_target_matched_exact_ah(
    margin_distribution: dict[Any, Any],
    odds_summary: dict[str, Any] | None,
    *,
    side: str,
    target_line: float,
    for_production: bool = False,
    max_abs_line: float | None = None,
    require_target_sign: bool = False,
    require_shallower_fallback: bool = False,
) -> dict[str, Any]:
    """Choose the nearest exact quote to a production AH target.

    This mirrors the agreed first-cutover policy: preserve the current target
    depth logic while restricting the executable contract to a quoted line.
    Optional policy bounds make the depth cap a contract invariant: an exact
    quote outside that cap cannot re-enter production merely because it is the
    nearest available ladder line.  When sign preservation is enabled, a
    favourite/underdog target never silently falls back through 0.00.

    When ``require_shallower_fallback`` is enabled, a fallback may only preserve
    or reduce absolute handicap depth.  In other words, a target ``-0.50`` can
    fall back to ``-0.25`` but never to ``-0.75``: a deeper contract has
    different downside and must be explicitly selected by the production line
    policy, rather than entering through quote availability.  It stays optional
    so research/shadow callers can still observe the unrestricted ladder.
    Ties prefer the shallower handicap, then the larger model probability.

    `for_production` menyetel penanda hasil (`used_for_final_prediction`,
    `production_write`, `warning_banner`) sesuai kenyataan. Penandanya BUKAN
    hiasan: begitu fungsi ini dipakai produksi tapi tetap melaporkan
    "SHADOW_ONLY / NOT_PRODUCTION", keluarannya berbohong tentang statusnya
    sendiri — kelas "alat ukur yang berbohong" yang berulang di repo ini.
    Membiarkan pemanggil sekadar mengabaikan field itu tidak cukup, karena
    pembaca BERIKUTNYA yang memeriksa jejak akan tertipu.

    SATUAN (jangan tertukar — konsumen produksi memakai POIN PERSEN):
      `model_probability` / `probability_edge` / `implied_probability` = fraksi 0-1
      `edge`                                                          = EV/odds,
      besaran yang BERBEDA dan bukan padanan `edge_ah` produksi.
    """
    try:
        target = float(target_line)
    except (TypeError, ValueError):
        target = None
    try:
        policy_max_abs_line = float(max_abs_line) if max_abs_line is not None else None
    except (TypeError, ValueError):
        policy_max_abs_line = None
    if policy_max_abs_line is not None and policy_max_abs_line < 0.0:
        policy_max_abs_line = None
    quote_rows = _quote_candidates(odds_summary)
    surface = build_margin_surface(
        margin_distribution,
        lines=sorted({float(quote["home_perspective_line"]) for quote in quote_rows}),
    )
    candidates: list[dict[str, Any]] = []
    policy_rejections = Counter()
    for quote in quote_rows:
        if quote["side"] != side or target is None:
            continue
        candidate_line = float(quote["line"])
        if policy_max_abs_line is not None and abs(candidate_line) > policy_max_abs_line + 1e-9:
            policy_rejections["OUTSIDE_DEPTH_CAP"] += 1
            continue
        if require_target_sign and target != 0.0 and candidate_line * target <= 0.0:
            policy_rejections[
                "ZERO_LINE_FORBIDDEN" if candidate_line == 0.0 else "OPPOSITE_HANDICAP_SIGN"
            ] += 1
            continue
        if require_shallower_fallback and abs(candidate_line) > abs(target) + 1e-9:
            policy_rejections["DEEPER_THAN_TARGET"] += 1
            continue
        model = surface.get(quote["selection"])
        if model is None:
            continue
        probabilities = model["settlement_probabilities"]
        expected_profit = _expected_profit(probabilities, quote["raw_odds"])
        model_probability = model["model_probability"]
        candidates.append({
            **quote,
            "model_probability": model_probability,
            "settlement_probabilities": probabilities,
            "probability_edge": round(model_probability - quote["implied_probability"], 8),
            "expected_profit": round(expected_profit, 8),
            "edge": round(expected_profit / quote["raw_odds"], 8),
        })

    best = min(
        candidates,
        key=lambda candidate: (
            abs(float(candidate["line"]) - target),
            abs(float(candidate["line"])),
            -float(candidate["model_probability"]),
        ),
        default=None,
    )
    if best is not None:
        selection_status = "TARGET_QUOTED" if abs(float(best["line"]) - target) < 1e-9 else "FALLBACK_QUOTED"
    elif policy_rejections:
        selection_status = "NO_ALLOWED_QUOTE"
    elif quote_rows:
        selection_status = "NO_EXACT_SIDE_QUOTE"
    else:
        selection_status = "NO_QUOTES"
    return {
        "selector": "ah_target_matched_exact_selector_v1",
        "used_for_final_prediction": bool(for_production),
        "production_write": bool(for_production),
        "bookmaker": "1xBet",
        "target": {"side": side, "line": target},
        "best_candidate": best,
        "candidates": candidates,
        "policy_rejections": dict(policy_rejections),
        "selection_status": selection_status,
        "metadata": {
            "quote_policy": "exact_ladder_or_main_quote",
            "ranking": "nearest_target_line_then_shallower_then_model_probability",
            "margin_surface": "granular_settlement_v1",
            "max_abs_line": policy_max_abs_line,
            "require_target_sign": require_target_sign,
            "require_shallower_fallback": require_shallower_fallback,
        },
        "warning_banner": (
            [] if for_production
            else ["SHADOW_ONLY", "NOT_PRODUCTION", "DO_NOT_PLACE_BET_AUTOMATICALLY"]
        ),
    }
