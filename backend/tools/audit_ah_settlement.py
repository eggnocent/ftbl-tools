"""Read-only historical audit for Asian Handicap settlement.

The production evaluator intentionally compresses AH into ``bool | None`` because
``AccuracyLog.was_correct`` is boolean.  This tool keeps the granular settlement
(``WIN``/``HALF_WIN``/``PUSH``/``HALF_LOSS``/``LOSS``) and compares it with the
stored verdict without changing the database.

Usage::

    python -m backend.tools.audit_ah_settlement

The default population is every persisted Asian Handicap prediction attached to
a finished match with final scores.  Best Bet rows are reported as a segment,
not used as the population filter.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from backend.core.ah_settlement import (
    HALF_LOSS,
    HALF_WIN,
    LOSS,
    PUSH,
    WIN,
    parse_selection,
    settle_ah,
)


OUTCOME_UNIT_RETURN = {
    WIN: 1.0,
    HALF_WIN: 0.5,
    PUSH: 0.0,
    HALF_LOSS: -0.5,
    LOSS: -1.0,
}

OUTCOME_ORDER = (WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS)


def _iso(value: Any) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _best_bet_match(match: Any, selection: str) -> bool:
    best_bet = _json_object(getattr(match, "best_bet", None))
    return bool(
        best_bet
        and best_bet.get("market") == "asian_handicap"
        and best_bet.get("selection") == selection
    )


def _odds_snapshot_present(prediction: Any) -> bool:
    return _json_object(getattr(prediction, "odds_at_prediction", None)) is not None


def _settle_from_scores(selection: str, home_score: Any, away_score: Any):
    parsed = parse_selection(selection)
    if not parsed:
        return None
    side, line = parsed
    return settle_ah(side, line, int(home_score), int(away_score))


def audit_prediction_row(prediction: Any, match: Any, accuracy: Any = None) -> dict[str, Any]:
    """Build one serializable audit row without touching persistence state."""

    selection = str(getattr(prediction, "prediction_value", "") or "").strip()
    row: dict[str, Any] = {
        "prediction_id": getattr(prediction, "id", None),
        "match_id": getattr(prediction, "match_id", None),
        "match_date": _iso(getattr(match, "match_date", None)),
        "league": getattr(match, "league", None),
        "home_team": getattr(match, "home_team", None),
        "away_team": getattr(match, "away_team", None),
        "prediction_created_at": _iso(getattr(prediction, "created_at", None)),
        "prediction_updated_at": _iso(getattr(prediction, "updated_at", None)),
        "selection": selection,
        "reasoning": getattr(prediction, "reasoning", None),
        "odds_at_prediction": getattr(prediction, "odds_at_prediction", None),
        "market_implied_prob": getattr(prediction, "market_implied_prob", None),
        "value_bet_edge": getattr(prediction, "value_bet_edge", None),
        "is_value_bet": bool(getattr(prediction, "is_value_bet", False)),
        "home_score": getattr(match, "home_score", None),
        "away_score": getattr(match, "away_score", None),
        "confidence": getattr(prediction, "confidence", None),
        "raw_confidence": getattr(prediction, "raw_confidence", None),
        "is_gated": bool(getattr(prediction, "is_gated", False)),
        "is_best_bet": _best_bet_match(match, selection),
        "has_odds_snapshot": _odds_snapshot_present(prediction),
        "accuracy_log_id": getattr(accuracy, "id", None),
        "accuracy_log_boolean": getattr(accuracy, "was_correct", None),
        "accuracy_checked_at": _iso(getattr(accuracy, "checked_at", None)),
        "accuracy_log_home_score": getattr(accuracy, "home_score_at_check", None),
        "accuracy_log_away_score": getattr(accuracy, "away_score_at_check", None),
        "valid": False,
        "invalid_reason": None,
        "side": None,
        "line": None,
        "line_type": None,
        "line_depth": None,
        "favourite_status": None,
        "settlement_outcome": None,
        "settlement_unit_return": None,
        "won_stake": None,
        "risked_stake": None,
        "production_boolean": None,
        "snapshot_settlement_outcome": None,
        "snapshot_boolean": None,
        "score_snapshot_mismatch": False,
        "accuracy_verdict_mismatch": False,
        "accuracy_snapshot_verdict_mismatch": False,
    }

    if getattr(match, "status", None) != "finished":
        row["invalid_reason"] = "match_not_finished"
        return row
    if getattr(match, "home_score", None) is None or getattr(match, "away_score", None) is None:
        row["invalid_reason"] = "missing_final_score"
        return row

    parsed = parse_selection(selection)
    if not parsed:
        row["invalid_reason"] = "invalid_selection"
        return row
    side, line = parsed
    settlement = _settle_from_scores(selection, match.home_score, match.away_score)
    if settlement is None:
        row["invalid_reason"] = "unsettleable_selection"
        return row

    abs_line = abs(line)
    fractional = round(abs_line % 1, 2)
    if fractional in (0.25, 0.75):
        line_type = "quarter"
    elif fractional == 0.5:
        line_type = "half"
    elif fractional == 0.0:
        line_type = "integer"
    else:
        line_type = "other"

    row.update(
        {
            "valid": True,
            "side": side,
            "line": line,
            "line_type": line_type,
            "line_depth": "deep" if abs_line >= 0.75 else "shallow",
            "favourite_status": (
                "favourite" if line < 0 else "underdog" if line > 0 else "level"
            ),
            "settlement_outcome": settlement.outcome,
            "settlement_unit_return": OUTCOME_UNIT_RETURN[settlement.outcome],
            "won_stake": settlement.won_stake,
            "risked_stake": settlement.risked_stake,
            "production_boolean": settlement.as_bool(),
        }
    )

    snapshot_home = row["accuracy_log_home_score"]
    snapshot_away = row["accuracy_log_away_score"]
    if snapshot_home is not None and snapshot_away is not None:
        row["score_snapshot_mismatch"] = (
            snapshot_home != match.home_score or snapshot_away != match.away_score
        )
        snapshot_settlement = _settle_from_scores(selection, snapshot_home, snapshot_away)
        if snapshot_settlement is not None:
            row["snapshot_settlement_outcome"] = snapshot_settlement.outcome
            row["snapshot_boolean"] = snapshot_settlement.as_bool()

    stored_boolean = row["accuracy_log_boolean"]
    row["accuracy_verdict_mismatch"] = (
        stored_boolean is not None and stored_boolean != row["production_boolean"]
    )
    row["accuracy_snapshot_verdict_mismatch"] = (
        stored_boolean is not None
        and row["snapshot_boolean"] is not None
        and stored_boolean != row["snapshot_boolean"]
    )
    return row


def _wilson(wins: int, n: int, z: float = 1.96) -> list[float] | None:
    if n <= 0:
        return None
    p = wins / n
    denominator = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denominator
    spread = z * ((p * (1 - p) + z * z / (4 * n)) / n) ** 0.5 / denominator
    return [max(0.0, centre - spread), min(1.0, centre + spread)]


def summarize_rows(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate valid audit rows into convention-aware metrics."""

    rows = list(rows)
    outcomes = Counter(row["settlement_outcome"] for row in rows)
    n = len(rows)
    wins = sum(1 for row in rows if row["production_boolean"] is True)
    risked = sum(float(row["risked_stake"] or 0.0) for row in rows)
    won = sum(float(row["won_stake"] or 0.0) for row in rows)
    unit_total = sum(float(row["settlement_unit_return"] or 0.0) for row in rows)
    accuracy_logs = [row for row in rows if row["accuracy_log_boolean"] is not None]
    score_mismatches = [row for row in rows if row["score_snapshot_mismatch"]]
    verdict_mismatches = [row for row in rows if row["accuracy_verdict_mismatch"]]

    return {
        "n": n,
        "wins": wins,
        "coarse_accuracy": wins / n if n else None,
        "coarse_accuracy_wilson_95": _wilson(wins, n),
        "outcomes": {outcome: outcomes.get(outcome, 0) for outcome in OUTCOME_ORDER},
        "half_outcome_rate": (
            (outcomes.get(HALF_WIN, 0) + outcomes.get(HALF_LOSS, 0)) / n if n else None
        ),
        "push_rate": outcomes.get(PUSH, 0) / n if n else None,
        "risked_stake": risked,
        "won_stake": won,
        "effective_rate": won / risked if risked else None,
        "mean_unit_settlement": unit_total / n if n else None,
        "accuracy_log_coverage": len(accuracy_logs) / n if n else None,
        "score_snapshot_mismatch_count": len(score_mismatches),
        "accuracy_verdict_mismatch_count": len(verdict_mismatches),
    }


def _group(rows: list[dict[str, Any]], key_fn) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        buckets[str(key_fn(row))].append(row)
    return {key: summarize_rows(value) for key, value in sorted(buckets.items())}


def build_report(rows: list[dict[str, Any]], *, raw_count: int, min_sample: int = 30) -> dict[str, Any]:
    valid_rows = [row for row in rows if row["valid"]]
    invalid_rows = [row for row in rows if not row["valid"]]
    best_bet_rows = [row for row in valid_rows if row["is_best_bet"]]

    def confidence_bucket(row: dict[str, Any]) -> str:
        value = row["confidence"]
        if value is None:
            return "missing"
        value = float(value)
        if value < 0.55:
            return "<0.55"
        if value < 0.60:
            return "0.55-0.59"
        if value < 0.65:
            return "0.60-0.64"
        if value < 0.70:
            return "0.65-0.69"
        return ">=0.70"

    by = {
        "selection": _group(valid_rows, lambda row: row["selection"]),
        "side": _group(valid_rows, lambda row: row["side"]),
        "line_type": _group(valid_rows, lambda row: row["line_type"]),
        "line_depth": _group(valid_rows, lambda row: row["line_depth"]),
        "favourite_status": _group(valid_rows, lambda row: row["favourite_status"]),
        "league": _group(valid_rows, lambda row: row["league"] or "missing"),
        "month": _group(
            valid_rows,
            lambda row: (
                row["prediction_created_at"]
                or row["prediction_updated_at"]
                or row["match_date"]
                or "unknown"
            )[:7],
        ),
        "confidence_bucket": _group(valid_rows, confidence_bucket),
        "gated": _group(valid_rows, lambda row: "gated" if row["is_gated"] else "not_gated"),
        "best_bet": _group(valid_rows, lambda row: "best_bet" if row["is_best_bet"] else "candidate"),
        "odds_snapshot": _group(
            valid_rows,
            lambda row: "available" if row["has_odds_snapshot"] else "missing",
        ),
    }

    mismatch_rows = [
        row
        for row in valid_rows
        if row["score_snapshot_mismatch"] or row["accuracy_verdict_mismatch"]
    ]
    invalid_reasons = Counter(row["invalid_reason"] for row in invalid_rows)

    return {
        "metadata": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "score_authority": "matches.home_score/away_score final values",
            "population": "all persisted asian_handicap predictions on finished matches with valid scores",
            "settlement_source": "backend.core.ah_settlement.settle_ah",
            "min_sample_highlight": min_sample,
            "roi_included": False,
        },
        "counts": {
            "raw_predictions": raw_count,
            "valid_predictions": len(valid_rows),
            "invalid_predictions": len(invalid_rows),
            "unique_matches": len({row["match_id"] for row in valid_rows}),
            "best_bet_predictions": len(best_bet_rows),
            "invalid_reasons": dict(sorted(invalid_reasons.items())),
        },
        "overall": summarize_rows(valid_rows),
        "by": by,
        "mismatch_counts": {
            "score_snapshot_mismatch": sum(row["score_snapshot_mismatch"] for row in valid_rows),
            "accuracy_verdict_mismatch": sum(row["accuracy_verdict_mismatch"] for row in valid_rows),
            "accuracy_snapshot_verdict_mismatch": sum(
                row["accuracy_snapshot_verdict_mismatch"] for row in valid_rows
            ),
        },
        "mismatch_rows": mismatch_rows,
        "invalid_rows": invalid_rows,
        "rows": valid_rows,
    }


def _pct(value: Any) -> str:
    return "—" if value is None else f"{float(value) * 100:.1f}%"


def _metric_table(title: str, grouped: dict[str, dict[str, Any]], min_sample: int) -> list[str]:
    lines = [f"### {title}", "", "| Group | N | Coarse | Effective | Half | Push | Unit |", "|---|---:|---:|---:|---:|---:|---:|"]
    displayed = False
    for key, metric in grouped.items():
        if metric["n"] < min_sample:
            continue
        displayed = True
        lines.append(
            f"| {key} | {metric['n']} | {_pct(metric['coarse_accuracy'])} | "
            f"{_pct(metric['effective_rate'])} | {_pct(metric['half_outcome_rate'])} | "
            f"{_pct(metric['push_rate'])} | {metric['mean_unit_settlement']:.3f} |"
        )
    if not displayed:
        lines.append(f"| No group with N >= {min_sample} | | | | | | |")
    lines.append("")
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    metadata = report["metadata"]
    counts = report["counts"]
    overall = report["overall"]
    lines = [
        "# Asian Handicap Settlement Audit",
        "",
        f"Generated: `{metadata['generated_at']}`  ",
        f"Population: {metadata['population']}  ",
        f"Score authority: {metadata['score_authority']}",
        "",
        "## Summary",
        "",
        f"- Raw AH predictions: **{counts['raw_predictions']}**",
        f"- Valid predictions: **{counts['valid_predictions']}**",
        f"- Invalid predictions: **{counts['invalid_predictions']}**",
        f"- Unique matches: **{counts['unique_matches']}**",
        f"- Best Bet AH rows: **{counts['best_bet_predictions']}**",
        f"- Coarse production accuracy: **{_pct(overall['coarse_accuracy'])}**",
        f"- Stake-weighted effective rate: **{_pct(overall['effective_rate'])}**",
        f"- Half outcome rate: **{_pct(overall['half_outcome_rate'])}**",
        f"- Push rate: **{_pct(overall['push_rate'])}**",
        f"- Mean unit settlement: **{overall['mean_unit_settlement']:.3f}**",
        "",
        "## Outcome Distribution",
        "",
        "| Outcome | Count |",
        "|---|---:|",
    ]
    for outcome in OUTCOME_ORDER:
        lines.append(f"| {outcome} | {overall['outcomes'][outcome]} |")
    lines.extend(
        [
            "",
            "## Reconciliation",
            "",
            f"- AccuracyLog coverage: **{_pct(overall['accuracy_log_coverage'])}**",
            f"- Score snapshot mismatches: **{report['mismatch_counts']['score_snapshot_mismatch']}**",
            f"- Stored verdict mismatches against final score: **{report['mismatch_counts']['accuracy_verdict_mismatch']}**",
            f"- Stored verdict mismatches against check-time snapshot: **{report['mismatch_counts']['accuracy_snapshot_verdict_mismatch']}**",
            "",
            "`Effective rate` is not ROI; odds and commission are intentionally excluded from this audit.",
            "",
        ]
    )

    min_sample = int(metadata["min_sample_highlight"])
    for title, key in (
        ("Exact Selection", "selection"),
        ("Line Type", "line_type"),
        ("Line Depth", "line_depth"),
        ("Favourite Status", "favourite_status"),
        ("Best Bet vs Candidate", "best_bet"),
        ("Confidence Bucket", "confidence_bucket"),
    ):
        lines.extend(_metric_table(title, report["by"][key], min_sample))

    lines.extend(
        [
            "## Invalid Rows",
            "",
            "| Reason | Count |",
            "|---|---:|",
        ]
    )
    for reason, count in counts["invalid_reasons"].items():
        lines.append(f"| {reason} | {count} |")
    if not counts["invalid_reasons"]:
        lines.append("| None | 0 |")
    lines.extend(
        [
            "",
            "## Scope Notes",
            "",
            "- The full Prediction population is authoritative for candidate priors; Best Bet is only a reporting segment.",
            "- No database rows are updated by the audit.",
            "- ROI/CLV is deferred because this phase validates settlement semantics first.",
            "- Full row-level data and mismatch details are available in the companion JSON file.",
            "",
        ]
    )
    return "\n".join(lines)


def load_audit_rows(db) -> tuple[list[dict[str, Any]], int]:
    """Load all AH predictions with eager-loaded related rows, read-only."""

    from sqlalchemy.orm import joinedload
    from backend.models.database import Prediction

    predictions = (
        db.query(Prediction)
        .options(joinedload(Prediction.match), joinedload(Prediction.accuracy))
        .filter(Prediction.prediction_type == "asian_handicap")
        .all()
    )
    rows = [audit_prediction_row(prediction, prediction.match, prediction.accuracy) for prediction in predictions]
    return rows, len(predictions)


def write_report(report: dict[str, Any], output_dir: str | Path, output_format: str = "both") -> dict[str, str]:
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    date_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    written: dict[str, str] = {}
    if output_format in ("json", "both"):
        json_path = output_path / f"ah_settlement_audit_{date_tag}.json"
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        written["json"] = str(json_path)
    if output_format in ("md", "both"):
        markdown_path = output_path / f"ah_settlement_audit_{date_tag}.md"
        markdown_path.write_text(render_markdown(report))
        written["markdown"] = str(markdown_path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Asian Handicap settlement audit")
    parser.add_argument("--output-dir", default="reports")
    parser.add_argument("--min-sample", type=int, default=30)
    parser.add_argument("--format", choices=("md", "json", "both"), default="both")
    args = parser.parse_args(argv)

    from backend.models.database import SessionLocal

    db = SessionLocal()
    try:
        rows, raw_count = load_audit_rows(db)
        report = build_report(rows, raw_count=raw_count, min_sample=args.min_sample)
        written = write_report(report, args.output_dir, args.format)
    finally:
        db.close()

    print(json.dumps({"counts": report["counts"], "written": written}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
