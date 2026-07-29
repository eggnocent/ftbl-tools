"""Report source-arbitration evidence readiness from frozen eval snapshots.

Passing the statistical gates makes the policy eligible for human review only.
This report never changes runtime mode, canary percentage, or prediction rows.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from backend.core.eval.source_arbitration_eval import (
    DEFAULT_BOOTSTRAP_SAMPLES,
    DEFAULT_BOOTSTRAP_SEED,
)
from backend.core.prediction.source_arbitration import validate_arbitration_mode
from backend.tools.replay_source_arbitration_ablation import (
    _read_records,
    run as run_ablation,
)


def run(
    *,
    records: Sequence[Any] | None = None,
    input_json: str | Path | None = None,
    ablation_report: Mapping[str, Any] | None = None,
    db: Any | None = None,
    evaluation_group_id: str | None = None,
    policy_version: str | None = None,
    bootstrap_samples: int = DEFAULT_BOOTSTRAP_SAMPLES,
    bootstrap_seed: int = DEFAULT_BOOTSTRAP_SEED,
    output_json: str | Path | None = None,
    runtime_mode: str | None = None,
) -> dict[str, Any]:
    if records is not None and input_json is not None:
        raise ValueError("pass either records or input_json, not both")
    if records is None and input_json is not None:
        records = _read_records(input_json)
    if ablation_report is None:
        ablation_report = run_ablation(
            records=records,
            db=db,
            evaluation_group_id=evaluation_group_id,
            policy_version=policy_version,
            bootstrap_samples=bootstrap_samples,
            bootstrap_seed=bootstrap_seed,
        )

    gate = dict(ablation_report.get("promotion_gate") or {})
    eligible = bool(gate.get("eligible_for_manual_approval", False))
    gate_blockers = gate.get("blockers")
    blockers = (
        list(gate_blockers)
        if gate_blockers is not None
        else ["MISSING_EVALUATION_REPORT"]
    )
    output = {
        "tool": "report_source_arbitration_readiness",
        "policy_version": (
            policy_version or ablation_report.get("policy_version")
        ),
        "current_runtime_mode": validate_arbitration_mode(runtime_mode),
        "ready_for_manual_approval": eligible,
        "ready_for_production": False,
        "automatic_promotion_allowed": False,
        "manual_approval_required": True,
        "recommended_next_stage": (
            "MANUAL_APPROVAL_THEN_5_PERCENT_CANARY"
            if eligible
            else "CONTINUE_SHADOW_EVIDENCE_COLLECTION"
        ),
        "blockers": blockers,
        "promotion_gate": gate,
        "match_universe": ablation_report.get("match_universe") or {},
        "resolved_hybrid_vs_legacy": (
            (ablation_report.get("paired_comparisons_vs_legacy") or {}).get(
                "resolved_hybrid"
            )
            or {}
        ),
        "metrics_by_mode": ablation_report.get("metrics_by_mode") or {},
        "canary_sequence_after_manual_approval": [5, 25, 50, 100],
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
    print("Source Arbitration Readiness")
    print(f"  manual review eligible: {report['ready_for_manual_approval']}")
    print(f"  production active: {report['ready_for_production']}")
    print(f"  next stage: {report['recommended_next_stage']}")
    if report["blockers"]:
        print(f"  blockers: {', '.join(report['blockers'])}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Report source-arbitration promotion readiness"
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
