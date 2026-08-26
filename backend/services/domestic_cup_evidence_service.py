"""Orchestration for one idempotent domestic-cup forward-evidence cycle."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import math
from typing import Any, Mapping

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.prediction.domestic_cup_match_state_shadow import (
    load_match_state_artifact,
)
from backend.core.prediction.domestic_cup_policy import (
    DOMESTIC_CUP_POLICY_CHECKSUM,
    DOMESTIC_CUP_POLICY_VERSION,
)
from backend.core.prediction.domestic_cup_policy_evaluator import (
    evaluate_policy_evidence,
)
from backend.core.prediction.domestic_cup_strength_shadow import (
    load_strength_artifact,
)
from backend.models.database import (
    DomesticCupEvidenceRun,
    DomesticCupPolicyDecisionRow,
    DomesticCupPolicyResult,
)
from backend.services.domestic_cup_policy_service import (
    apply_rollout_change,
    load_rollout_authority,
    settle_policy_decisions,
)


def _canonical_hash(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(
        dict(value), sort_keys=True, separators=(",", ":"), default=str,
    ).encode()).hexdigest()


def _evidence_rows(db: Session) -> list[dict[str, Any]]:
    rows = (
        db.query(DomesticCupPolicyDecisionRow, DomesticCupPolicyResult)
        .join(
            DomesticCupPolicyResult,
            DomesticCupPolicyResult.decision_id == DomesticCupPolicyDecisionRow.id,
        )
        .filter(
            DomesticCupPolicyDecisionRow.policy_version
            == DOMESTIC_CUP_POLICY_VERSION,
            DomesticCupPolicyDecisionRow.policy_checksum
            == DOMESTIC_CUP_POLICY_CHECKSUM,
        )
        .order_by(
            DomesticCupPolicyDecisionRow.captured_at,
            DomesticCupPolicyDecisionRow.id,
        )
        .all()
    )
    return [
        {
            "decision_id": decision.decision_id,
            "result_id": result.result_id,
            "match_id": decision.match_id,
            "competition_key": decision.competition_key,
            "season_key": decision.season_key,
            "captured_at": decision.captured_at,
            "is_pre_kickoff": bool(decision.is_pre_kickoff),
            "policy_version": decision.policy_version,
            "policy_checksum": decision.policy_checksum,
            "artifact_versions": dict(decision.artifact_versions_json or {}),
            "input_scope": dict(decision.input_scope_json or {}),
            "match_state": dict(decision.match_state_json or {}),
            "effective_arm": decision.effective_arm,
            "used_for_final_prediction": bool(decision.used_for_final_prediction),
            "published_lambda": dict(decision.published_lambda_json or {}),
            "candidate_lambdas": dict(decision.candidate_lambdas_json or {}),
            "metrics": dict(result.metrics_json or {}),
        }
        for decision, result in rows
    ]


def _decision_rows(db: Session) -> list[dict[str, Any]]:
    decisions = db.query(DomesticCupPolicyDecisionRow).filter(
        DomesticCupPolicyDecisionRow.policy_version
        == DOMESTIC_CUP_POLICY_VERSION,
        DomesticCupPolicyDecisionRow.policy_checksum
        == DOMESTIC_CUP_POLICY_CHECKSUM,
    ).order_by(
        DomesticCupPolicyDecisionRow.captured_at,
        DomesticCupPolicyDecisionRow.id,
    ).all()
    return [
        {
            "decision_id": decision.decision_id,
            "match_id": decision.match_id,
            "competition_key": decision.competition_key,
            "season_key": decision.season_key,
            "captured_at": decision.captured_at,
            "is_pre_kickoff": bool(decision.is_pre_kickoff),
            "policy_version": decision.policy_version,
            "policy_checksum": decision.policy_checksum,
            "artifact_versions": dict(decision.artifact_versions_json or {}),
            "input_scope": dict(decision.input_scope_json or {}),
            "match_state": dict(decision.match_state_json or {}),
            "effective_arm": decision.effective_arm,
            "used_for_final_prediction": bool(decision.used_for_final_prediction),
            "published_lambda": dict(decision.published_lambda_json or {}),
            "candidate_lambdas": dict(decision.candidate_lambdas_json or {}),
            "published_probabilities": dict(
                decision.published_probabilities_json or {}
            ),
            "candidate_probabilities": dict(
                decision.candidate_probabilities_json or {}
            ),
        }
        for decision in decisions
    ]


def _legacy_evidence_summary(db: Session) -> dict[str, Any]:
    legacy = db.query(DomesticCupPolicyDecisionRow).filter(
        (DomesticCupPolicyDecisionRow.policy_version
         != DOMESTIC_CUP_POLICY_VERSION)
        | (DomesticCupPolicyDecisionRow.policy_checksum
           != DOMESTIC_CUP_POLICY_CHECKSUM)
    ).all()
    decision_ids = [row.id for row in legacy]
    settled = (
        db.query(DomesticCupPolicyResult).filter(
            DomesticCupPolicyResult.decision_id.in_(decision_ids)
        ).count()
        if decision_ids else 0
    )
    return {
        "decisions": len(legacy),
        "settled_results": settled,
        "policy_versions": sorted({str(row.policy_version) for row in legacy}),
    }


def _production_boundary_violations(rows: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    arm_keys = {
        "CONTROL": "control",
        "STRENGTH": "strength",
        "MATCH_STATE": "match_state",
        "JOINT": "joint",
    }
    violations: list[dict[str, Any]] = []
    for row in rows:
        reasons: list[str] = []
        arm = str(row.get("effective_arm") or "CONTROL")
        arm_key = arm_keys.get(arm)
        expected = dict(row.get("candidate_lambdas") or {}).get(arm_key)
        expected_probabilities = dict(
            dict(row.get("candidate_probabilities") or {}).get(arm_key) or {}
        )
        published_probabilities = dict(row.get("published_probabilities") or {})
        if row.get("policy_version") != DOMESTIC_CUP_POLICY_VERSION:
            reasons.append("POLICY_VERSION_DRIFT")
        if row.get("policy_checksum") != DOMESTIC_CUP_POLICY_CHECKSUM:
            reasons.append("POLICY_CHECKSUM_DRIFT")
        if expected is None or dict(row.get("published_lambda") or {}) != dict(expected):
            reasons.append("PUBLISHED_ARM_MISMATCH")
        probability_fields = ("p1x2", "btts", "over_2_5")
        if any(
            published_probabilities.get(key) != expected_probabilities.get(key)
            for key in probability_fields
        ):
            reasons.append("PUBLISHED_PROBABILITY_MISMATCH")
        if bool(row.get("used_for_final_prediction")) != (arm != "CONTROL"):
            reasons.append("PRODUCTION_EFFECT_FLAG_MISMATCH")
        if reasons:
            violations.append({
                "decision_id": row.get("decision_id"),
                "match_id": row.get("match_id"),
                "reason_codes": reasons,
            })
    return violations


def _artifact_versions(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    strength = load_strength_artifact()
    match_state = load_match_state_artifact()
    output = {
        "strength": strength.get("coefficient_version"),
        "match_state": match_state.get("coefficient_version"),
    }
    observed = {
        key: sorted({
            str((row.get("artifact_versions") or {}).get(key))
            for row in rows
            if (row.get("artifact_versions") or {}).get(key) is not None
        })
        for key in ("strength", "match_state")
    }
    return {**output, "observed": observed}


def _apply_version_gates(
    report: dict[str, Any],
    rows: list[Mapping[str, Any]],
    current_artifacts: Mapping[str, Any],
) -> None:
    versions = {
        str(row.get("policy_version")) for row in rows if row.get("policy_version")
    }
    checksums = {
        str(row.get("policy_checksum")) for row in rows if row.get("policy_checksum")
    }
    artifact_sets = {
        key: {
            str((row.get("artifact_versions") or {}).get(key))
            for row in rows
            if (row.get("artifact_versions") or {}).get(key) is not None
        }
        for key in ("strength", "match_state")
    }
    drift = (
        bool(versions and versions != {DOMESTIC_CUP_POLICY_VERSION})
        or bool(checksums and checksums != {DOMESTIC_CUP_POLICY_CHECKSUM})
        or any(len(values) > 1 for values in artifact_sets.values())
        or any(
            bool(values)
            and (
                current_artifacts.get(key) is None
                or values != {str(current_artifacts.get(key))}
            )
            for key, values in artifact_sets.items()
        )
    )
    report["version_gate"] = {
        "passed": not drift,
        "policy_versions": sorted(versions),
        "policy_checksums": sorted(checksums),
        "artifact_versions": {
            key: sorted(values) for key, values in artifact_sets.items()
        },
        "current_artifact_versions": {
            key: current_artifacts.get(key)
            for key in ("strength", "match_state")
        },
    }
    if drift:
        for component in report["components"].values():
            component["eligible_for_canary"] = False
            component["eligible_for_full"] = False
            component["reason_codes"] = list(dict.fromkeys([
                *(component.get("reason_codes") or []),
                "POLICY_OR_ARTIFACT_VERSION_DRIFT",
            ]))
        report["eligible_components"] = []
        report["status"] = "INSUFFICIENT_FORWARD_EVIDENCE"


def _automatic_kill_components(
    rows: list[Mapping[str, Any]],
    authority: Mapping[str, Any],
    violations: list[Mapping[str, Any]],
) -> list[str]:
    active = {
        component for component, config in authority.items()
        if str((config or {}).get("state")) in {"CANARY", "FULL"}
    }
    if violations:
        return sorted(active)
    arm_names = {
        "strength": "STRENGTH",
        "match_state": "MATCH_STATE",
        "joint": "JOINT",
    }
    kill: list[str] = []
    for component in active:
        treated = [
            row for row in rows if row.get("effective_arm") == arm_names[component]
        ][-30:]
        if len(treated) < 30:
            continue
        for metric in ("poisson_nll", "brier_1x2"):
            control = [
                float(row["metrics"]["control"][metric]) for row in treated
            ]
            candidate = [
                float(row["metrics"][component][metric]) for row in treated
            ]
            base = sum(control) / len(control)
            relative = (
                (sum(candidate) / len(candidate) - base) / abs(base)
                if base else math.inf
            )
            if relative > 0.05:
                kill.append(component)
                break
    return sorted(set(kill))


def run_evidence_cycle(
    db: Session,
    *,
    apply: bool = False,
    now: datetime | None = None,
    bootstrap_samples: int = 2000,
) -> dict[str, Any]:
    """Settle, evaluate, persist one immutable report, and auto-kill if unsafe."""
    started_at = now or datetime.utcnow()
    settlement = (
        settle_policy_decisions(db) if apply else {"settled": 0, "skipped": 0}
    )
    rows = _evidence_rows(db)
    decision_rows = _decision_rows(db)
    legacy_evidence = _legacy_evidence_summary(db)
    artifact_versions = _artifact_versions(decision_rows)
    evaluation = evaluate_policy_evidence(
        rows,
        bootstrap_samples=bootstrap_samples,
    )
    _apply_version_gates(evaluation, decision_rows, artifact_versions)
    violations = _production_boundary_violations(decision_rows)
    if violations:
        for component in evaluation["components"].values():
            component["eligible_for_canary"] = False
            component["eligible_for_full"] = False
            component["reason_codes"] = list(dict.fromkeys([
                *(component.get("reason_codes") or []),
                "PRODUCTION_BOUNDARY_VIOLATION",
            ]))
        evaluation["eligible_components"] = []
        evaluation["status"] = "INSUFFICIENT_FORWARD_EVIDENCE"
    authority = load_rollout_authority(db)
    status = (
        "CANARY_READY"
        if evaluation["status"] == "CANARY_READY" and not violations
        else "SHADOW_BLOCKED"
    )
    reason_codes = (
        [] if status == "CANARY_READY"
        else ["INSUFFICIENT_FORWARD_EVIDENCE"]
    )
    report = {
        "status": status,
        "reason_codes": reason_codes,
        "policy_version": DOMESTIC_CUP_POLICY_VERSION,
        "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
        "artifact_versions": {
            "strength": artifact_versions.get("strength"),
            "match_state": artifact_versions.get("match_state"),
        },
        "observed_artifact_versions": artifact_versions.get("observed"),
        "forward_rows": len(rows),
        "policy_decisions": len(decision_rows),
        "excluded_legacy_evidence": legacy_evidence,
        "settlement": settlement,
        "components": evaluation["components"],
        "eligible_components": evaluation["eligible_components"],
        "version_gate": evaluation["version_gate"],
        "production_boundary_violations": violations,
        "rollout_authority": authority,
        "gate_version": evaluation["gate_version"],
    }
    cycle_material = {
        "decision_ids": [row.get("decision_id") for row in decision_rows],
        "result_ids": [row.get("result_id") for row in rows],
        "authority_events": {
            key: value.get("event_id") for key, value in authority.items()
        },
        "artifact_versions": report["artifact_versions"],
        "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
        "excluded_legacy_evidence": legacy_evidence,
    }
    cycle_key = _canonical_hash(cycle_material)
    run_id = hashlib.sha256(
        f"{DOMESTIC_CUP_POLICY_VERSION}:{cycle_key}".encode()
    ).hexdigest()
    result = {
        **report,
        "run_id": run_id,
        "cycle_key": cycle_key,
        "persisted": False,
        "already_current": False,
        "automatic_kills": [],
    }
    if not apply:
        return result

    existing = db.query(DomesticCupEvidenceRun).filter_by(
        cycle_key=cycle_key,
    ).one_or_none()
    if existing is not None:
        return {
            **dict(existing.report_json or {}),
            "run_id": existing.run_id,
            "cycle_key": existing.cycle_key,
            "persisted": True,
            "already_current": True,
            "automatic_kills": [],
        }

    finished_at = now or datetime.utcnow()
    checksum = _canonical_hash(report)
    evidence = DomesticCupEvidenceRun(
        run_id=run_id,
        cycle_key=cycle_key,
        policy_version=DOMESTIC_CUP_POLICY_VERSION,
        policy_checksum=DOMESTIC_CUP_POLICY_CHECKSUM,
        status=status,
        report_json=report,
        report_checksum=checksum,
        gate_json=evaluation["components"],
        reason_codes_json=reason_codes,
        started_at=started_at,
        finished_at=finished_at,
    )
    db.add(evidence)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.query(DomesticCupEvidenceRun).filter_by(
            cycle_key=cycle_key,
        ).one()
        return {
            **dict(existing.report_json or {}),
            "run_id": existing.run_id,
            "cycle_key": existing.cycle_key,
            "persisted": True,
            "already_current": True,
            "automatic_kills": [],
        }
    db.refresh(evidence)

    killed: list[str] = []
    for component in _automatic_kill_components(rows, authority, violations):
        apply_rollout_change(
            db,
            component=component,
            target_state="KILLED",
            canary_percent=0.0,
            evidence_run_id=evidence.run_id,
            operator_reason="automatic safety kill from domestic-cup evidence cycle",
            actor="domestic-cup-evidence-monitor",
            automatic=True,
        )
        killed.append(component)
    return {
        **result,
        "persisted": True,
        "automatic_kills": killed,
    }


__all__ = (
    "run_evidence_cycle",
)
