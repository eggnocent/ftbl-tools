"""Persistence and rollout adapters for the canonical domestic-cup policy."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import math
import os
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.prediction.domestic_cup_policy import (
    DOMESTIC_CUP_POLICY_CHECKSUM,
    DOMESTIC_CUP_POLICY_VERSION,
    DomesticCupPolicyDecision,
)
from backend.core.timeframes import availability_cutoff_utc, event_cutoff_wib
from backend.models.database import (
    DomesticCupMatchStateObservation,
    DomesticCupEvidenceRun,
    DomesticCupPolicyDecisionRow,
    DomesticCupPolicyResult,
    DomesticCupRolloutEvent,
    Match,
)

_WIB = ZoneInfo("Asia/Jakarta")


def _now_wib_naive() -> datetime:
    return datetime.now(_WIB).replace(tzinfo=None)


def policy_decision_id(prediction_id: str) -> str:
    material = f"{DOMESTIC_CUP_POLICY_VERSION}:{prediction_id}".encode()
    return hashlib.sha256(material).hexdigest()


def _payload(decision: DomesticCupPolicyDecision | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(decision, DomesticCupPolicyDecision):
        return decision.to_dict()
    return dict(decision)


def persist_policy_decision(
    db: Session,
    *,
    prediction_id: str,
    match: Match,
    decision: DomesticCupPolicyDecision | Mapping[str, Any],
    published_probabilities: Mapping[str, Any] | None = None,
) -> DomesticCupPolicyDecisionRow:
    """Insert one immutable decision, idempotent for a prediction run."""
    identity = policy_decision_id(prediction_id)
    existing = db.query(DomesticCupPolicyDecisionRow).filter_by(
        decision_id=identity,
    ).one_or_none()
    if existing is not None:
        return existing
    value = _payload(decision)
    captured_raw = value.get("captured_at")
    captured_at = (
        datetime.fromisoformat(captured_raw)
        if isinstance(captured_raw, str)
        else captured_raw or datetime.utcnow()
    )
    input_scope = dict(value.get("input_scope") or {})
    row = DomesticCupPolicyDecisionRow(
        decision_id=identity,
        prediction_id=str(prediction_id),
        match_id=int(match.id),
        competition_key=str(
            input_scope.get("match_competition") or match.league
        ),
        season_key=input_scope.get("season_key") or match.season,
        kickoff_at=match.match_date,
        captured_at=captured_at,
        is_pre_kickoff=bool(value.get("is_pre_kickoff")),
        policy_version=str(value.get("policy_version") or DOMESTIC_CUP_POLICY_VERSION),
        policy_checksum=str(value.get("policy_checksum") or ""),
        status=str(value.get("status") or "SHADOW_BLOCKED"),
        effective_arm=str(value.get("effective_arm") or "CONTROL"),
        input_scope_json=input_scope,
        match_state_json=dict(value.get("match_state") or {}),
        configured_authority_json=dict(value.get("configured_authority") or {}),
        assignment_json=dict(value.get("assignment") or {}),
        candidate_lambdas_json=dict(value.get("candidate_lambdas") or {}),
        candidate_probabilities_json=dict(
            value.get("candidate_probabilities") or {}
        ),
        legacy_published_lambda_json=dict(
            value.get("legacy_published_lambda") or {}
        ),
        published_lambda_json=dict(value.get("published_lambda") or {}),
        published_probabilities_json=dict(
            published_probabilities
            or value.get("published_probabilities")
            or {}
        ),
        profile_selection_json=dict(value.get("profile_selection") or {}),
        applied_components_json=list(value.get("applied_components") or []),
        artifact_versions_json=dict(value.get("artifact_versions") or {}),
        reason_codes_json=list(value.get("reason_codes") or []),
        production_effect=str(value.get("production_effect") or "NONE"),
        used_for_final_prediction=bool(value.get("used_for_final_prediction")),
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return db.query(DomesticCupPolicyDecisionRow).filter_by(
            decision_id=identity,
        ).one()
    db.refresh(row)
    return row


def _probability(value: Any) -> float:
    parsed = float(value)
    if parsed > 1.0:
        parsed /= 100.0
    if not math.isfinite(parsed) or not 0.0 <= parsed <= 1.0:
        raise ValueError("probability must be within [0, 1]")
    return parsed


def _arm_metrics(
    home_score: int,
    away_score: int,
    lambdas: Mapping[str, Any] | None,
    probabilities: Mapping[str, Any] | None,
) -> dict[str, float] | None:
    if not lambdas or not probabilities:
        return None
    try:
        home_lambda = float(lambdas["home"])
        away_lambda = float(lambdas["away"])
        if min(home_lambda, away_lambda) <= 0:
            return None
        result = (
            "home" if home_score > away_score
            else "away" if away_score > home_score
            else "draw"
        )
        p1x2 = {
            key: _probability(value)
            for key, value in dict(probabilities.get("p1x2") or {}).items()
            if key in {"home", "draw", "away"}
        }
        total = sum(p1x2.values())
        if total <= 0 or set(p1x2) != {"home", "draw", "away"}:
            return None
        p1x2 = {key: value / total for key, value in p1x2.items()}
        btts_payload = dict(probabilities.get("btts") or {})
        btts_yes = _probability(btts_payload["yes"])
        over = _probability(probabilities["over_2_5"])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    actual_btts = home_score > 0 and away_score > 0
    actual_over = home_score + away_score > 2.5
    return {
        "poisson_nll": round(
            home_lambda - home_score * math.log(home_lambda)
            + math.lgamma(home_score + 1)
            + away_lambda - away_score * math.log(away_lambda)
            + math.lgamma(away_score + 1),
            6,
        ),
        "goal_mae": round((
            abs(home_lambda - home_score) + abs(away_lambda - away_score)
        ) / 2.0, 6),
        "brier_1x2": round(sum(
            (value - (1.0 if key == result else 0.0)) ** 2
            for key, value in p1x2.items()
        ), 6),
        "log_loss_1x2": round(-math.log(max(p1x2[result], 1e-12)), 6),
        "brier_btts": round((btts_yes - float(actual_btts)) ** 2, 6),
        "brier_over25": round((over - float(actual_over)) ** 2, 6),
    }


def _regulation_score(db: Session, match_id: int) -> tuple[int, int] | None:
    rows = db.query(DomesticCupMatchStateObservation).filter(
        DomesticCupMatchStateObservation.match_id == int(match_id),
        DomesticCupMatchStateObservation.evidence_mode == "FORWARD_PIT",
        DomesticCupMatchStateObservation.result_period_status != "UNKNOWN",
        DomesticCupMatchStateObservation.regulation_home_score.isnot(None),
        DomesticCupMatchStateObservation.regulation_away_score.isnot(None),
    ).order_by(
        DomesticCupMatchStateObservation.observed_at.desc(),
        DomesticCupMatchStateObservation.id.desc(),
    ).all()
    latest_by_provider: dict[str, tuple[int, int]] = {}
    for row in rows:
        provider = str(row.provider or "unknown").strip().casefold()
        latest_by_provider.setdefault(provider, (
            int(row.regulation_home_score),
            int(row.regulation_away_score),
        ))
    scores = set(latest_by_provider.values())
    if len(scores) != 1:
        return None
    return next(iter(scores))


def settle_policy_decisions(
    db: Session,
    *,
    match_id: int | None = None,
) -> dict[str, int]:
    """Append regulation-only outcomes for all unsettled policy decisions."""
    query = (
        db.query(DomesticCupPolicyDecisionRow, Match)
        .join(Match, Match.id == DomesticCupPolicyDecisionRow.match_id)
        .outerjoin(
            DomesticCupPolicyResult,
            DomesticCupPolicyResult.decision_id == DomesticCupPolicyDecisionRow.id,
        )
        .filter(
            DomesticCupPolicyResult.id.is_(None),
            Match.status == "finished",
            DomesticCupPolicyDecisionRow.policy_version
            == DOMESTIC_CUP_POLICY_VERSION,
            DomesticCupPolicyDecisionRow.policy_checksum
            == DOMESTIC_CUP_POLICY_CHECKSUM,
        )
    )
    if match_id is not None:
        query = query.filter(Match.id == int(match_id))
    settled = skipped = 0
    for decision, match in query.order_by(DomesticCupPolicyDecisionRow.id).all():
        score = _regulation_score(db, int(match.id))
        if score is None:
            skipped += 1
            continue
        home_score, away_score = score
        lambdas = dict(decision.candidate_lambdas_json or {})
        probabilities = dict(decision.candidate_probabilities_json or {})
        metrics = {
            arm: _arm_metrics(
                home_score,
                away_score,
                lambdas.get(arm),
                probabilities.get(arm),
            )
            for arm in ("control", "strength", "match_state", "joint")
        }
        if metrics["control"] is None:
            skipped += 1
            continue
        result_1x2 = (
            "HOME" if home_score > away_score
            else "AWAY" if away_score > home_score
            else "DRAW"
        )
        result_id = hashlib.sha256(
            f"domestic-cup-policy-result:{decision.decision_id}".encode()
        ).hexdigest()
        db.add(DomesticCupPolicyResult(
            result_id=result_id,
            decision_id=decision.id,
            match_id=match.id,
            regulation_home_score=home_score,
            regulation_away_score=away_score,
            result_1x2=result_1x2,
            metrics_json=metrics,
        ))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            skipped += 1
            continue
        settled += 1
    return {"settled": settled, "skipped": skipped}


_ROLLOUT_COMPONENTS = ("strength", "match_state", "joint")
_ROLLOUT_STATES = {"SHADOW", "CANARY", "FULL", "KILLED"}


def load_rollout_authority(db: Session) -> dict[str, dict[str, Any]]:
    """Return latest append-only authority per component, defaulting safe."""
    output: dict[str, dict[str, Any]] = {}
    for component in _ROLLOUT_COMPONENTS:
        row = db.query(DomesticCupRolloutEvent).filter(
            DomesticCupRolloutEvent.component == component,
            DomesticCupRolloutEvent.policy_checksum == DOMESTIC_CUP_POLICY_CHECKSUM,
        ).order_by(
            DomesticCupRolloutEvent.created_at.desc(),
            DomesticCupRolloutEvent.id.desc(),
        ).first()
        if row is None:
            output[component] = {
                "state": "SHADOW",
                "canary_percent": 0.0,
                "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
                "artifact_versions": {},
                "event_id": None,
                "evidence_run_id": None,
            }
            continue
        evidence_public_id = None
        if row.evidence_run_id is not None:
            evidence_public_id = db.query(DomesticCupEvidenceRun.run_id).filter(
                DomesticCupEvidenceRun.id == row.evidence_run_id,
            ).scalar()
        output[component] = {
            "state": row.target_state,
            "canary_percent": float(row.canary_percent or 0.0),
            "policy_checksum": row.policy_checksum,
            "artifact_versions": dict(row.artifact_versions_json or {}),
            "event_id": row.event_id,
            "evidence_run_id": evidence_public_id,
            "evidence_row_id": row.evidence_run_id,
            "automatic": bool(row.automatic),
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
    return output


def _report_checksum(report: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(
            dict(report), sort_keys=True, separators=(",", ":"), default=str,
        ).encode()
    ).hexdigest()


def plan_rollout_change(
    db: Session,
    *,
    component: str,
    target_state: str,
    canary_percent: float = 0.0,
    evidence_run_id: str | None,
    operator_reason: str,
    actor: str,
    automatic: bool = False,
) -> dict[str, Any]:
    """Validate a rollout transition without mutating the ledger."""
    selected_component = str(component).strip().casefold()
    target = str(target_state).strip().upper()
    reasons: list[str] = []
    if selected_component not in _ROLLOUT_COMPONENTS:
        reasons.append("ROLLOUT_COMPONENT_INVALID")
    if target not in _ROLLOUT_STATES:
        reasons.append("ROLLOUT_TARGET_STATE_INVALID")
    try:
        percent = float(canary_percent)
    except (TypeError, ValueError):
        percent = math.nan
    if not math.isfinite(percent) or not 0.0 <= percent <= 10.0:
        reasons.append("CANARY_PERCENT_INVALID")
    if target == "CANARY" and not 0.0 < percent <= 10.0:
        reasons.append("CANARY_PERCENT_REQUIRED")
    if target != "CANARY":
        percent = 0.0
    if not str(operator_reason or "").strip():
        reasons.append("OPERATOR_REASON_REQUIRED")
    if not str(actor or "").strip():
        reasons.append("ACTOR_REQUIRED")

    authority = load_rollout_authority(db)
    previous = authority.get(selected_component, {}).get("state", "SHADOW")
    evidence = None
    artifact_versions: dict[str, Any] = {}
    if target in {"CANARY", "FULL"}:
        if not evidence_run_id:
            reasons.append("EVIDENCE_RUN_REQUIRED")
        else:
            evidence = db.query(DomesticCupEvidenceRun).filter(
                DomesticCupEvidenceRun.run_id == str(evidence_run_id),
            ).one_or_none()
            if evidence is None:
                reasons.append("EVIDENCE_RUN_NOT_FOUND")
            else:
                report = dict(evidence.report_json or {})
                if evidence.policy_checksum != DOMESTIC_CUP_POLICY_CHECKSUM:
                    reasons.append("EVIDENCE_POLICY_DRIFT")
                if _report_checksum(report) != evidence.report_checksum:
                    reasons.append("EVIDENCE_CHECKSUM_MISMATCH")
                component_gate = dict(
                    (report.get("components") or {}).get(selected_component) or {}
                )
                gate_key = (
                    "eligible_for_canary" if target == "CANARY"
                    else "eligible_for_full"
                )
                if component_gate.get(gate_key) is not True:
                    reasons.append(f"{target}_EVIDENCE_GATE_FAILED")
                artifact_versions = dict(report.get("artifact_versions") or {})
                required_artifacts = (
                    ("strength", "match_state")
                    if selected_component == "joint"
                    else (selected_component,)
                )
                if any(not artifact_versions.get(key) for key in required_artifacts):
                    reasons.append("EVIDENCE_ARTIFACT_VERSION_MISSING")
                if selected_component == "joint" and not all(
                    bool((report.get("components") or {}).get(key, {}).get(gate_key))
                    for key in ("strength", "match_state")
                ):
                    reasons.append("INDIVIDUAL_COMPONENT_GATES_REQUIRED")
        if target == "FULL" and previous != "CANARY":
            reasons.append("FULL_REQUIRES_CANARY_STATE")
        other = "match_state" if selected_component == "strength" else "strength"
        other_state = authority.get(other, {}).get("state")
        joint_state = authority.get("joint", {}).get("state")
        if selected_component in {"strength", "match_state"}:
            if target == "FULL" and other_state == "FULL" and joint_state not in {
                "CANARY", "FULL",
            }:
                reasons.append("JOINT_AUTHORITY_REQUIRED")
            if target == "CANARY" and other_state == "FULL" and joint_state not in {
                "CANARY", "FULL",
            }:
                reasons.append("JOINT_AUTHORITY_REQUIRED")
    elif evidence_run_id:
        # Demotion never requires evidence, but automatic safety events pass
        # the report that triggered them. Preserve that provenance instead of
        # silently dropping the foreign key/checksum from the immutable event.
        evidence = db.query(DomesticCupEvidenceRun).filter(
            DomesticCupEvidenceRun.run_id == str(evidence_run_id),
        ).one_or_none()
        if evidence is None:
            reasons.append("EVIDENCE_RUN_NOT_FOUND")
        else:
            report = dict(evidence.report_json or {})
            if _report_checksum(report) != evidence.report_checksum:
                reasons.append("EVIDENCE_CHECKSUM_MISMATCH")
            artifact_versions = dict(report.get("artifact_versions") or {})

    return {
        "allowed": not reasons,
        "component": selected_component,
        "previous_state": previous,
        "target_state": target,
        "canary_percent": percent,
        "evidence_run": evidence,
        "evidence_run_id": evidence.run_id if evidence else None,
        "evidence_checksum": evidence.report_checksum if evidence else None,
        "artifact_versions": artifact_versions,
        "operator_reason": str(operator_reason or "").strip(),
        "actor": str(actor or "").strip(),
        "automatic": bool(automatic),
        "reason_codes": list(dict.fromkeys(reasons)),
    }


def apply_rollout_change(
    db: Session,
    **kwargs: Any,
) -> DomesticCupRolloutEvent:
    """Append one validated rollout transition; never update authority in place."""
    plan = plan_rollout_change(db, **kwargs)
    if not plan["allowed"]:
        raise ValueError("ROLLOUT_CHANGE_REJECTED: " + ",".join(plan["reason_codes"]))
    evidence = plan.pop("evidence_run")
    identity_material = {
        key: plan.get(key)
        for key in (
            "component", "previous_state", "target_state", "canary_percent",
            "evidence_run_id", "evidence_checksum", "artifact_versions",
            "operator_reason", "actor", "automatic",
        )
    }
    identity_material["policy_checksum"] = DOMESTIC_CUP_POLICY_CHECKSUM
    event_id = hashlib.sha256(json.dumps(
        identity_material, sort_keys=True, separators=(",", ":"), default=str,
    ).encode()).hexdigest()
    existing = db.query(DomesticCupRolloutEvent).filter_by(
        event_id=event_id,
    ).one_or_none()
    if existing is not None:
        return existing
    row = DomesticCupRolloutEvent(
        event_id=event_id,
        component=plan["component"],
        previous_state=plan["previous_state"],
        target_state=plan["target_state"],
        canary_percent=plan["canary_percent"],
        evidence_run_id=evidence.id if evidence else None,
        evidence_checksum=plan["evidence_checksum"],
        policy_checksum=DOMESTIC_CUP_POLICY_CHECKSUM,
        artifact_versions_json=plan["artifact_versions"],
        operator_reason=plan["operator_reason"],
        actor=plan["actor"],
        automatic=plan["automatic"],
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return db.query(DomesticCupRolloutEvent).filter_by(
            event_id=event_id,
        ).one()
    db.refresh(row)
    return row


def _decision_payload(row: DomesticCupPolicyDecisionRow) -> dict[str, Any]:
    return {
        "decision_id": row.decision_id,
        "prediction_id": row.prediction_id,
        "match_id": row.match_id,
        "competition_key": row.competition_key,
        "season_key": row.season_key,
        "kickoff_at": row.kickoff_at.isoformat() if row.kickoff_at else None,
        "captured_at": row.captured_at.isoformat() if row.captured_at else None,
        "is_pre_kickoff": bool(row.is_pre_kickoff),
        "policy_version": row.policy_version,
        "policy_checksum": row.policy_checksum,
        "status": row.status,
        "effective_arm": row.effective_arm,
        "input_scope": dict(row.input_scope_json or {}),
        "match_state": dict(row.match_state_json or {}),
        "configured_authority": dict(row.configured_authority_json or {}),
        "assignment": dict(row.assignment_json or {}),
        "candidate_lambdas": dict(row.candidate_lambdas_json or {}),
        "candidate_probabilities": dict(row.candidate_probabilities_json or {}),
        "legacy_published_lambda": dict(row.legacy_published_lambda_json or {}),
        "published_lambda": dict(row.published_lambda_json or {}),
        "published_probabilities": dict(row.published_probabilities_json or {}),
        "profile_selection": dict(row.profile_selection_json or {}),
        "applied_components": list(row.applied_components_json or []),
        "artifact_versions": dict(row.artifact_versions_json or {}),
        "reason_codes": list(row.reason_codes_json or []),
        "production_effect": row.production_effect,
        "used_for_final_prediction": bool(row.used_for_final_prediction),
    }


def latest_policy_decision_payload(
    db: Session,
    match_id: int,
) -> dict[str, Any] | None:
    row = db.query(DomesticCupPolicyDecisionRow).filter(
        DomesticCupPolicyDecisionRow.match_id == int(match_id),
        DomesticCupPolicyDecisionRow.policy_version == DOMESTIC_CUP_POLICY_VERSION,
        DomesticCupPolicyDecisionRow.policy_checksum == DOMESTIC_CUP_POLICY_CHECKSUM,
    ).order_by(
        DomesticCupPolicyDecisionRow.captured_at.desc(),
        DomesticCupPolicyDecisionRow.id.desc(),
    ).first()
    return _decision_payload(row) if row is not None else None


def _latest_evidence_payload(db: Session) -> dict[str, Any] | None:
    row = db.query(DomesticCupEvidenceRun).filter(
        DomesticCupEvidenceRun.policy_version == DOMESTIC_CUP_POLICY_VERSION,
        DomesticCupEvidenceRun.policy_checksum == DOMESTIC_CUP_POLICY_CHECKSUM,
    ).order_by(
        DomesticCupEvidenceRun.finished_at.desc(),
        DomesticCupEvidenceRun.id.desc(),
    ).first()
    if row is None:
        return None
    return {
        "run_id": row.run_id,
        "cycle_key": row.cycle_key,
        "status": row.status,
        "policy_version": row.policy_version,
        "policy_checksum": row.policy_checksum,
        "report_checksum": row.report_checksum,
        "reason_codes": list(row.reason_codes_json or []),
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "report": dict(row.report_json or {}),
    }


def _current_policy_ledger(db: Session) -> tuple[dict[str, int], dict[str, Any]]:
    current_filter = (
        DomesticCupPolicyDecisionRow.policy_version == DOMESTIC_CUP_POLICY_VERSION,
        DomesticCupPolicyDecisionRow.policy_checksum == DOMESTIC_CUP_POLICY_CHECKSUM,
    )
    decisions = db.query(DomesticCupPolicyDecisionRow).filter(*current_filter).count()
    settled = (
        db.query(DomesticCupPolicyResult)
        .join(
            DomesticCupPolicyDecisionRow,
            DomesticCupPolicyDecisionRow.id == DomesticCupPolicyResult.decision_id,
        )
        .filter(*current_filter)
        .count()
    )
    legacy_decisions = db.query(DomesticCupPolicyDecisionRow).filter(
        (DomesticCupPolicyDecisionRow.policy_version != DOMESTIC_CUP_POLICY_VERSION)
        | (DomesticCupPolicyDecisionRow.policy_checksum != DOMESTIC_CUP_POLICY_CHECKSUM)
    ).all()
    legacy_ids = [row.id for row in legacy_decisions]
    legacy_results = (
        db.query(DomesticCupPolicyResult).filter(
            DomesticCupPolicyResult.decision_id.in_(legacy_ids),
        ).count()
        if legacy_ids else 0
    )
    legacy_evidence = db.query(DomesticCupEvidenceRun).filter(
        (DomesticCupEvidenceRun.policy_version != DOMESTIC_CUP_POLICY_VERSION)
        | (DomesticCupEvidenceRun.policy_checksum != DOMESTIC_CUP_POLICY_CHECKSUM)
    ).all()
    legacy_rollouts = db.query(DomesticCupRolloutEvent).filter(
        DomesticCupRolloutEvent.policy_checksum != DOMESTIC_CUP_POLICY_CHECKSUM,
    ).count()
    legacy_versions = {
        str(row.policy_version) for row in (*legacy_decisions, *legacy_evidence)
    }
    return (
        {
            "decisions": decisions,
            "settled_results": settled,
            "unsettled_decisions": max(0, decisions - settled),
        },
        {
            "decisions": len(legacy_decisions),
            "settled_results": legacy_results,
            "evidence_runs": len(legacy_evidence),
            "rollout_events": legacy_rollouts,
            "policy_versions": sorted(legacy_versions),
        },
    )


def _component_status(
    *,
    authority: Mapping[str, Any],
    evidence: Mapping[str, Any] | None,
    strength_artifact: Mapping[str, Any],
    match_state_artifact: Mapping[str, Any],
) -> dict[str, Any]:
    evidence_components = dict(
        ((evidence or {}).get("report") or {}).get("components") or {}
    )
    artifacts = {
        "strength": {
            "status": strength_artifact.get("status"),
            "version": strength_artifact.get("coefficient_version"),
            "reason_codes": list(strength_artifact.get("reason_codes") or []),
        },
        "match_state": {
            "status": match_state_artifact.get("status"),
            "version": match_state_artifact.get("coefficient_version"),
            "reason_codes": list(match_state_artifact.get("reason_codes") or []),
        },
    }
    return {
        component: {
            "authority": dict(authority.get(component) or {}),
            "artifact": (
                artifacts[component]
                if component != "joint"
                else {
                    "status": (
                        "READY"
                        if all(artifacts[key]["version"] for key in artifacts)
                        else "INCOMPLETE"
                    ),
                    "versions": {
                        key: artifacts[key]["version"] for key in artifacts
                    },
                    "reason_codes": list(dict.fromkeys(
                        artifacts["strength"]["reason_codes"]
                        + artifacts["match_state"]["reason_codes"]
                    )),
                }
            ),
            "evidence": dict(evidence_components.get(component) or {}),
        }
        for component in _ROLLOUT_COMPONENTS
    }


def build_domestic_cup_policy_status(
    db: Session,
    match: Match,
) -> dict[str, Any]:
    """Build one read-only operator view from canonical policy sources."""
    from backend.core.domestic_competitions import competition_spec
    from backend.core.prediction.domestic_cup_match_state_shadow import (
        load_match_state_artifact,
    )
    from backend.core.prediction.domestic_cup_strength_shadow import (
        load_strength_artifact,
    )
    from backend.core.prediction.domestic_cup_policy import (
        _select_strength_profile,
    )
    from backend.services.domestic_cup_input_scope import (
        resolve_prediction_input_scope,
    )
    from backend.services.domestic_cup_state import (
        resolve_domestic_cup_state,
    )

    spec = competition_spec(match.league)
    applicable = bool(spec and spec.kind == "DOMESTIC_CUP")
    authority = load_rollout_authority(db)
    strength_artifact = load_strength_artifact()
    match_state_artifact = load_match_state_artifact()
    evidence = _latest_evidence_payload(db)
    components = _component_status(
        authority=authority,
        evidence=evidence,
        strength_artifact=strength_artifact,
        match_state_artifact=match_state_artifact,
    )
    if not applicable:
        return {
            "applicable": False,
            "policy_version": DOMESTIC_CUP_POLICY_VERSION,
            "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
            "status": "NOT_APPLICABLE",
            "effective_arm": "CONTROL",
            "production_effect": "NONE",
            "used_for_final_prediction": False,
            "reason_codes": ["NOT_DOMESTIC_CUP"],
            "input_scope": None,
            "match_state": None,
            "components": components,
            "latest_evidence": evidence,
            "rollout_authority": authority,
        }

    now = _now_wib_naive()
    event_decision_at = event_cutoff_wib(match.match_date, now_wib=now)
    availability_at = availability_cutoff_utc(match.match_date)
    domestic_state = resolve_domestic_cup_state(
        db,
        match,
        as_of=availability_at,
        event_as_of=event_decision_at,
    )
    context = domestic_state.context if domestic_state else None
    state = domestic_state.match_state if domestic_state else None
    scope = resolve_prediction_input_scope(
        match, context, default_season=match.season,
    ).to_dict()
    latest = latest_policy_decision_payload(db, match.id)
    if latest is not None:
        return {
            **latest,
            "applicable": True,
            "components": components,
            "latest_evidence": evidence,
            "rollout_authority": authority,
        }
    historical_without_capture = bool(
        str(match.status or "").casefold() == "finished"
        or (match.match_date is not None and match.match_date <= now)
    )
    synthetic_evidence_mode = (
        "RECONSTRUCTED" if historical_without_capture else "FORWARD_PIT"
    )
    scope["evidence_mode"] = synthetic_evidence_mode
    state_payload = state.to_dict() if state else None
    if state_payload is not None and historical_without_capture:
        state_payload["evidence_mode"] = "RECONSTRUCTED"
    profile_selection = _select_strength_profile(
        scope, state_payload or {}, strength_artifact,
    )
    artifact_reasons = list(dict.fromkeys(
        list(strength_artifact.get("reason_codes") or [])
        + list(match_state_artifact.get("reason_codes") or [])
    ))
    return {
        "applicable": True,
        "decision_id": None,
        "prediction_id": None,
        "match_id": match.id,
        "competition_key": match.league,
        "season_key": match.season,
        "policy_version": DOMESTIC_CUP_POLICY_VERSION,
        "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
        "status": "SHADOW_BLOCKED",
        "effective_arm": "CONTROL",
        "production_effect": "NONE",
        "used_for_final_prediction": False,
        "reason_codes": list(dict.fromkeys([
            "NO_POLICY_DECISION_CAPTURED",
            *(
                ["DOMESTIC_CUP_POLICY_RECONSTRUCTED_DIAGNOSTIC"]
                if historical_without_capture else []
            ),
            *(evidence.get("reason_codes") if evidence else ["NO_FORWARD_EVIDENCE_RUN"]),
            *artifact_reasons,
        ])),
        "input_scope": scope,
        "match_state": state_payload,
        "candidate_lambdas": {},
        "published_lambda": {},
        "profile_selection": profile_selection,
        "components": components,
        "latest_evidence": evidence,
        "rollout_authority": authority,
    }


def build_domestic_cup_policy_health(db: Session) -> dict[str, Any]:
    """Return read-only policy, evidence, and immutable-ledger health."""
    ledger, excluded_legacy_evidence = _current_policy_ledger(db)
    authority = load_rollout_authority(db)
    evidence = _latest_evidence_payload(db)
    from backend.core.domestic_cup_formats import registry_health
    from backend.core.prediction.domestic_cup_strength_shadow import (
        load_strength_artifact,
    )
    registry = registry_health()
    strength_artifact = load_strength_artifact()
    kill_switch = os.getenv("DOMESTIC_CUP_KILL_SWITCH", "0").strip().lower() in {
        "1", "true", "yes", "on",
    }
    states = {
        str(config.get("state") or "SHADOW").upper()
        for config in authority.values()
    }
    if kill_switch or "KILLED" in states:
        status = "KILLED"
    elif "FULL" in states:
        status = "FULL"
    elif "CANARY" in states:
        status = "CANARY"
    elif evidence and evidence.get("status") == "CANARY_READY":
        status = "SHADOW_READY"
    else:
        status = "SHADOW_BLOCKED"
    return {
        "status": status,
        "policy_version": DOMESTIC_CUP_POLICY_VERSION,
        "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
        "kill_switch_active": kill_switch,
        "rollout_authority": authority,
        "latest_evidence": evidence,
        "ledger": ledger,
        "excluded_legacy_evidence": excluded_legacy_evidence,
        "format_registry": registry,
        "model_profiles": {
            "status": strength_artifact.get("status"),
            "coefficient_version": strength_artifact.get("coefficient_version"),
            "fallback_order": list(strength_artifact.get("fallback_order") or []),
            "rejected_profile_counts": dict(
                strength_artifact.get("rejected_profile_counts") or {}
            ),
            "production_allowed": bool(
                strength_artifact.get("production_allowed", False)
            ),
        },
    }


__all__ = (
    "persist_policy_decision",
    "policy_decision_id",
    "settle_policy_decisions",
    "apply_rollout_change",
    "build_domestic_cup_policy_health",
    "build_domestic_cup_policy_status",
    "latest_policy_decision_payload",
    "load_rollout_authority",
    "plan_rollout_change",
)
