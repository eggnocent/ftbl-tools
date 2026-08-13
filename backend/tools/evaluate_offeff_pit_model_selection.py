"""Evaluate research-only OffEff policies from immutable prediction snapshots.

This tool has no production write path.  Rows without a frozen
``offeff_pit_v1`` capture are excluded rather than replayed from current DB
state, so historical mutable TeamStats cannot select a finishing policy.

Usage:
    venv/bin/python -m backend.tools.evaluate_offeff_pit_model_selection \
        --folds 3 --output-json reports/offeff_pit_model_selection.json
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
from typing import Any

from backend.core.prediction.offeff_pit_model_selection import (
    ALL_VARIANTS,
    evaluate_walk_forward,
    observation_from_frozen_payload,
)


def load_pit_observations(db) -> tuple[list, dict[str, int]]:
    """Load only settled 1X2 rows with complete pre-OffEff frozen provenance."""
    from backend.models.database import Match, Prediction

    exclusions: Counter[str] = Counter()
    observations = []
    rows = db.query(Prediction, Match).join(Match, Prediction.match_id == Match.id).filter(
        Prediction.prediction_type == "1x2",
        Prediction.feature_snapshot.isnot(None),
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
    ).all()
    for prediction, match in rows:
        # Classify point-in-time eligibility before inspecting the new capture,
        # so the audit distinguishes an old retrospective snapshot from a
        # pre-kickoff snapshot that merely predates this research ledger.
        if prediction.snapshot_created_at is None:
            exclusions["PREDICTION_AS_OF_MISSING"] += 1
            continue
        if match.match_date is None:
            exclusions["KICKOFF_MISSING"] += 1
            continue
        if prediction.snapshot_created_at >= match.match_date:
            exclusions["POST_KICKOFF_PREDICTION"] += 1
            continue
        try:
            snapshot = json.loads(prediction.feature_snapshot or "{}")
        except (TypeError, ValueError):
            exclusions["FEATURE_SNAPSHOT_INVALID"] += 1
            continue
        capture = snapshot.get("offeff_pit_v1")
        if not isinstance(capture, dict):
            exclusions["FROZEN_PRE_OFFEFF_CAPTURE_MISSING"] += 1
            continue
        payload = {
            **capture,
            "match_id": match.id,
            "prediction_as_of": capture.get("prediction_as_of") or (
                prediction.snapshot_created_at.isoformat()
            ),
            "kickoff": capture.get("kickoff") or (
                match.match_date.isoformat()
            ),
            "league": capture.get("league") or match.league,
            "season": match.season,
            "home_team": match.home_team,
            "away_team": match.away_team,
            "home_goals": match.home_score,
            "away_goals": match.away_score,
        }
        observation, reason = observation_from_frozen_payload(payload)
        if observation is None:
            exclusions[reason] += 1
            continue
        observations.append(observation)
    return observations, dict(exclusions)


def run(*, folds: int = 3, output_json: str | None = None) -> dict[str, Any]:
    from backend.models.database import SessionLocal

    db = SessionLocal()
    try:
        observations, exclusions = load_pit_observations(db)
    finally:
        db.close()
    report = evaluate_walk_forward(observations, variants=ALL_VARIANTS, folds=folds)
    report.update({
        "tool": "evaluate_offeff_pit_model_selection",
        "dataset": {
            "pit_eligible": len(observations),
            "excluded": sum(exclusions.values()),
            "exclusion_reasons": exclusions,
        },
        "used_for_final_prediction": False,
        "production_write": False,
    })
    if output_json:
        Path(output_json).write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="PIT OffEff walk-forward model selection (research only)")
    parser.add_argument("--folds", type=int, default=3)
    parser.add_argument("--output-json")
    args = parser.parse_args()
    report = run(folds=args.folds, output_json=args.output_json)
    print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    main()
