"""Report forward-only exact-line O/U settlement, ROI, and 1xBet book-CLV.

Historical odds without a verified pre-kickoff entry/close pair are never
included in ROI or CLV.  This tool only reads the isolated O/U evidence table.
"""
from __future__ import annotations

import argparse
import json
import math
import random
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

from backend.models.database import Match, OuForwardEvaluation, SessionLocal
from backend.core.ou_evidence import entry_status, close_status


def _valid_entry(row, match):
    debug = row.entry_debug_json or {}
    return row.evidence_status == "ELIGIBLE" and row.entry_status == "VALID" and entry_status(match.match_date, row.entry_snapshot_at, debug.get("captured_at"), debug.get("market_state")) == "VALID"


def _valid_close(row, match):
    debug = row.closing_debug_json or {}
    return row.closing_status == "VALID" and close_status(match.match_date, row.closing_snapshot_at, debug.get("captured_at"), debug.get("market_state", "UNKNOWN")) == "VALID"


STANDARD_STRATA = ("Over 2.5", "Under 2.5", "Over 3.5", "Under 3.5")


def _average(values: Iterable[float]) -> float | None:
    values = list(values)
    return round(sum(values) / len(values), 6) if values else None


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile
    low, high = math.floor(position), math.ceil(position)
    return ordered[low] if low == high else ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _bootstrap_lower(values: list[float], *, rounds: int = 1000, seed: int = 20260802) -> float | None:
    if not values:
        return None
    rng = random.Random(seed)
    count = len(values)
    means = [sum(rng.choice(values) for _ in range(count)) / count for _ in range(rounds)]
    value = _percentile(means, 0.025)
    return round(value, 6) if value is not None else None


def _ece(probabilities: list[float], actuals: list[int], bins: int = 10) -> float | None:
    if not probabilities:
        return None
    grouped: dict[int, list[tuple[float, int]]] = defaultdict(list)
    for probability, actual in zip(probabilities, actuals):
        grouped[min(int(probability * bins), bins - 1)].append((probability, actual))
    return round(sum(
        len(items) / len(probabilities) * abs(
            sum(probability for probability, _ in items) / len(items)
            - sum(actual for _, actual in items) / len(items)
        )
        for items in grouped.values()
    ), 6)


def _binary_actual(row: OuForwardEvaluation) -> int | None:
    if row.actual_home_score is None or row.actual_away_score is None:
        return None
    total = int(row.actual_home_score) + int(row.actual_away_score)
    if abs(float(row.line) * 4 % 2) == 1 or total == float(row.line):
        return None  # quarter/whole lines are not binary outcomes
    return int((total > float(row.line)) if row.direction == "Over" else (total < float(row.line)))


def _metrics(rows: list[tuple[OuForwardEvaluation, Match]]) -> dict[str, Any]:
    settled = [row for row, _ in rows]
    pnl = [float(row.profit_units) for row in settled if row.profit_units is not None]
    valid_closes = [row for row, match in rows if _valid_close(row, match)]
    clv_pp = [
        (float(row.closing_devig_implied_prob) - float(row.entry_devig_implied_prob)) * 100
        for row in valid_closes
        if row.entry_devig_implied_prob is not None and row.closing_devig_implied_prob is not None
    ]
    log_clv = [
        math.log(float(row.entry_odds) / float(row.closing_odds))
        for row in valid_closes
        if row.entry_odds and row.closing_odds and row.entry_odds > 1 and row.closing_odds > 1
    ]
    probs: list[float] = []
    actuals: list[int] = []
    for row in settled:
        actual = _binary_actual(row)
        if row.model_probability is not None and actual is not None:
            probability = min(1 - 1e-7, max(1e-7, float(row.model_probability)))
            probs.append(probability)
            actuals.append(actual)
    outcomes = Counter(row.settlement_result for row in settled)
    brier = _average((probability - actual) ** 2 for probability, actual in zip(probs, actuals))
    logloss = _average(-math.log(probability if actual else 1 - probability) for probability, actual in zip(probs, actuals))
    return {
        "n": len(settled),
        "clv_n": len(valid_closes),
        "settlement": dict(outcomes),
        "roi_flat_stake": _average(pnl),
        "total_pnl_units": round(sum(pnl), 6) if pnl else None,
        "roi_bootstrap_ci95_low": _bootstrap_lower(pnl),
        "avg_entry_odds": _average(float(row.entry_odds) for row in settled if row.entry_odds is not None),
        "book_clv_mean_pp": _average(clv_pp),
        "book_clv_median_pp": round(_percentile(clv_pp, 0.5), 6) if clv_pp else None,
        "book_clv_positive_rate": round(sum(value > 0 for value in clv_pp) / len(clv_pp), 6) if clv_pp else None,
        "book_clv_bootstrap_ci95_low": _bootstrap_lower(clv_pp),
        "log_odds_clv_mean": _average(log_clv),
        "probability_n": len(probs),
        "brier_exact_line": brier,
        "logloss_exact_line": logloss,
        "calibration_bias": _average(probability - actual for probability, actual in zip(probs, actuals)),
        "ece_10_bins": _ece(probs, actuals),
    }


def run(*, include_gated: bool = False) -> dict[str, Any]:
    db = SessionLocal()
    try:
        base = db.query(OuForwardEvaluation, Match).join(Match, Match.id == OuForwardEvaluation.match_id)
        rows = base.all()
        statuses = {
            "entry": dict(Counter(row.entry_status for row, _ in rows)),
            "closing": dict(Counter(row.closing_status for row, _ in rows)),
            "settlement": dict(Counter(row.settlement_status for row, _ in rows)),
            "evidence": dict(Counter(row.evidence_status for row, _ in rows)),
        }
        valid = [
            pair for pair in rows
            if _valid_entry(*pair)
            and pair[0].settlement_status == "SETTLED" and pair[0].profit_units is not None
            and pair[0].evidence_status == "ELIGIBLE"
            and (include_gated or not pair[0].is_gated)
        ]
        by_stratum: dict[str, list[tuple[OuForwardEvaluation, Match]]] = defaultdict(list)
        by_league: dict[str, list[tuple[OuForwardEvaluation, Match]]] = defaultdict(list)
        for pair in valid:
            row, match = pair
            by_stratum[f"{row.direction} {row.line:g}"].append(pair)
            by_league[match.league].append(pair)
        overall = _metrics(valid)
        strata = {name: _metrics(items) for name, items in sorted(by_stratum.items())}
        leagues = {name: _metrics(items) for name, items in sorted(by_league.items())}
        missing_strata = [name for name in STANDARD_STRATA if strata.get(name, {}).get("n", 0) < 50]
        max_league_share = max((len(items) / len(valid) for items in by_league.values()), default=0.0)
        activation = {
            "min_settled": len({row.match_id for row, _ in valid}) >= 300,
            "min_standard_strata": not missing_strata,
            "positive_book_clv_ci": (overall["book_clv_bootstrap_ci95_low"] or 0) > 0,
            "nonnegative_roi_ci": (overall["roi_bootstrap_ci95_low"] if overall["roi_bootstrap_ci95_low"] is not None else -1) >= 0,
            "league_concentration_ok": max_league_share <= 0.40,
        }
        return {
            "mode": "FORWARD_ONLY_1XBET_BOOK_CLV",
            "include_gated": include_gated,
            "note": "Historical odds without verified entry/close exact-line snapshots are excluded.",
            "status_counts": statuses,
            "eligible_settled": len(valid),
            "overall": overall,
            "by_direction_line": strata,
            "by_league": leagues,
            "activation": {
                "ready": all(activation.values()),
                "checks": activation,
                "missing_standard_strata": missing_strata,
                "max_league_share": round(max_league_share, 6),
            },
        }
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-gated", action="store_true")
    parser.add_argument("--output-json", type=Path)
    args = parser.parse_args()
    payload = run(include_gated=args.include_gated)
    rendered = json.dumps(payload, indent=2, ensure_ascii=False)
    print(rendered)
    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(rendered + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
