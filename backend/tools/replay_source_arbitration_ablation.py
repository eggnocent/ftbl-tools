"""Evaluate frozen team-stat source-arbitration modes.

This tool reads immutable evaluation snapshots (or an exported JSON record
list), joins settled outcomes, and computes one paired five-mode report. It
does not invoke the prediction stack or change production state.

Usage:
    venv/bin/python -m backend.tools.replay_source_arbitration_ablation \
        --policy-version team_stats_source_policy_v2 \
        --output-json /tmp/source_arbitration_ablation.json

    venv/bin/python -m backend.tools.replay_source_arbitration_ablation \
        --input-json /tmp/frozen_source_eval_records.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Sequence

from backend.core.eval.source_arbitration_eval import (
    ARBITRATION_MODES,
    DEFAULT_BOOTSTRAP_SAMPLES,
    DEFAULT_BOOTSTRAP_SEED,
    build_five_mode_report,
    load_records_from_db,
)
from backend.core.prediction.source_arbitration import POLICY_VERSION


def _read_records(path: str | Path) -> list[dict[str, Any]]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("records"), list):
        return payload["records"]
    raise ValueError("input JSON must be a record list or {'records': [...]}")


def run(
    *,
    records: Sequence[Any] | None = None,
    input_json: str | Path | None = None,
    db: Any | None = None,
    evaluation_group_id: str | None = None,
    policy_version: str | None = None,
    bootstrap_samples: int = DEFAULT_BOOTSTRAP_SAMPLES,
    bootstrap_seed: int = DEFAULT_BOOTSTRAP_SEED,
    output_json: str | Path | None = None,
) -> dict[str, Any]:
    if records is not None and input_json is not None:
        raise ValueError("pass either records or input_json, not both")
    if records is None and input_json is not None:
        records = _read_records(input_json)
    effective_policy_version = policy_version
    if (
        records is None
        and evaluation_group_id is None
        and effective_policy_version is None
    ):
        effective_policy_version = POLICY_VERSION
    owns_session = records is None and db is None
    session = db
    if records is None:
        if session is None:
            from backend.models.database import SessionLocal

            session = SessionLocal()
        try:
            records = load_records_from_db(
                session,
                evaluation_group_id=evaluation_group_id,
                policy_version=effective_policy_version,
            )
        finally:
            if owns_session:
                session.close()

    report = build_five_mode_report(
        list(records),
        bootstrap_samples=bootstrap_samples,
        bootstrap_seed=bootstrap_seed,
    )
    output = {
        "tool": "replay_source_arbitration_ablation",
        "evaluation_group_id": evaluation_group_id,
        "policy_version": effective_policy_version,
        "modes": list(ARBITRATION_MODES),
        **report,
        "llm_called": False,
        "used_for_final_prediction": False,
        "production_write": False,
    }
    if output_json is not None:
        Path(output_json).write_text(
            json.dumps(output, indent=2, sort_keys=True, default=str),
            encoding="utf-8",
        )
    return output


def _print_summary(report: dict[str, Any]) -> None:
    universe = report["match_universe"]
    gate = report["promotion_gate"]
    comparison = report["paired_comparisons_vs_legacy"]["resolved_hybrid"]
    print("Source Arbitration Ablation")
    print(f"  complete pairs: {universe['complete_paired_groups']}")
    print(
        "  resolved_hybrid delta log loss: "
        f"{comparison['mean_delta_log_loss_1x2']}"
    )
    print(
        "  resolved_hybrid delta Brier: "
        f"{comparison['mean_delta_brier_1x2']}"
    )
    print(f"  decision: {gate['decision']}")
    if gate["blockers"]:
        print(f"  blockers: {', '.join(gate['blockers'])}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Replay frozen source-arbitration evaluation snapshots"
    )
    parser.add_argument("--input-json")
    parser.add_argument("--output-json")
    parser.add_argument("--evaluation-group-id")
    parser.add_argument("--policy-version")
    parser.add_argument(
        "--bootstrap-samples",
        type=int,
        default=DEFAULT_BOOTSTRAP_SAMPLES,
    )
    parser.add_argument(
        "--bootstrap-seed",
        type=int,
        default=DEFAULT_BOOTSTRAP_SEED,
    )
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    records = _read_records(args.input_json) if args.input_json else None
    output = run(
        records=records,
        evaluation_group_id=args.evaluation_group_id,
        policy_version=args.policy_version,
        bootstrap_samples=args.bootstrap_samples,
        bootstrap_seed=args.bootstrap_seed,
        output_json=args.output_json,
    )
    if not args.quiet:
        _print_summary(output)


if __name__ == "__main__":
    main()
