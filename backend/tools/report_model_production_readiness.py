"""
Model Production-Readiness Report — Phase 14.

Single source of truth for whether the shadow model is production-ready. Rolls
up the state established across Phases 9-14: what has been achieved (passed) and
what still blocks production (blocked), with the fastest next steps. Audit-only,
no DB writes.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_PASSED = [
    "DC_NT_DIAGNOSTIC_VALIDATION",
    "LLM_FREE_SHADOW_PATH_AVAILABLE",
    "QUOTE_BINDING_ENFORCED",
    "ROBUSTNESS_AUDIT_AVAILABLE",
    "CORRELATED_MARKET_GROUPING_AVAILABLE",
]

_BLOCKED = [
    "FORWARD_SAMPLE_MIN_100_NOT_MET",
    "CALIBRATION_NOT_VALIDATED",
    "PIT_SAFE_FEATURES_NOT_PROVEN",
    "PRODUCTION_LLM_DECISION_PATH_NOT_REPLACED",
    "CANARY_ROLLBACK_NOT_CONFIGURED",
]

_NEXT_STEPS = [
    "freeze real pre-kickoff forward samples",
    "validate calibration after enough samples",
    "canary shadow-vs-production comparison",
]


def run(output_json: str | None = None) -> dict:
    """Produce the production-readiness report. No DB writes."""
    out = {
        "tool": "report_model_production_readiness",
        "ready_for_production": False,
        "current_stage": "SHADOW_PRODUCTION_CANDIDATE_PREP",
        "passed": list(_PASSED),
        "blocked": list(_BLOCKED),
        "pit_safe_feature_contract": {
            "available": True,
            # Default (non-PIT) decision path is still BLOCKED; the PIT adapter
            # below provides the leak-free path that flips team_stats/variance/λ
            # to SAFE when enabled (use_pit_lambda=True).
            "status": "BLOCKED",
            "critical_features_safe": False,
            "main_blockers": [
                "TEAM_STATS_VARIANCE_CUTOFF_UNKNOWN",
                "TEAM_STATS_CUTOFF_UNKNOWN",
                "LAMBDA_DERIVED_FROM_NON_PIT_TEAM_STATS",
                "HISTORICAL_FEATURES_NOT_FULLY_POINT_IN_TIME_SAFE",
            ],
        },
        "pit_lambda_adapter": {
            "available": True,
            # PARTIAL: PIT lambda computes leak-free (as-of goals/xG + leak-free DC),
            # but decisions can flip vs non-PIT.
            "status": "PARTIAL",
            "remaining_blockers": [
                "EDGE_MAY_FLIP_UNDER_PIT_LAMBDA",
                "NO_FORWARD_SAMPLE_YET",
                "CALIBRATION_NOT_VALIDATED",
            ],
        },
        "pit_synthetic_xg_adapter": {
            "available": True,
            # PARTIAL: leak-free match-level xG used when present, else PIT-safe
            # goals fallback (SAFE_UNAVAILABLE). SYNTHETIC_XG_CUTOFF_UNKNOWN removed.
            "status": "PARTIAL",
            "safe_unavailable_fallback": True,
            "remaining_blockers": [
                "NO_FORWARD_SAMPLE_YET",
                "CALIBRATION_NOT_VALIDATED",
            ],
        },
        "next_fastest_steps": list(_NEXT_STEPS),
        "used_for_final_prediction": False,
        "production_write": False,
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[readiness] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*64}")
    print("Model Production-Readiness Report — Phase 14")
    print(f"{'='*64}")
    print(f"  ready_for_production: {out['ready_for_production']}")
    print(f"  current_stage: {out['current_stage']}")
    print("  passed:")
    for p in out["passed"]:
        print(f"    ✓ {p}")
    print("  blocked:")
    for b in out["blocked"]:
        print(f"    ✗ {b}")
    print("  next_fastest_steps:")
    for s in out["next_fastest_steps"]:
        print(f"    → {s}")
    print('='*64 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Model Production-Readiness Report (Phase 14)")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(output_json=args.output_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
