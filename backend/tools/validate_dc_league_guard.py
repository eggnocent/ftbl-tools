"""Read-only acceptance report for the domestic DC λ guard.

The validator consumes forward shadow traces stored in Prediction.feature_snapshot.
It never updates predictions, matches, or AccuracyLog rows.
"""

from __future__ import annotations

import argparse
import json
import math
from statistics import mean, stdev
from typing import Any
from pathlib import Path

from backend.core.math.ensemble import _compute_ensemble_markets


MIN_TOTAL_ROWS = 500
MIN_EXTREME_ROWS = 30
MAX_BRIER_REGRESSION = 0.005
MAX_LOGLOSS_REGRESSION = 0.01
MIN_EXTREME_BIAS_REDUCTION = 0.30


def build_historical_guard_row(
    *,
    match_id: int,
    league: str,
    match_date: str | None,
    actual_total: int,
    pit_result: dict[str, Any],
    dc_meta: dict[str, Any],
    home_team: str,
    away_team: str,
) -> dict[str, Any]:
    """Build a paired legacy/guarded row from one leak-free PIT replay."""
    if not pit_result.get("available") or not pit_result.get("pit_safe"):
        return {"match_id": match_id, "skip_reason": "PIT_LAMBDA_UNAVAILABLE"}
    dc_step = next(
        (
            step
            for step in pit_result.get("trace") or []
            if step.get("name") == "dc_ratings_blend"
        ),
        None,
    )
    if not dc_step:
        return {"match_id": match_id, "skip_reason": "PIT_DC_INPUT_UNAVAILABLE"}
    apps = dc_meta.get("apps") or {}
    try:
        from backend.core.math.dc_ratings import guard_dc_lambdas

        guarded_h, guarded_a, diagnostics = guard_dc_lambdas(
            float(dc_step["home_before"]),
            float(dc_step["away_before"]),
            float(dc_step["dc_lambda_home"]),
            float(dc_step["dc_lambda_away"]),
            int(apps.get(home_team) or 0),
            int(apps.get(away_team) or 0),
            float(dc_step["dc_w"]),
        )
        legacy_h = float(dc_step["home_after"])
        legacy_a = float(dc_step["away_after"])
    except (KeyError, TypeError, ValueError):
        return {"match_id": match_id, "skip_reason": "INVALID_PIT_DC_TRACE"}
    return {
        "match_id": match_id,
        "league": league,
        "match_date": match_date,
        "eligible": True,
        "mode": "historical_replay",
        "legacy_lambda": {"home": legacy_h, "away": legacy_a},
        "guarded_lambda": {"home": guarded_h, "away": guarded_a},
        "actual_total": actual_total,
        "diagnostics": diagnostics,
    }


def evaluate_historical_guard_rows(
    rows: list[dict[str, Any]], replay_summary: dict[str, Any]
) -> dict[str, Any]:
    """Evaluate historical rows without granting production activation."""
    report = evaluate_guard_rows(rows)
    report["metric_gates_passed"] = report["activation_ready"]
    report["activation_ready"] = False
    if "FORWARD_CONFIRMATION_REQUIRED" not in report["failed_gates"]:
        report["failed_gates"].append("FORWARD_CONFIRMATION_REQUIRED")
    report["source"] = "historical_replay"
    report["historical_preliminary"] = True
    report["forward_confirmation_required"] = True
    report["replay_summary"] = replay_summary
    return report


def load_historical_snapshot_records(db: Any) -> list[Any]:
    """Return finished O/U predictions with frozen prematch snapshots."""
    from backend.models.database import Match, Prediction

    return (
        db.query(Prediction, Match)
        .join(Match, Match.id == Prediction.match_id)
        .filter(
            Prediction.prediction_type == "over_under",
            Prediction.feature_snapshot.isnot(None),
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            Match.match_date.isnot(None),
        )
        .order_by(Match.match_date, Match.id)
        .all()
    )


def replay_historical_guard_rows(
    db: Any,
    *,
    records: list[Any] | None = None,
    pit_lambda_fn: Any | None = None,
    dc_lambda_fn: Any | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Replay the snapshot cohort using cutoff-safe lambda dependencies."""
    if records is None:
        records = load_historical_snapshot_records(db)
    if pit_lambda_fn is None:
        from backend.core.prediction.pit_lambda_adapter import (
            compute_production_compatible_lambda_pit,
        )

        pit_lambda_fn = compute_production_compatible_lambda_pit
    if dc_lambda_fn is None:
        from backend.core.math.dc_ratings import get_dc_lambdas

        dc_lambda_fn = get_dc_lambdas

    rows: list[dict[str, Any]] = []
    skipped_reasons: dict[str, int] = {}
    seen_match_ids: set[int] = set()

    def _skip(reason: str) -> None:
        skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1

    for prediction, match in records:
        match_id = int(match.id)
        if match_id in seen_match_ids:
            _skip("DUPLICATE_MATCH")
            continue
        seen_match_ids.add(match_id)
        try:
            snapshot = json.loads(prediction.feature_snapshot)
        except (TypeError, ValueError):
            _skip("INVALID_SNAPSHOT")
            continue
        stored_legacy = ((snapshot.get("lambda_trace_v1") or {}).get("legacy") or {})
        if not stored_legacy.get("has_legacy"):
            _skip("STORED_LEGACY_MISSING")
            continue

        pit_result = pit_lambda_fn(
            db,
            match_id,
            cutoff_at=match.match_date,
            include_trace=True,
        )
        dc_result = dc_lambda_fn(
            db,
            match.league,
            match.home_team,
            match.away_team,
            match.match_date,
        )
        if not dc_result:
            _skip("PIT_DC_INPUT_UNAVAILABLE")
            continue
        candidate = build_historical_guard_row(
            match_id=match_id,
            league=match.league,
            match_date=match.match_date.isoformat(),
            actual_total=int(match.home_score) + int(match.away_score),
            pit_result=pit_result,
            dc_meta=dc_result[2],
            home_team=match.home_team,
            away_team=match.away_team,
        )
        if candidate.get("skip_reason"):
            _skip(str(candidate["skip_reason"]))
            continue
        rows.append(candidate)

    summary = {
        "matches_scanned": len(records),
        "eligible_rows": len(rows),
        "skipped_rows": sum(skipped_reasons.values()),
        "skipped_reasons": skipped_reasons,
        "production_write": False,
    }
    return rows, summary


def evaluate_guard_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    evaluated: list[dict[str, Any]] = []
    seen_match_ids: set[Any] = set()
    quality = {
        "input_rows": len(rows),
        "evaluated_rows": 0,
        "invalid_rows": 0,
        "duplicate_rows": 0,
        "ineligible_rows": 0,
        "missing_match_id_rows": 0,
        "missing_league_rows": 0,
        "missing_match_date_rows": 0,
        "date_start": None,
        "date_end": None,
        "mode_counts": {},
    }
    for row in rows:
        if row.get("eligible") is False:
            quality["ineligible_rows"] += 1
            continue
        match_id = row.get("match_id")
        if match_id is None:
            quality["missing_match_id_rows"] += 1
        elif match_id in seen_match_ids:
            quality["duplicate_rows"] += 1
            continue
        else:
            seen_match_ids.add(match_id)
        legacy = row.get("legacy_lambda") or {}
        guarded = row.get("guarded_lambda") or {}
        actual_total = row.get("actual_total")
        if actual_total is None:
            quality["invalid_rows"] += 1
            continue
        try:
            legacy_h, legacy_a = float(legacy["home"]), float(legacy["away"])
            guarded_h, guarded_a = float(guarded["home"]), float(guarded["away"])
            actual_under = 1.0 if int(actual_total) <= 2 else 0.0
        except (KeyError, TypeError, ValueError):
            quality["invalid_rows"] += 1
            continue
        league = row.get("league")
        if not league:
            quality["missing_league_rows"] += 1
            league = "unknown"
        match_date = row.get("match_date")
        if match_date is None:
            quality["missing_match_date_rows"] += 1
        else:
            match_date = str(match_date)
            if quality["date_start"] is None or match_date < quality["date_start"]:
                quality["date_start"] = match_date
            if quality["date_end"] is None or match_date > quality["date_end"]:
                quality["date_end"] = match_date
        mode = str(row.get("mode") or "unknown")
        quality["mode_counts"][mode] = quality["mode_counts"].get(mode, 0) + 1
        legacy_p = _under_2_5_probability(legacy_h, legacy_a)
        guarded_p = _under_2_5_probability(guarded_h, guarded_a)
        evaluated.append(
            {
                "legacy_p": legacy_p,
                "guarded_p": guarded_p,
                "actual": actual_under,
                "legacy_total": legacy_h + legacy_a,
                "league": str(league),
            }
        )
    quality["evaluated_rows"] = len(evaluated)
    quality["coverage"] = round(
        len(evaluated) / len(rows), 4
    ) if rows else 0.0

    extreme = [row for row in evaluated if row["legacy_total"] >= 4.0]
    legacy_metrics = _metrics(evaluated, "legacy_p")
    guarded_metrics = _metrics(evaluated, "guarded_p")
    legacy_extreme = _metrics(extreme, "legacy_p")
    guarded_extreme = _metrics(extreme, "guarded_p")

    failed: list[str] = []
    if len(evaluated) < MIN_TOTAL_ROWS:
        failed.append("MIN_TOTAL_ROWS")
    if len(extreme) < MIN_EXTREME_ROWS:
        failed.append("MIN_EXTREME_ROWS")
    if evaluated and guarded_metrics["brier"] > legacy_metrics["brier"] + MAX_BRIER_REGRESSION:
        failed.append("BRIER_REGRESSION")
    if evaluated and guarded_metrics["logloss"] > legacy_metrics["logloss"] + MAX_LOGLOSS_REGRESSION:
        failed.append("LOGLOSS_REGRESSION")
    if extreme:
        legacy_bias = legacy_extreme["absolute_calibration_bias"]
        guarded_bias = guarded_extreme["absolute_calibration_bias"]
        reduction = (
            (legacy_bias - guarded_bias) / legacy_bias
            if legacy_bias > 0
            else (1.0 if guarded_bias <= legacy_bias else -1.0)
        )
        if reduction < MIN_EXTREME_BIAS_REDUCTION:
            failed.append("EXTREME_BIAS_REDUCTION")
    else:
        reduction = None

    paired_deltas = {
        "brier": _interval(
            (row["guarded_p"] - row["actual"]) ** 2
            - (row["legacy_p"] - row["actual"]) ** 2
            for row in evaluated
        ),
        "logloss": _interval(
            _logloss(row["guarded_p"], row["actual"])
            - _logloss(row["legacy_p"], row["actual"])
            for row in evaluated
        ),
    }
    cohort_by_league = {
        league: {"n": sum(row["league"] == league for row in evaluated)}
        for league in sorted({row["league"] for row in evaluated})
    }

    return {
        "activation_ready": not failed,
        "failed_gates": failed,
        "n": len(evaluated),
        "n_extreme_legacy_lambda": len(extreme),
        "legacy": legacy_metrics,
        "guarded": guarded_metrics,
        "legacy_extreme": legacy_extreme,
        "guarded_extreme": guarded_extreme,
        "extreme_bias_reduction": round(reduction, 4) if reduction is not None else None,
        "data_quality": quality,
        "cohort_by_league": cohort_by_league,
        "paired_deltas": paired_deltas,
        "thresholds": {
            "min_total_rows": MIN_TOTAL_ROWS,
            "min_extreme_rows": MIN_EXTREME_ROWS,
            "max_brier_regression": MAX_BRIER_REGRESSION,
            "max_logloss_regression": MAX_LOGLOSS_REGRESSION,
            "min_extreme_bias_reduction": MIN_EXTREME_BIAS_REDUCTION,
        },
        "production_write": False,
    }


def load_guard_rows(db: Any) -> list[dict[str, Any]]:
    from backend.models.database import Match, Prediction

    records = (
        db.query(Prediction, Match)
        .join(Match, Match.id == Prediction.match_id)
        .filter(
            Prediction.prediction_type == "over_under",
            Prediction.feature_snapshot.isnot(None),
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
        )
        .all()
    )
    rows: list[dict[str, Any]] = []
    for prediction, match in records:
        try:
            snapshot = json.loads(prediction.feature_snapshot)
        except (TypeError, ValueError):
            continue
        trace = snapshot.get("dc_guard") or {}
        legacy = trace.get("legacy_lambda")
        guarded = trace.get("guarded_lambda")
        if not legacy or not guarded:
            continue
        rows.append(
            {
                "match_id": match.id,
                "league": match.league,
                "match_date": match.match_date.isoformat() if match.match_date else None,
                "eligible": trace.get("eligible") is True,
                "mode": trace.get("mode"),
                "legacy_lambda": legacy,
                "guarded_lambda": guarded,
                "actual_total": int(match.home_score) + int(match.away_score),
            }
        )
    return rows


def run(
    db: Any | None = None,
    *,
    source: str = "forward-shadow",
    historical_records: list[Any] | None = None,
) -> dict[str, Any]:
    owns_session = db is None
    if owns_session:
        from backend.models.database import SessionLocal

        db = SessionLocal()
    try:
        if source == "forward-shadow":
            report = evaluate_guard_rows(load_guard_rows(db))
            report["source"] = "forward_shadow"
            report["historical_preliminary"] = False
            report["forward_confirmation_required"] = False
            return report
        if source == "historical-replay":
            rows, replay_summary = replay_historical_guard_rows(
                db,
                records=historical_records,
            )
            return evaluate_historical_guard_rows(rows, replay_summary)
        raise ValueError(f"unsupported source={source!r}")
    finally:
        if owns_session:
            db.close()


def _under_2_5_probability(home_lambda: float, away_lambda: float) -> float:
    probabilities = _compute_ensemble_markets(home_lambda, away_lambda)
    return 1.0 - float(probabilities["ou_table"]["2.5"]) / 100.0


def _logloss(probability: float, actual: float) -> float:
    probability = max(1e-6, min(1 - 1e-6, probability))
    return -(
        actual * math.log(probability)
        + (1 - actual) * math.log(1 - probability)
    )


def _interval(values: Any) -> dict[str, Any]:
    values = list(values)
    if not values:
        return {"estimate": None, "ci95_low": None, "ci95_high": None, "n": 0}
    estimate = mean(values)
    margin = 0.0 if len(values) < 2 else 1.96 * stdev(values) / math.sqrt(len(values))
    return {
        "estimate": round(estimate, 6),
        "ci95_low": round(estimate - margin, 6),
        "ci95_high": round(estimate + margin, 6),
        "n": len(values),
    }


def _metrics(rows: list[dict[str, float]], probability_key: str) -> dict[str, Any]:
    if not rows:
        return {"n": 0, "brier": None, "logloss": None, "absolute_calibration_bias": None}
    brier = mean((row[probability_key] - row["actual"]) ** 2 for row in rows)
    logloss = mean(_logloss(row[probability_key], row["actual"]) for row in rows)
    bias = abs(mean(row[probability_key] for row in rows) - mean(row["actual"] for row in rows))
    return {
        "n": len(rows),
        "brier": round(brier, 6),
        "logloss": round(logloss, 6),
        "absolute_calibration_bias": round(bias, 6),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        choices=("forward-shadow", "historical-replay"),
        default="forward-shadow",
        help="Evaluation cohort source (default: forward-shadow)",
    )
    parser.add_argument("--output-json", help="Optional path for the read-only report")
    args = parser.parse_args()
    report = run(source=args.source)
    payload = json.dumps(report, indent=2, sort_keys=True)
    print(payload)
    if args.output_json:
        output_path = Path(args.output_json)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8") as handle:
            handle.write(payload + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
