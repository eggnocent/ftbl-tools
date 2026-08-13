"""Read-only technical report for the exact V3.2-512 shadow treatment."""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from statistics import median
from typing import Any

from backend.core.deepseek_compact_candidate import ACTIVE_V2_TREATMENT_ID
from backend.core.deepseek_v32_shadow_mirror import (
    V32_SHADOW_MIRROR_TREATMENT_ID, load_v32_shadow_mirror_config,
)
from backend.models.database import EvaluationTreatment, LLMV32ShadowObservation, SessionLocal


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * q
    low, high = math.floor(rank), math.ceil(rank)
    return ordered[low] if low == high else ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _distribution(values: list[float]) -> dict[str, float | None]:
    return {
        "n": len(values), "median": median(values) if values else None,
        "p90": _percentile(values, 0.90), "p95": _percentile(values, 0.95),
        "min": min(values) if values else None, "max": max(values) if values else None,
    }


def _technical_view(rows: list[LLMV32ShadowObservation], unique_target: int) -> dict[str, Any] | None:
    selected: list[LLMV32ShadowObservation] = []
    match_ids: set[int] = set()
    for row in rows:
        if not row.eligible or row.status.startswith("SKIPPED_") or row.status == "STARTED":
            continue
        selected.append(row)
        match_ids.add(row.match_id)
        if len(match_ids) >= unique_target:
            break
    if len(match_ids) < unique_target:
        return None
    n = len(selected)
    return {
        "unique_matches": len(match_ids), "observations": n,
        "valid": sum(row.status == "VALID" for row in selected),
        "truncations": sum(row.status == "LENGTH_TRUNCATED" for row in selected),
        "schema_valid_rate": sum(row.schema_valid is True for row in selected) / n if n else None,
        "semantic_valid_rate": sum(row.semantic_valid is True for row in selected) / n if n else None,
        "odds_leakage": sum(row.odds_leakage is True for row in selected),
        "pit_violations": sum(row.pit_valid is not True for row in selected),
    }


def build_shadow_collection_report(
    db, *, treatment_id: str = V32_SHADOW_MIRROR_TREATMENT_ID,
) -> dict[str, Any]:
    if treatment_id != V32_SHADOW_MIRROR_TREATMENT_ID:
        raise ValueError("V32_SHADOW_REPORT_EXACT_TREATMENT_REQUIRED")
    rows = (
        db.query(LLMV32ShadowObservation)
        .filter_by(treatment_id=treatment_id)
        .order_by(LLMV32ShadowObservation.created_at.asc(), LLMV32ShadowObservation.id.asc())
        .all()
    )
    config = load_v32_shadow_mirror_config()
    treatment = db.query(EvaluationTreatment).filter_by(treatment_id=treatment_id).one_or_none()
    active_v2 = db.query(EvaluationTreatment).filter_by(treatment_id=ACTIVE_V2_TREATMENT_ID).one_or_none()
    eligible = [row for row in rows if row.eligible]
    provider_rows = [row for row in eligible if not row.status.startswith("SKIPPED_") and row.status != "STARTED"]
    provider_success = [row for row in provider_rows if row.status != "PROVIDER_FAILURE"]
    valid = [row for row in provider_rows if row.status == "VALID"]
    latencies = [float(row.latency_ms) for row in provider_rows if row.latency_ms is not None]
    completion = [float(row.completion_tokens) for row in provider_rows if row.completion_tokens is not None]
    pairs = [row for row in valid if (row.v2_pair_json or {}).get("v2_valid") is True]
    assessment_agree = sum((row.v2_pair_json or {}).get("assessment") == row.assessment for row in pairs)
    target_agree = sum((row.v2_pair_json or {}).get("target_outcome") == row.target_outcome for row in pairs)
    response_groups = Counter(row.response_hash for row in provider_rows if row.response_hash)
    snapshot_by_response: dict[str, set[str]] = {}
    for row in provider_rows:
        if row.response_hash:
            snapshot_by_response.setdefault(row.response_hash, set()).add(str(row.evidence_snapshot_id))
    cross_snapshot_reuse = {
        response_hash: len(snapshot_ids) for response_hash, snapshot_ids in snapshot_by_response.items()
        if len(snapshot_ids) > 1
    }
    n = len(provider_rows)
    review5, review10 = _technical_view(rows, 5), _technical_view(rows, 10)
    technically_stable = bool(
        review5 and review5["truncations"] == 0 and review5["odds_leakage"] == 0
        and review5["pit_violations"] == 0 and review5["schema_valid_rate"] >= 0.95
        and review5["semantic_valid_rate"] >= 0.95
    )
    return {
        "treatment_id": treatment_id,
        "collection_start": min(
            (row.created_at.isoformat() for row in rows),
            default=config.get("collection_start_at"),
        ),
        "treatment_state": treatment.state if treatment else "UNREGISTERED",
        "promotion_decision": treatment.promotion_decision if treatment else None,
        "production_effect": "NONE", "shadow_only": True,
        "active_v2": {
            "treatment_id": ACTIVE_V2_TREATMENT_ID,
            "state": active_v2.state if active_v2 else "UNREGISTERED",
            "promotion_decision": active_v2.promotion_decision if active_v2 else None,
            "kill_switch_active": active_v2.kill_switch_active if active_v2 else None,
            "unchanged_by_report": True,
        },
        "total_observations": len(rows),
        "unique_matches": len({row.match_id for row in eligible}),
        "unique_provider_observed_matches": len({row.match_id for row in provider_rows}),
        "eligible_observations": len(eligible),
        "success": len(provider_success),
        "valid_responses": len(valid),
        "schema_valid": sum(row.schema_valid is True for row in provider_rows),
        "semantic_valid": sum(row.semantic_valid is True for row in provider_rows),
        "truncations": sum(row.status == "LENGTH_TRUNCATED" for row in provider_rows),
        "schema_failures": sum(row.schema_valid is False for row in provider_rows),
        "semantic_failures": sum(row.schema_valid is True and row.semantic_valid is False for row in provider_rows),
        "evidence_mismatch": sum(row.evidence_valid is False for row in provider_rows),
        "fabricated_evidence_ids": sum(
            len(set((row.claims_json or {}).get("claimed_evidence_ids") or [])
                - set((row.evidence_json or {}).get("prompt_evidence_ids") or []))
            for row in provider_rows
        ),
        "odds_leakage": sum(row.odds_leakage is True for row in provider_rows),
        "pit_violations": sum(row.pit_valid is not True for row in eligible),
        "provider_failures": sum(row.status == "PROVIDER_FAILURE" for row in provider_rows),
        "shadow_calls_started": n + sum(row.status == "STARTED" for row in rows),
        "shadow_calls_skipped_evidence": sum(row.status == "SKIPPED_EVIDENCE" for row in rows),
        "shadow_calls_skipped_budget": sum(row.status == "SKIPPED_BUDGET" for row in rows),
        "shadow_success": len(provider_success),
        "shadow_invalid": len(provider_success) - len(valid),
        "latency_ms": _distribution(latencies),
        "completion_tokens": _distribution(completion),
        "completion_token_counts": dict(sorted(Counter(str(row.completion_tokens) for row in provider_rows).items())),
        "assessment_distribution": dict(sorted(Counter(str(row.assessment or "unavailable") for row in provider_rows).items())),
        "target_distribution": dict(sorted(Counter(str(row.target_outcome or "unavailable") for row in provider_rows).items())),
        "evidence_basis_distribution": dict(sorted(Counter(
            str(((row.evidence_json or {}).get("composition") or {}).get("evidence_regime") or "unavailable")
            for row in eligible
        ).items())),
        "claim_type_distribution": dict(sorted(Counter(
            str(claim.get("claim_type")) for row in valid
            for claim in (row.claims_json or {}).get("claims") or []
        ).items())),
        "response_hashes": {"unique": len(response_groups), "counts": dict(sorted(response_groups.items())),
                            "cross_snapshot_identical": cross_snapshot_reuse},
        "paired_v2": {
            "valid_pair_count": len(pairs),
            "assessment_agreement": assessment_agree / len(pairs) if pairs else None,
            "target_outcome_agreement": target_agree / len(pairs) if pairs else None,
        },
        "technical_review_5_match": review5,
        "technical_review_10_match": review10,
        "recommendation": "V3_2_ELIGIBLE_FOR_CANARY_REVIEW" if technically_stable else "KEEP_V2",
        "auto_promotion": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    db = SessionLocal()
    try:
        report = build_shadow_collection_report(db)
    finally:
        db.close()
    print(json.dumps(report, indent=2, sort_keys=True, default=str) if args.json else report)


if __name__ == "__main__":
    main()
