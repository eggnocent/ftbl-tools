"""Idempotent forward-evidence and safety cycle for UEFA phase rollout."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import math
from typing import Any, Mapping

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.prediction.uefa_phase_policy import (
    UEFA_PHASE_POLICY_VERSION,
    load_uefa_phase_artifact,
)
from backend.core.prediction.uefa_phase_policy_evaluator import (
    PRIMARY_METRICS,
    evaluate_uefa_phase_evidence,
)
from backend.core.prediction.uefa_phase_rollout import phase_family
from backend.models.database import (
    UefaPhaseEvidenceRun,
    UefaPhasePolicyDecisionRow,
    UefaPhasePolicyResult,
)
from backend.services.uefa_phase_policy_service import (
    apply_uefa_rollout_change,
    load_uefa_rollout_authority,
    settle_uefa_phase_decisions,
)


def _canonical_hash(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(
        dict(value), sort_keys=True, separators=(",", ":"), default=str,
    ).encode()).hexdigest()


def _rows(db: Session, artifact: Mapping[str, Any]) -> list[dict[str, Any]]:
    records = (
        db.query(UefaPhasePolicyDecisionRow, UefaPhasePolicyResult)
        .join(
            UefaPhasePolicyResult,
            UefaPhasePolicyResult.decision_id == UefaPhasePolicyDecisionRow.id,
        )
        .filter(
            UefaPhasePolicyDecisionRow.policy_version == UEFA_PHASE_POLICY_VERSION,
            UefaPhasePolicyDecisionRow.artifact_version == artifact.get("artifact_version"),
            UefaPhasePolicyDecisionRow.artifact_checksum == artifact.get("computed_checksum"),
        )
        .order_by(
            UefaPhasePolicyDecisionRow.captured_at,
            UefaPhasePolicyDecisionRow.id,
        )
        .all()
    )
    output: list[dict[str, Any]] = []
    for decision, result in records:
        state = dict(decision.match_state_json or {})
        output.append({
            "decision_id": decision.decision_id,
            "result_id": result.result_id,
            "match_id": decision.match_id,
            "competition_code": decision.competition_code,
            "season_key": decision.season_key,
            "captured_at": decision.captured_at,
            "is_pre_kickoff": bool(decision.is_pre_kickoff),
            "policy_version": decision.policy_version,
            "artifact_version": decision.artifact_version,
            "artifact_checksum": decision.artifact_checksum,
            "effective_arm": decision.effective_arm,
            "match_state": state,
            "phase_family": phase_family(state),
            "publication_integrity_status": decision.publication_integrity_status,
            "evidence_eligible": bool(decision.evidence_eligible),
            "used_for_final_prediction": bool(decision.used_for_final_prediction),
            "control_lambda": dict(decision.control_lambda_json or {}),
            "candidate_lambda": dict(decision.candidate_lambda_json or {}),
            "published_lambda": dict(decision.published_lambda_json or {}),
            "control_probabilities": dict(
                decision.control_probabilities_json or {}
            ),
            "candidate_probabilities": dict(
                decision.candidate_probabilities_json or {}
            ),
            "published_probabilities": dict(
                decision.published_probabilities_json or {}
            ),
            "metrics": dict(result.metrics_json or {}),
        })
    return output


def _legacy_summary(db: Session, artifact: Mapping[str, Any]) -> dict[str, int]:
    query = db.query(UefaPhasePolicyDecisionRow).filter(
        (UefaPhasePolicyDecisionRow.evidence_eligible.is_(False))
        | (UefaPhasePolicyDecisionRow.artifact_checksum != artifact.get("computed_checksum"))
        | (UefaPhasePolicyDecisionRow.artifact_checksum.is_(None))
    )
    decisions = query.count()
    ids = [row.id for row in query.all()]
    settled = (
        db.query(UefaPhasePolicyResult).filter(
            UefaPhasePolicyResult.decision_id.in_(ids),
        ).count()
        if ids else 0
    )
    return {"decisions": decisions, "settled_results": settled}


def _boundary_violations(rows: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    for row in rows:
        reasons: list[str] = []
        arm = str(row.get("effective_arm") or "CONTROL")
        expected_lambda = dict(row.get(
            "candidate_lambda" if arm == "PHASE" else "control_lambda"
        ) or {})
        expected_probabilities = dict(row.get(
            "candidate_probabilities" if arm == "PHASE"
            else "control_probabilities"
        ) or {})
        if expected_lambda != dict(row.get("published_lambda") or {}):
            reasons.append("UEFA_PHASE_PUBLISHED_LAMBDA_MISMATCH")
        if expected_probabilities != dict(row.get("published_probabilities") or {}):
            reasons.append("UEFA_PHASE_PUBLISHED_PROBABILITY_MISMATCH")
        if bool(row.get("used_for_final_prediction")) != (arm == "PHASE"):
            reasons.append("UEFA_PHASE_PRODUCTION_EFFECT_FLAG_MISMATCH")
        if row.get("publication_integrity_status") != "VALID":
            reasons.append("UEFA_PHASE_PUBLICATION_INTEGRITY_INVALID")
        if reasons:
            violations.append({
                "decision_id": row.get("decision_id"),
                "match_id": row.get("match_id"),
                "reason_codes": list(dict.fromkeys(reasons)),
            })
    return violations


def _rolling_regression_kill(rows: list[Mapping[str, Any]]) -> bool:
    canary = [
        row for row in rows
        if row.get("effective_arm") == "PHASE"
        and isinstance(dict(row.get("metrics") or {}).get("control"), Mapping)
        and isinstance(dict(row.get("metrics") or {}).get("phase"), Mapping)
    ][-30:]
    if len(canary) < 30:
        return False
    for metric in PRIMARY_METRICS:
        try:
            control = sum(float(row["metrics"]["control"][metric]) for row in canary) / 30
            phase = sum(float(row["metrics"]["phase"][metric]) for row in canary) / 30
        except (KeyError, TypeError, ValueError):
            continue
        relative = (phase - control) / abs(control) if control else math.inf
        if relative > 0.05:
            return True
    return False


def run_uefa_phase_evidence_cycle(
    db: Session,
    *,
    apply: bool = False,
    now: datetime | None = None,
    bootstrap_samples: int = 2000,
) -> dict[str, Any]:
    """Settle, evaluate, persist immutable evidence, and fail closed if unsafe."""
    started_at = now or datetime.utcnow()
    artifact = load_uefa_phase_artifact()
    if artifact.get("status") != "READY" or not artifact.get("computed_checksum"):
        return {
            "status": "CANARY_BLOCKED",
            "reason_codes": ["UEFA_PHASE_ARTIFACT_NOT_READY"],
            "persisted": False,
        }
    settlement = (
        settle_uefa_phase_decisions(db) if apply else {"settled": 0, "skipped": 0}
    )
    rows = _rows(db, artifact)
    evaluation = evaluate_uefa_phase_evidence(
        rows,
        bootstrap_samples=bootstrap_samples,
    )
    violations = _boundary_violations([
        row for row in rows if row.get("evidence_eligible") is True
    ])
    if violations:
        evaluation["eligible_for_full"] = False
        evaluation["status"] = "CANARY_BLOCKED"
        evaluation["reason_codes"] = list(dict.fromkeys([
            *(evaluation.get("reason_codes") or []),
            "UEFA_PHASE_PRODUCTION_BOUNDARY_VIOLATION",
        ]))
    authority = load_uefa_rollout_authority(db, artifact)
    report = {
        **evaluation,
        "policy_version": UEFA_PHASE_POLICY_VERSION,
        "artifact_version": artifact.get("artifact_version"),
        "artifact_checksum": artifact.get("computed_checksum"),
        "forward_rows": len(rows),
        "settlement": settlement,
        "rollout_authority": authority,
        "production_boundary_violations": violations,
        "excluded_legacy_evidence": _legacy_summary(db, artifact),
    }
    cycle_material = {
        "decision_ids": [row["decision_id"] for row in rows],
        "result_ids": [row["result_id"] for row in rows],
        "authority_event_id": authority.get("event_id"),
        "artifact_checksum": artifact.get("computed_checksum"),
    }
    cycle_key = _canonical_hash(cycle_material)
    run_id = hashlib.sha256(
        f"{UEFA_PHASE_POLICY_VERSION}:{cycle_key}".encode()
    ).hexdigest()
    result = {
        **report,
        "run_id": run_id,
        "cycle_key": cycle_key,
        "persisted": False,
        "already_current": False,
        "automatic_kill": False,
    }
    if not apply:
        return result
    existing = db.query(UefaPhaseEvidenceRun).filter_by(
        cycle_key=cycle_key,
    ).one_or_none()
    if existing is not None:
        return {
            **dict(existing.report_json or {}),
            "run_id": existing.run_id,
            "cycle_key": existing.cycle_key,
            "persisted": True,
            "already_current": True,
            "automatic_kill": False,
        }
    finished_at = now or datetime.utcnow()
    evidence = UefaPhaseEvidenceRun(
        run_id=run_id,
        cycle_key=cycle_key,
        policy_version=UEFA_PHASE_POLICY_VERSION,
        artifact_version=str(artifact.get("artifact_version")),
        artifact_checksum=str(artifact.get("computed_checksum")),
        status=str(report.get("status")),
        report_json=report,
        report_checksum=_canonical_hash(report),
        gate_json={
            "eligible_for_full": bool(report.get("eligible_for_full")),
            "eligible_for_canary": bool(report.get("eligible_for_canary")),
            "gate_version": report.get("gate_version"),
        },
        reason_codes_json=list(report.get("reason_codes") or []),
        started_at=started_at,
        finished_at=finished_at,
    )
    db.add(evidence)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.query(UefaPhaseEvidenceRun).filter_by(
            cycle_key=cycle_key,
        ).one()
        return {
            **dict(existing.report_json or {}),
            "run_id": existing.run_id,
            "cycle_key": existing.cycle_key,
            "persisted": True,
            "already_current": True,
            "automatic_kill": False,
        }
    db.refresh(evidence)

    should_kill = bool(violations or _rolling_regression_kill(rows))
    active = str(authority.get("state") or "SHADOW") in {"CANARY", "FULL"}
    if should_kill and active:
        apply_uefa_rollout_change(
            db,
            target_state="KILLED",
            canary_percent=0.0,
            evidence_run_id=evidence.run_id,
            operator_reason="automatic safety kill from UEFA phase evidence cycle",
            actor="uefa-phase-evidence-monitor",
            automatic=True,
        )
    return {**result, "persisted": True, "automatic_kill": should_kill and active}


__all__ = ("run_uefa_phase_evidence_cycle",)
