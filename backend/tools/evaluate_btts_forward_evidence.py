"""Read-only promotion report for immutable BTTS forward evidence."""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from typing import Any, Iterable


PRODUCTION_ARM = "production_directional_v2"
SHADOW_ARM = "shadow_pit_logit_v2"
MIN_SETTLED = 300
MIN_DIRECTION_SETTLED = 100


def _arm(row: Any) -> str:
    return str(getattr(row, "selector_arm", None) or PRODUCTION_ARM)


def _actual(row: Any) -> int | None:
    if getattr(row, "settlement_result", None) == "WIN":
        return 1
    if getattr(row, "settlement_result", None) == "LOSS":
        return 0
    return None


def _average(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 6) if values else None


def _metrics(rows: list[Any]) -> dict[str, Any]:
    profits = [float(row.profit_units) for row in rows if getattr(row, "profit_units", None) is not None]
    clv = [float(row.clv) for row in rows if getattr(row, "clv", None) is not None]
    pairs = [
        (float(row.model_probability), actual)
        for row in rows
        if getattr(row, "model_probability", None) is not None
        and (actual := _actual(row)) is not None
    ]
    probs, actuals = zip(*pairs) if pairs else ((), ())
    brier = _average([(probability - actual) ** 2 for probability, actual in pairs])
    logloss = _average([
        -(actual * math.log(max(1e-9, min(1 - 1e-9, probability)))
          + (1 - actual) * math.log(max(1e-9, min(1 - 1e-9, 1 - probability))))
        for probability, actual in pairs
    ])
    return {
        "n": len(rows),
        "profit_units": round(sum(profits), 6),
        "roi": round(sum(profits) / len(profits), 6) if profits else None,
        "clv_mean": _average(clv),
        "clv_n": len(clv),
        "hit_rate": _average(list(actuals)),
        "probability_n": len(probs),
        "brier": brier,
        "logloss": logloss,
    }


def _dedupe_valid(rows: Iterable[Any]) -> tuple[list[Any], list[dict[str, Any]]]:
    kept: list[Any] = []
    seen: set[tuple[int, str]] = set()
    duplicates: list[dict[str, Any]] = []
    for row in rows:
        if getattr(row, "entry_status", None) != "VALID":
            continue
        key = (int(getattr(row, "match_id")), _arm(row))
        if key in seen:
            duplicates.append({"match_id": key[0], "selector_arm": key[1]})
            continue
        seen.add(key)
        kept.append(row)
    return kept, duplicates


def _valid_settled(rows: Iterable[Any], *, include_gated: bool) -> list[Any]:
    return [
        row for row in rows
        if getattr(row, "entry_status", None) == "VALID"
        and getattr(row, "evidence_status", None) == "ELIGIBLE"
        and getattr(row, "closing_status", None) == "VALID"
        and getattr(row, "settlement_status", None) == "SETTLED"
        and getattr(row, "profit_units", None) is not None
        and (include_gated or not bool(getattr(row, "is_gated", False)))
    ]


def _shadow_after_training(row: Any, artifact: Any | None) -> bool:
    """Keep bootstrap rows structurally out of the candidate evaluation cohort."""
    if artifact is None:
        return True
    debug = getattr(row, "entry_debug_json", None) or {}
    try:
        feature_snapshot_id = int(debug.get("feature_snapshot_id"))
        training_last_id = int(getattr(artifact, "training_snapshot_last_id"))
    except (TypeError, ValueError):
        return False
    return feature_snapshot_id > training_last_id


def build_report(
    rows: Iterable[Any],
    *,
    candidate_arm: str = SHADOW_ARM,
    include_gated: bool = False,
    artifacts: Iterable[Any] | None = None,
) -> dict[str, Any]:
    rows = list(rows)
    unique_rows, duplicates = _dedupe_valid(rows)
    valid = _valid_settled(unique_rows, include_gated=include_gated)
    by_arm: dict[str, list[Any]] = defaultdict(list)
    by_direction: dict[str, list[Any]] = defaultdict(list)
    by_league: dict[str, list[Any]] = defaultdict(list)
    for row in valid:
        by_arm[_arm(row)].append(row)
        by_direction[str(getattr(row, "direction", ""))].append(row)
        match = getattr(row, "match", None)
        by_league[str(getattr(match, "league", "Unknown"))].append(row)

    artifacts = list(artifacts or [])
    artifact = next(
        (item for item in artifacts if getattr(item, "arm", None) == candidate_arm and getattr(item, "status", None) == "FROZEN"),
        None,
    )
    candidate = [row for row in by_arm.get(candidate_arm, []) if _shadow_after_training(row, artifact)]
    production = by_arm.get(PRODUCTION_ARM, [])
    candidate_by_match = {int(row.match_id): row for row in candidate}
    production_by_match = {int(row.match_id): row for row in production}
    paired_ids = sorted(candidate_by_match.keys() & production_by_match.keys())
    paired_candidate = [candidate_by_match[match_id] for match_id in paired_ids]
    paired_production = [production_by_match[match_id] for match_id in paired_ids]
    candidate_metrics = _metrics(paired_candidate)
    production_metrics = _metrics(paired_production)
    direction_counts = Counter(str(row.direction) for row in paired_candidate)

    checks = {
        "no_duplicate_valid_match_arm": not duplicates,
        "min_paired_settled": len(paired_candidate) >= MIN_SETTLED,
        "min_yes_settled": direction_counts["Yes"] >= MIN_DIRECTION_SETTLED,
        "min_no_settled": direction_counts["No"] >= MIN_DIRECTION_SETTLED,
        "roi_outperforms_production": (
            candidate_metrics["roi"] is not None
            and production_metrics["roi"] is not None
            and candidate_metrics["roi"] > production_metrics["roi"]
        ),
        "clv_outperforms_production": (
            candidate_metrics["clv_mean"] is not None
            and production_metrics["clv_mean"] is not None
            and candidate_metrics["clv_mean"] > production_metrics["clv_mean"]
        ),
        "brier_not_worse": (
            candidate_metrics["brier"] is not None
            and production_metrics["brier"] is not None
            and candidate_metrics["brier"] <= production_metrics["brier"]
        ),
        "logloss_not_worse": (
            candidate_metrics["logloss"] is not None
            and production_metrics["logloss"] is not None
            and candidate_metrics["logloss"] <= production_metrics["logloss"]
        ),
    }
    failed = [name for name, passed in checks.items() if not passed]
    return {
        "mode": "FORWARD_ONLY_EXACT_BTTS_1XBET",
        "include_gated": include_gated,
        "note": "Only exact pre-kickoff entries and same-direction closing quotes are evaluable.",
        "status_counts": {
            "entry": dict(Counter(getattr(row, "entry_status", None) for row in rows)),
            "closing": dict(Counter(getattr(row, "closing_status", None) for row in rows)),
            "settlement": dict(Counter(getattr(row, "settlement_status", None) for row in rows)),
            "evidence": dict(Counter(getattr(row, "evidence_status", None) for row in rows)),
        },
        "eligible_settled": len(valid),
        "overall": _metrics(valid),
        "by_arm": {arm: _metrics(items) for arm, items in sorted(by_arm.items())},
        "by_direction": {direction: _metrics(items) for direction, items in sorted(by_direction.items())},
        "by_league": {league: _metrics(items) for league, items in sorted(by_league.items())},
        "integrity": {"duplicate_valid_match_arms": duplicates},
        "shadow_training": {
            "artifact_id": getattr(artifact, "id", None),
            "training_snapshot_last_id": getattr(artifact, "training_snapshot_last_id", None),
            "n_training_samples": getattr(artifact, "n_training_samples", None),
            "candidate_rows_excluded_as_bootstrap": len(by_arm.get(candidate_arm, [])) - len(candidate),
        },
        "promotion_gate": {
            "candidate_arm": candidate_arm,
            "production_arm": PRODUCTION_ARM,
            "paired_settled": len(paired_candidate),
            "paired_candidate": candidate_metrics,
            "paired_production": production_metrics,
            "direction_counts": dict(direction_counts),
            "minimum_paired_settled": MIN_SETTLED,
            "minimum_per_direction": MIN_DIRECTION_SETTLED,
            "eligible": all(checks.values()),
            "failed_checks": failed,
            "checks": checks,
        },
    }


def load_rows(db) -> list[Any]:
    from backend.models.database import BttsForwardEvaluation

    return db.query(BttsForwardEvaluation).order_by(BttsForwardEvaluation.id).all()


def load_artifacts(db) -> list[Any]:
    from backend.models.database import BttsShadowModelArtifact

    return db.query(BttsShadowModelArtifact).order_by(BttsShadowModelArtifact.id).all()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-arm", default=SHADOW_ARM)
    parser.add_argument("--include-gated", action="store_true")
    args = parser.parse_args()
    from backend.models.database import SessionLocal

    db = SessionLocal()
    try:
        report = build_report(
            load_rows(db),
            candidate_arm=args.candidate_arm,
            include_gated=args.include_gated,
            artifacts=load_artifacts(db),
        )
    finally:
        db.close()
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
