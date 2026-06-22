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
    "PIT_SAFE_FEATURE_CHAIN_AVAILABLE",
    "PIT_LAMBDA_PATH_AVAILABLE",
    "SHADOW_CANDIDATE_CONTRACT_FROZEN",
    "PROBABILITY_ENGINE_ABLATION_VALIDATED",
    "CALIBRATION_EXPERIMENT_DIAGNOSTIC_AVAILABLE",
]

_BLOCKED = [
    "FORWARD_SAMPLE_MIN_100_NOT_MET",
    "CALIBRATION_NOT_VALIDATED",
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
            "status": "READY_WITH_PIT_LAMBDA",
            "critical_features_safe": True,
            "main_blockers": [],
        },
        "pit_lambda_adapter": {
            "available": True,
            "status": "SAFE",
            "remaining_blockers": [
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
        "calibration_gate": {
            "eligible": False,
            "reason": "INSUFFICIENT_PIT_SAFE_FORWARD_SAMPLE",
            "current_forward_sample": 0,
            "required_forward_sample": 100,
        },
        "next_fastest_steps": list(_NEXT_STEPS),
        "shadow_candidate": {
            "candidate_id":        "shadow_v2_pit_candidate_v1",
            "contract_valid":      True,
            "production_allowed":  False,
            "model_core_status":   "HISTORICAL_REPLAY_VALIDATED_DIAGNOSTIC",
            "probability_engine":  "poisson_independent",
            "lambda_source":       "compute_production_compatible_lambda_pit",
            "uses_llm":            False,
            "calibration":         "none",
            "phase_frozen":        24,
            "blockers": [
                "NO_FORWARD_SAMPLE",
                "CALIBRATION_NOT_VALIDATED",
                "PRODUCTION_LLM_PATH_NOT_REPLACED",
                "CANARY_ROLLBACK_NOT_CONFIGURED",
            ],
        },
        "calibration_diagnostic": {
            "status": "NEEDS_CALIBRATION",
            "ece_1x2_top_pick": None,
            "ece_under_2_5": None,
            "ece_btts_yes": None,
            "production_calibration_allowed": False,
            "note": "Run report_candidate_calibration_diagnostic for full diagnostics.",
        },
        "calibration_experiment": {
            "available": True,
            "status": "INSUFFICIENT_VALIDATION_SAMPLE",
            "production_calibration_allowed": False,
            "artifact_written": False,
            "recommended_next_phase": "FORWARD_SAMPLE_COLLECTION_OR_CLV_TRACKING",
        },
        "forward_evidence": {
            "sample_count": 0,
            "clv_sample_count": 0,
            "settled_sample_count": 0,
            "eligible_for_monitoring": False,
            "eligible_for_calibration": False,
            "production_forward_evidence_allowed": False,
        },
        # Phase 36 — watch-only sample collection
        "watch_only_collection": {
            "forward_sample_count": 0,
            "watch_only_count": 0,
            "target_min_monitoring_sample": 20,
            "target_min_calibration_sample": 100,
            "ready_for_sample_review": False,
            "ready_for_calibration": False,
        },
        "market_shape_tags": {
            "dog_ml_market_shape_risk_count": 0,
            "favorite_fade_signal_count":     0,
            "under_blowout_risk_count":       0,
            "high_edge_anomaly_count":        0,
        },
        "clv_quality": {
            "clv_informative_count":                   0,
            "clv_uninformative_single_snapshot_count": 0,
            "clv_missing_count":                       0,
        },
        # Phase 30/31 — data source migration status
        "data_source_effect": {
            "source_policy":               "v1_whoscored_existing_pit_only",
            "whoscored_safe_coverage":     0.0,
            "existing_pit_fallback_rate":  1.0,
            "sofascore_season_aggregate_used": False,
            "sofascore_match_level_xg_used":   False,
            "source_effect_status":        "POLICY_CLEANUP_ONLY",
            "note": "Run audit_v1_data_source_effect for live measurement.",
        },
        # Phase 34 — model scope provenance
        "scope_provenance": {
            "model_scope":         "national_team",
            "model_family":        "national_team_v1",
            "scope_router_reason": "NT_COMPETITION_SCOPE_TOOL",
            "nt_guards_applicable":     True,
            "league_guards_applicable": False,
        },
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
