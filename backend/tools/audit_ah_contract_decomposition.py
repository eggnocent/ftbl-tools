"""Read-only paired replay of Asian Handicap contract alternatives.

The tool uses the final pre-kickoff AH prediction per match and reconstructs
1xBet prices from MatchOdds rows observed no later than the prediction's
stored odds snapshot. It compares the selected contract with fixed adjacent
and mirrored contracts; it does not optimize alternatives from final scores.
"""
from __future__ import annotations

import argparse
import json
import math
import random
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func

from backend.core.ah_settlement import HALF_LOSS, HALF_WIN, LOSS, PUSH, WIN, settle_ah
from backend.core.ah_settlement import parse_selection
from backend.models.database import Match, MatchOdds, Prediction, SessionLocal


BOOKMAKER_NAMES = {"1xbet", "1xbet.com", "1xbet (eu)"}
QUOTE_MAX_AGE = timedelta(minutes=5)
VARIANTS = ("target", "same_side_shallower", "same_side_deeper", "opposite_side_same_line")


def contract_variants(side: str, line: float) -> dict[str, tuple[str, float]]:
    """Return fixed AH contract contrasts in the chosen side's line notation."""
    if side not in {"Home", "Away"} or not math.isfinite(float(line)):
        raise ValueError("AH contract requires Home/Away and a finite line")
    raw_line = float(line)
    if abs(raw_line * 4 - round(raw_line * 4)) > 1e-6:
        raise ValueError("AH contract line must be an exact quarter-line")
    line = round(raw_line * 4) / 4
    # Normalize to the selected side's handicap sign, then move one quarter
    # toward/away from pick'em. This keeps Away line notation intuitive.
    side_line = line if side == "Home" else -line
    shallower = side_line + 0.25
    deeper = side_line - 0.25
    to_raw = lambda value: round(value * 4) / 4 if side == "Home" else round(-value * 4) / 4
    return {
        "target": (side, line),
        "same_side_shallower": (side, to_raw(shallower)),
        "same_side_deeper": (side, to_raw(deeper)),
        "opposite_side_same_line": ("Away" if side == "Home" else "Home", -line),
    }


def latest_pit_quote(
    rows: list[Any], side: str, line: float, as_of: datetime,
) -> float | None:
    """Return latest exact-side price within five minutes before an as-of time."""
    if as_of.tzinfo is not None:
        as_of = as_of.astimezone(timezone.utc).replace(tzinfo=None)
    home_line = float(line) if side == "Home" else -float(line)
    eligible = []
    for row in rows:
        fetched_at = _as_utc_naive(getattr(row, "fetched_at", None))
        if fetched_at is None or fetched_at > as_of or fetched_at < as_of - QUOTE_MAX_AGE:
            continue
        try:
            row_line = float(row.handicap_line)
            odds = float(row.home_odds if side == "Home" else row.away_odds)
        except (AttributeError, TypeError, ValueError):
            continue
        if abs(row_line - home_line) > 1e-6 or not math.isfinite(odds) or odds <= 1.0:
            continue
        eligible.append((fetched_at, odds))
    return max(eligible, default=(None, None), key=lambda item: item[0] or datetime.min)[1]


def _as_utc_naive(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def _settled_contract(side: str, line: float, score: tuple[int, int], odds: float) -> dict[str, float | str]:
    settlement = settle_ah(side, line, score[0], score[1])
    if settlement is None:
        raise ValueError("Invalid AH settlement input")
    profit = {
        WIN: odds - 1.0,
        HALF_WIN: (odds - 1.0) / 2.0,
        PUSH: 0.0,
        HALF_LOSS: -0.5,
        LOSS: -1.0,
    }[settlement.outcome]
    return {
        "outcome": settlement.outcome,
        "profit_units": profit,
        "won_stake": settlement.won_stake,
        "risked_stake": settlement.risked_stake,
    }


def _summarize(contracts: list[dict[str, Any]]) -> dict[str, Any]:
    if not contracts:
        return {"n": 0, "profit_units": 0.0, "roi": None, "effective_rate": None, "outcomes": {}}
    profit = sum(item["profit_units"] for item in contracts)
    won = sum(item["won_stake"] for item in contracts)
    risked = sum(item["risked_stake"] for item in contracts)
    outcomes: dict[str, int] = defaultdict(int)
    for item in contracts:
        outcomes[item["outcome"]] += 1
    return {
        "n": len(contracts), "profit_units": profit, "roi": profit / len(contracts),
        "effective_rate": won / risked if risked else None,
        "risked_stake": risked, "outcomes": dict(sorted(outcomes.items())),
    }


def _bootstrap_delta(deltas: list[float], *, seed: int = 20260929, rounds: int = 2000) -> list[float] | None:
    if len(deltas) < 2:
        return None
    rng = random.Random(seed)
    means = [sum(rng.choices(deltas, k=len(deltas))) / len(deltas) for _ in range(rounds)]
    means.sort()
    return [means[int(0.025 * rounds)], means[min(rounds - 1, int(0.975 * rounds))]]


def build_report(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Evaluate each contract and paired alternatives on identical fixtures."""
    usable = [dict(row) for row in rows if row.get("target") and row.get("score") and row.get("quotes", {}).get("target")]
    for row in usable:
        row.setdefault("variants", contract_variants(*row["target"]))
    usable.sort(key=lambda row: (str(row.get("kickoff") or ""), int(row.get("match_id") or 0)))
    complete = [row for row in usable if all(row["quotes"].get(name) for name in VARIANTS)]

    def contracts_for(sample: list[dict[str, Any]], variant: str) -> list[dict[str, Any]]:
        result = []
        for row in sample:
            side, line = row["target"] if variant == "target" else row["variants"][variant]
            settled = _settled_contract(side, line, row["score"], row["quotes"][variant])
            result.append({"match_id": row["match_id"], **settled})
        return result

    paired_metrics = {variant: _summarize(contracts_for(complete, variant)) for variant in VARIANTS}
    deltas = {}
    paired_comparisons = {}
    time_holdout = {}
    for variant in VARIANTS[1:]:
        pair_rows = [row for row in usable if row["quotes"].get(variant)]
        values = [
            _settled_contract(*row["variants"][variant], row["score"], row["quotes"][variant])["profit_units"]
            - _settled_contract(*row["target"], row["score"], row["quotes"]["target"])["profit_units"]
            for row in pair_rows
        ]
        deltas[variant] = {
            "mean_profit_delta": sum(values) / len(values) if values else None,
            "bootstrap_95_interval": _bootstrap_delta(values),
        }
        target_contracts = contracts_for(pair_rows, "target")
        alternative_contracts = contracts_for(pair_rows, variant)
        paired_comparisons[variant] = {
            "n": len(pair_rows),
            "target": _summarize(target_contracts),
            "alternative": _summarize(alternative_contracts),
            **deltas[variant],
        }
        pair_split = int(len(pair_rows) * 0.70)
        time_holdout[variant] = {
            "development": {
                "target": _summarize(contracts_for(pair_rows[:pair_split], "target")),
                "alternative": _summarize(contracts_for(pair_rows[:pair_split], variant)),
            },
            "holdout": {
                "target": _summarize(contracts_for(pair_rows[pair_split:], "target")),
                "alternative": _summarize(contracts_for(pair_rows[pair_split:], variant)),
            },
            "holdout_mean_profit_delta": (
                sum(values[pair_split:]) / len(values[pair_split:]) if values[pair_split:] else None
            ),
            "development_mean_profit_delta": (
                sum(values[:pair_split]) / len(values[:pair_split]) if values[:pair_split] else None
            ),
        }

    split = int(len(complete) * 0.70)
    development, holdout = complete[:split], complete[split:]
    return {
        "method": {
            "bookmaker": "1xbet", "max_quote_age_minutes": int(QUOTE_MAX_AGE.total_seconds() / 60),
            "variants": list(VARIANTS), "paired_complete_case": True,
            "time_split": "oldest 70% development / newest 30% holdout",
            "holdout_is_not_used_to_select_contract": True,
        },
        "coverage": {
            "eligible_target_rows": len(usable),
            "complete_paired_rows": len(complete),
            "missing_alternative_quote_rows": len(usable) - len(complete),
            "quote_rows_by_variant": {
                name: sum(bool(row["quotes"].get(name)) for row in usable)
                for name in VARIANTS
            },
            "excluded_without_target_quote_or_score": len(rows) - len(usable),
        },
        "all_target_rows": _summarize(contracts_for(usable, "target")),
        "paired": paired_metrics,
        "paired_delta": deltas,
        "paired_comparisons": paired_comparisons,
        "time_holdout_by_comparison": time_holdout,
        "development": {v: _summarize(contracts_for(development, v)) for v in VARIANTS},
        "holdout": {v: _summarize(contracts_for(holdout, v)) for v in VARIANTS},
        "complete_match_ids": [row["match_id"] for row in complete],
    }


def _prediction_cutoff(prediction: Prediction, kickoff: datetime) -> datetime | None:
    try:
        snapshot = json.loads(prediction.odds_at_prediction or "{}")
    except (TypeError, json.JSONDecodeError):
        return None
    cutoff = _as_utc_naive(snapshot.get("fetched_at"))
    created = _as_utc_naive(prediction.created_at)
    kickoff = _as_utc_naive(kickoff)
    if cutoff is None or created is None or kickoff is None:
        return None
    if cutoff > created or cutoff >= kickoff:
        return None
    return cutoff


def collect_database_rows(db=None) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Read historical predictions, scores, and pre-decision quotes from SQLite."""
    owns_session = db is None
    db = db or SessionLocal()
    try:
        prediction_matches = (
            db.query(Prediction, Match)
            .join(Match, Match.id == Prediction.match_id)
            .filter(
                Prediction.prediction_type == "asian_handicap",
                Prediction.odds_at_prediction.isnot(None),
                Prediction.created_at < Match.match_date,
                Match.status == "finished",
                Match.home_score.isnot(None), Match.away_score.isnot(None),
            )
            .order_by(Prediction.created_at.asc(), Prediction.id.asc())
            .all()
        )
        latest_by_match = {prediction.match_id: (prediction, match) for prediction, match in prediction_matches}
        match_ids = list(latest_by_match)
        all_quotes: dict[int, list[MatchOdds]] = defaultdict(list)
        if match_ids:
            for quote in db.query(MatchOdds).filter(
                MatchOdds.match_id.in_(match_ids),
                MatchOdds.market == "spreads",
                func.lower(MatchOdds.bookmaker).in_(BOOKMAKER_NAMES),
                MatchOdds.fetched_at.isnot(None),
            ).all():
                all_quotes[quote.match_id].append(quote)
        result, reasons = [], defaultdict(int)
        for match_id, (prediction, match) in latest_by_match.items():
            selection = parse_selection(prediction.prediction_value)
            if selection is None:
                reasons["unparseable_selection"] += 1
                continue
            cutoff = _prediction_cutoff(prediction, match.match_date)
            if cutoff is None:
                reasons["missing_or_non_pit_snapshot_time"] += 1
                continue
            quotes = all_quotes.get(match_id, [])
            variants = contract_variants(*selection)
            variant_odds = {
                name: latest_pit_quote(quotes, *contract, cutoff)
                for name, contract in variants.items()
            }
            result.append({
                "match_id": match_id,
                "kickoff": match.match_date.isoformat(),
                "target": selection,
                "variants": variants,
                "quotes": variant_odds,
                "score": (match.home_score, match.away_score),
            })
            if variant_odds["target"] is None:
                reasons["target_quote_not_found"] += 1
        return result, dict(reasons)
    finally:
        if owns_session:
            db.close()


def _markdown(report: dict[str, Any], reasons: dict[str, int]) -> str:
    lines = [
        "# AH Contract Decomposition Audit", "",
        f"Generated: `{datetime.now(timezone.utc).isoformat()}`", "",
        "Read-only replay. A contract is included only when its exact 1xBet quote was observed no more than five minutes before the stored prediction odds snapshot. All paired comparisons use the same fixtures.", "",
        "## Coverage", "",
        f"- Executable target contracts: **{report['coverage']['eligible_target_rows']}**",
        f"- Complete four-contract paired fixtures: **{report['coverage']['complete_paired_rows']}**",
        f"- Missing alternative quotes among executable targets: **{report['coverage']['missing_alternative_quote_rows']}**",
        f"- Exact quote coverage by variant: `{json.dumps(report['coverage']['quote_rows_by_variant'], sort_keys=True)}`",
        f"- Exclusion reasons: `{json.dumps(reasons, sort_keys=True)}`", "",
        "## Pairwise contract comparisons", "",
        "Each contrast uses only fixtures where both the target and that alternative had exact executable prices.", "",
        "| Alternative | N | Target ROI | Alt ROI | Target effective | Alt effective | Mean profit Δ | Bootstrap 95% interval |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, metric in report["paired_comparisons"].items():
        interval = metric["bootstrap_95_interval"]
        interval_text = "—" if interval is None else f"[{interval[0]:.3f}, {interval[1]:.3f}]"
        mean = metric["mean_profit_delta"]
        target_roi = metric["target"]["roi"]
        alternative_roi = metric["alternative"]["roi"]
        target_effective = metric["target"]["effective_rate"]
        alternative_effective = metric["alternative"]["effective_rate"]
        fmt = lambda value: "—" if value is None else f"{value:.4f}"
        lines.append(
            f"| {name} | {metric['n']} | {fmt(target_roi)} | {fmt(alternative_roi)} "
            f"| {fmt(target_effective)} | {fmt(alternative_effective)} "
            f"| {fmt(mean)} | {interval_text} |"
        )
    lines += ["", "## Chronological holdout", "", "For each alternative, its own paired fixture set is split chronologically: oldest 70% development, newest 30% holdout. No contract is selected from holdout results.", ""]
    for name, periods in report["time_holdout_by_comparison"].items():
        lines += [f"### {name}", "", "| Period | N | Target ROI | Alternative ROI | Mean profit Δ |", "|---|---:|---:|---:|---:|"]
        for period in ("development", "holdout"):
            values = periods[period]
            n = values["target"]["n"]
            target_roi, alternative_roi = values["target"]["roi"], values["alternative"]["roi"]
            delta = periods[f"{period}_mean_profit_delta"]
            fmt = lambda value: "—" if value is None else f"{value:.4f}"
            lines.append(f"| {period} | {n} | {fmt(target_roi)} | {fmt(alternative_roi)} | {fmt(delta)} |")
        lines.append("")
    lines += ["Interpretation: this is a contract-sensitivity diagnostic, not a deployable selector. Missing alternative prices are reported, not imputed; results do not identify a winning alternative without stable holdout evidence.", ""]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("reports/diagnostics"))
    args = parser.parse_args()
    rows, reasons = collect_database_rows()
    report = build_report(rows)
    report["collection_exclusion_reasons"] = reasons
    args.output_dir.mkdir(parents=True, exist_ok=True)
    date = datetime.now().strftime("%Y%m%d")
    json_path = args.output_dir / f"ah_contract_decomposition_{date}.json"
    md_path = args.output_dir / f"ah_contract_decomposition_{date}.md"
    json_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(_markdown(report, reasons), encoding="utf-8")
    print(json.dumps({"coverage": report["coverage"], "exclusions": reasons,
                      "written": [str(md_path), str(json_path)]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
