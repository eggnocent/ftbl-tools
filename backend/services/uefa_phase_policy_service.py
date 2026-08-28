"""Persistence, settlement, rollout authority, and observability for UEFA."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import math
import os
from typing import Any, Mapping

from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.prediction.uefa_phase_policy import (
    UEFA_PHASE_POLICY_VERSION,
    load_uefa_phase_artifact,
)
from backend.models.database import (
    Match,
    MatchCompetitionObservation,
    UefaPhaseEvidenceRun,
    UefaPhasePolicyDecisionRow,
    UefaPhasePolicyResult,
    UefaPhaseRolloutEvent,
)
from backend.core.timeframes import wib_naive_to_utc_naive


def policy_decision_id(prediction_id: str, policy_checksum: str) -> str:
    return hashlib.sha256(
        f"{UEFA_PHASE_POLICY_VERSION}:{policy_checksum}:{prediction_id}".encode()
    ).hexdigest()


_ROLLOUT_STATES = {"SHADOW", "CANARY", "FULL", "KILLED"}


def _canonical_hash(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(
        dict(value), sort_keys=True, separators=(",", ":"), default=str,
    ).encode()).hexdigest()


def load_uefa_rollout_authority(
    db: Session,
    artifact: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return latest authority for the current artifact, defaulting SHADOW."""
    current = dict(artifact or load_uefa_phase_artifact())
    default = {
        "state": "SHADOW",
        "canary_percent": 0.0,
        "policy_version": UEFA_PHASE_POLICY_VERSION,
        "artifact_version": current.get("artifact_version"),
        "artifact_checksum": current.get("computed_checksum"),
        "event_id": None,
        "evidence_run_id": None,
    }
    bind = db.get_bind()
    if bind is None or not inspect(bind).has_table("uefa_phase_rollout_events"):
        return default
    row = db.query(UefaPhaseRolloutEvent).filter(
        UefaPhaseRolloutEvent.policy_version == UEFA_PHASE_POLICY_VERSION,
        UefaPhaseRolloutEvent.artifact_version == current.get("artifact_version"),
        UefaPhaseRolloutEvent.artifact_checksum == current.get("computed_checksum"),
    ).order_by(
        UefaPhaseRolloutEvent.created_at.desc(),
        UefaPhaseRolloutEvent.id.desc(),
    ).first()
    if row is None:
        return default
    evidence_public_id = None
    if row.evidence_run_id is not None:
        evidence_public_id = db.query(UefaPhaseEvidenceRun.run_id).filter(
            UefaPhaseEvidenceRun.id == row.evidence_run_id,
        ).scalar()
    return {
        "state": row.target_state,
        "canary_percent": float(row.canary_percent or 0.0),
        "policy_version": row.policy_version,
        "artifact_version": row.artifact_version,
        "artifact_checksum": row.artifact_checksum,
        "event_id": row.event_id,
        "evidence_run_id": evidence_public_id,
        "evidence_row_id": row.evidence_run_id,
        "automatic": bool(row.automatic),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def plan_uefa_rollout_change(
    db: Session,
    *,
    target_state: str,
    canary_percent: float = 0.0,
    evidence_run_id: str | None,
    operator_reason: str,
    actor: str,
    automatic: bool = False,
) -> dict[str, Any]:
    """Validate a rollout transition without mutating the authority ledger."""
    target = str(target_state or "").strip().upper()
    reasons: list[str] = []
    if target not in _ROLLOUT_STATES:
        reasons.append("UEFA_PHASE_ROLLOUT_TARGET_INVALID")
    try:
        percent = float(canary_percent)
    except (TypeError, ValueError):
        percent = math.nan
    if not math.isfinite(percent) or not 0.0 <= percent <= 10.0:
        reasons.append("UEFA_PHASE_CANARY_PERCENT_INVALID")
    if target == "CANARY" and not 0.0 < percent <= 10.0:
        reasons.append("UEFA_PHASE_CANARY_PERCENT_REQUIRED")
    if target != "CANARY":
        percent = 0.0
    if not str(operator_reason or "").strip():
        reasons.append("UEFA_PHASE_OPERATOR_REASON_REQUIRED")
    if not str(actor or "").strip():
        reasons.append("UEFA_PHASE_ACTOR_REQUIRED")

    artifact = load_uefa_phase_artifact()
    if artifact.get("status") != "READY" or not artifact.get("computed_checksum"):
        reasons.append("UEFA_PHASE_ARTIFACT_NOT_READY")
    authority = load_uefa_rollout_authority(db, artifact)
    previous = str(authority.get("state") or "SHADOW")
    evidence = None
    if evidence_run_id:
        evidence = db.query(UefaPhaseEvidenceRun).filter(
            UefaPhaseEvidenceRun.run_id == str(evidence_run_id),
        ).one_or_none()
        if evidence is None:
            reasons.append("UEFA_PHASE_EVIDENCE_RUN_NOT_FOUND")
        else:
            report = dict(evidence.report_json or {})
            if _canonical_hash(report) != evidence.report_checksum:
                reasons.append("UEFA_PHASE_EVIDENCE_CHECKSUM_MISMATCH")
            if evidence.artifact_checksum != artifact.get("computed_checksum"):
                reasons.append("UEFA_PHASE_EVIDENCE_ARTIFACT_DRIFT")
    # Publishing PHASE requires forward evidence measured on the SAME production
    # lambda, at both tiers.  The offline holdout that grants
    # ``artifact.status == READY`` compares a phase constant with a competition
    # constant on rows carrying no team identity, so on its own it cannot tell a
    # structural phase effect from the phase simply containing different teams --
    # a component production lambda already holds, which would then be applied
    # twice.  Demotions (SHADOW/KILLED) deliberately require nothing: rollback
    # must never be gated on evidence.
    if target in {"CANARY", "FULL"}:
        if evidence is None:
            reasons.append("UEFA_PHASE_FORWARD_EVIDENCE_REQUIRED")
        elif dict(evidence.gate_json or {}).get("eligible_for_canary") is not True:
            reasons.append("UEFA_PHASE_FORWARD_EVIDENCE_GATE_FAILED")
    if target == "FULL":
        if previous != "CANARY":
            reasons.append("UEFA_PHASE_FULL_REQUIRES_CANARY")
        if evidence is None:
            reasons.append("UEFA_PHASE_FULL_EVIDENCE_REQUIRED")
        elif dict(evidence.gate_json or {}).get("eligible_for_full") is not True:
            reasons.append("UEFA_PHASE_FULL_EVIDENCE_GATE_FAILED")
    return {
        "allowed": not reasons,
        "previous_state": previous,
        "target_state": target,
        "canary_percent": percent,
        "evidence_run": evidence,
        "evidence_run_id": evidence.run_id if evidence else None,
        "evidence_checksum": evidence.report_checksum if evidence else None,
        "policy_version": UEFA_PHASE_POLICY_VERSION,
        "artifact_version": artifact.get("artifact_version"),
        "artifact_checksum": artifact.get("computed_checksum"),
        "operator_reason": str(operator_reason or "").strip(),
        "actor": str(actor or "").strip(),
        "automatic": bool(automatic),
        "reason_codes": list(dict.fromkeys(reasons)),
    }


def apply_uefa_rollout_change(db: Session, **kwargs: Any) -> UefaPhaseRolloutEvent:
    """Append one validated transition; authority is never updated in place."""
    plan = plan_uefa_rollout_change(db, **kwargs)
    if not plan["allowed"]:
        raise ValueError(
            "UEFA_PHASE_ROLLOUT_CHANGE_REJECTED: "
            + ",".join(plan["reason_codes"])
        )
    current = load_uefa_rollout_authority(db)
    if (
        current.get("event_id")
        and current.get("state") == plan["target_state"]
        and float(current.get("canary_percent") or 0.0)
        == float(plan["canary_percent"] or 0.0)
    ):
        existing_current = db.query(UefaPhaseRolloutEvent).filter_by(
            event_id=str(current["event_id"]),
        ).one_or_none()
        if existing_current is not None:
            return existing_current
    evidence = plan.pop("evidence_run")
    identity = _canonical_hash({
        key: plan.get(key) for key in (
            "previous_state", "target_state", "canary_percent",
            "evidence_run_id", "evidence_checksum", "policy_version",
            "artifact_version", "artifact_checksum", "operator_reason",
            "actor", "automatic",
        )
    })
    existing = db.query(UefaPhaseRolloutEvent).filter_by(event_id=identity).one_or_none()
    if existing is not None:
        return existing
    row = UefaPhaseRolloutEvent(
        event_id=identity,
        previous_state=plan["previous_state"],
        target_state=plan["target_state"],
        canary_percent=plan["canary_percent"],
        evidence_run_id=evidence.id if evidence else None,
        evidence_checksum=plan["evidence_checksum"],
        policy_version=plan["policy_version"],
        artifact_version=plan["artifact_version"],
        artifact_checksum=plan["artifact_checksum"],
        operator_reason=plan["operator_reason"],
        actor=plan["actor"],
        automatic=plan["automatic"],
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return db.query(UefaPhaseRolloutEvent).filter_by(event_id=identity).one()
    db.refresh(row)
    return row


def _probability(value: Any) -> float:
    parsed = float(value)
    if parsed > 1.0:
        parsed /= 100.0
    if not math.isfinite(parsed) or not 0.0 <= parsed <= 1.0:
        raise ValueError("probability must be within [0, 1]")
    return parsed


def _published_probabilities(poisson_data: Mapping[str, Any]) -> dict[str, Any]:
    p1x2 = {
        key: _probability(value)
        for key, value in dict(poisson_data.get("p1x2") or {}).items()
        if key in {"home", "draw", "away"}
    }
    if set(p1x2) != {"home", "draw", "away"}:
        raise ValueError("complete 1X2 probability distribution required")
    total_1x2 = sum(p1x2.values())
    if not 0.98 <= total_1x2 <= 1.02:
        raise ValueError("1X2 probability distribution must sum to one")
    btts = dict(poisson_data.get("p_btts_production") or poisson_data.get("p_btts") or {})
    effects = dict(poisson_data.get("uefa_phase_market_effects") or {})
    over = effects.get("over_2_5_probability")
    if over is None:
        over = dict(poisson_data.get("ou_table") or {}).get("2.5")
    return {
        "p1x2": p1x2,
        "btts_yes": _probability(btts.get("yes", 50.0)),
        "over_2_5": _probability(over if over is not None else 50.0),
    }


def _frozen_policy_probabilities(
    policy: Mapping[str, Any], poisson_data: Mapping[str, Any],
) -> dict[str, Any]:
    frozen = dict(policy.get("published_probabilities") or {})
    try:
        p1x2 = {
            key: _probability(value)
            for key, value in dict(frozen["p1x2"]).items()
        }
        total = sum(p1x2.values())
        if set(p1x2) != {"home", "draw", "away"} or not 0.98 <= total <= 1.02:
            raise ValueError("invalid paired 1X2")
        return {
            "p1x2": p1x2,
            "btts_yes": _probability(frozen["btts_yes"]),
            "over_2_5": _probability(frozen["over_2_5"]),
        }
    except (KeyError, TypeError, ValueError):
        return _published_probabilities(poisson_data)


def persist_uefa_phase_decision(
    db: Session,
    *,
    prediction_id: str,
    match: Match,
    match_state: Mapping[str, Any],
    policy: Mapping[str, Any],
    poisson_data: Mapping[str, Any],
    captured_at: datetime,
) -> UefaPhasePolicyDecisionRow:
    checksum = str(policy.get("policy_checksum") or "")
    if len(checksum) != 64 or any(character not in "0123456789abcdef" for character in checksum.casefold()):
        raise ValueError("valid SHA-256 policy checksum required")
    identity = policy_decision_id(prediction_id, checksum)
    market_effects = dict(poisson_data.get("uefa_phase_market_effects") or {})
    published_lambda = {
        "home": float(poisson_data.get("lambda_home")),
        "away": float(poisson_data.get("lambda_away")),
    }
    if any(not math.isfinite(value) or value <= 0 for value in published_lambda.values()):
        raise ValueError("positive finite published lambda required")
    actual_probabilities = _published_probabilities(poisson_data)
    frozen_probabilities = _frozen_policy_probabilities(policy, poisson_data)
    published_probabilities = actual_probabilities
    effective_arm = str(policy.get("effective_arm") or "CONTROL").upper()
    if effective_arm not in {"CONTROL", "PHASE"}:
        effective_arm = "CONTROL"
    control_lambda = dict(policy.get("control_lambda") or {})
    candidate_lambda = dict(policy.get("candidate_lambda") or {})
    control_probabilities = dict(policy.get("control_probabilities") or {})
    candidate_probabilities = dict(policy.get("candidate_probabilities") or {})
    expected_lambda = (
        candidate_lambda if effective_arm == "PHASE" else control_lambda
    )
    expected_probabilities = (
        candidate_probabilities if effective_arm == "PHASE"
        else control_probabilities
    )
    paired = bool(
        control_lambda and candidate_lambda
        and control_probabilities and candidate_probabilities
    )
    publication_integrity = "LEGACY_UNPAIRED"
    if paired:
        publication_integrity = (
            "VALID" if expected_lambda == published_lambda
            and expected_probabilities == published_probabilities
            and frozen_probabilities == published_probabilities
            else "PUBLICATION_MISMATCH"
        )

    def is_same_publication(row: UefaPhasePolicyDecisionRow) -> bool:
        return bool(
            int(row.match_id) == int(match.id)
            and dict(row.match_state_json or {}) == dict(match_state)
            and dict(row.policy_snapshot_json or {}) == dict(policy)
            and dict(row.published_lambda_json or {}) == published_lambda
            and dict(row.published_probabilities_json or {}) == published_probabilities
            and dict(row.market_effects_json or {}) == market_effects
            and str(row.effective_arm or "CONTROL") == effective_arm
            and dict(row.control_lambda_json or {}) == control_lambda
            and dict(row.candidate_lambda_json or {}) == candidate_lambda
        )

    existing = db.query(UefaPhasePolicyDecisionRow).filter_by(
        decision_id=identity,
    ).one_or_none()
    if existing is not None:
        if not is_same_publication(existing):
            raise ValueError("UEFA_PHASE_PREDICTION_POLICY_DRIFT")
        return existing
    existing_prediction = db.query(UefaPhasePolicyDecisionRow).filter_by(
        prediction_id=str(prediction_id),
    ).one_or_none()
    if existing_prediction is not None:
        raise ValueError("UEFA_PHASE_PREDICTION_POLICY_DRIFT")
    kickoff_at = match.match_date
    row = UefaPhasePolicyDecisionRow(
        decision_id=identity,
        prediction_id=str(prediction_id),
        match_id=int(match.id),
        competition_code=str(policy.get("competition_code") or ""),
        season_key=policy.get("season_key") or match.season,
        kickoff_at=kickoff_at,
        captured_at=captured_at,
        is_pre_kickoff=bool(
            kickoff_at is not None
            and captured_at < wib_naive_to_utc_naive(kickoff_at)
        ),
        policy_version=str(policy.get("policy_version") or UEFA_PHASE_POLICY_VERSION),
        policy_checksum=checksum,
        artifact_version=policy.get("artifact_version"),
        artifact_checksum=policy.get("artifact_checksum"),
        status=str(policy.get("status") or "GENERIC_FALLBACK"),
        evidence_mode=str(policy.get("evidence_mode") or "NONE"),
        phase_key=str(policy.get("phase_key") or "GENERIC_UEFA"),
        profile_key=str(policy.get("profile_key") or "UNKNOWN"),
        match_state_json=dict(match_state),
        policy_snapshot_json=dict(policy),
        pre_phase_lambda_json=dict(policy.get("pre_phase_lambda") or {}),
        published_lambda_json=published_lambda,
        published_probabilities_json=published_probabilities,
        market_effects_json=market_effects,
        rollout_status=str(policy.get("rollout_status") or "LEGACY_UNPAIRED"),
        effective_arm=effective_arm,
        configured_authority_json=dict(policy.get("configured_authority") or {}),
        assignment_json=dict(policy.get("assignment") or {}),
        control_lambda_json=control_lambda,
        candidate_lambda_json=candidate_lambda,
        control_probabilities_json=control_probabilities,
        candidate_probabilities_json=candidate_probabilities,
        publication_integrity_status=publication_integrity,
        evidence_eligible=bool(
            paired
            and publication_integrity == "VALID"
            and policy.get("evidence_eligible") is True
            and kickoff_at is not None
            and captured_at < wib_naive_to_utc_naive(kickoff_at)
        ),
        reason_codes_json=list(policy.get("reason_codes") or []),
        production_effect=str(policy.get("production_effect") or "GENERIC_UEFA_ONLY"),
        used_for_final_prediction=bool(policy.get("used_for_final_prediction")),
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raced = db.query(UefaPhasePolicyDecisionRow).filter_by(
            decision_id=identity,
        ).one_or_none()
        if raced is None or not is_same_publication(raced):
            raise ValueError("UEFA_PHASE_PREDICTION_POLICY_DRIFT")
        return raced
    db.refresh(row)
    return row


def _regulation_score(db: Session, match_id: int) -> tuple[int, int] | None:
    rows = db.query(MatchCompetitionObservation).filter(
        MatchCompetitionObservation.match_id == int(match_id),
        MatchCompetitionObservation.evidence_mode == "FORWARD_PIT",
        MatchCompetitionObservation.regulation_home_score.isnot(None),
        MatchCompetitionObservation.regulation_away_score.isnot(None),
    ).order_by(
        MatchCompetitionObservation.observed_at.desc(),
        MatchCompetitionObservation.id.desc(),
    ).all()
    latest: dict[str, tuple[int, int]] = {}
    for row in rows:
        latest.setdefault(str(row.provider or "unknown").casefold(), (
            int(row.regulation_home_score), int(row.regulation_away_score),
        ))
    values = set(latest.values())
    if len(values) != 1:
        return None
    score = next(iter(values))
    return score if min(score) >= 0 else None


def _metrics_for_prediction(
    lambdas: Mapping[str, Any],
    probabilities: Mapping[str, Any],
    home_score: int,
    away_score: int,
) -> dict[str, float] | None:
    try:
        lh, la = float(lambdas["home"]), float(lambdas["away"])
        p1x2 = {key: _probability(value) for key, value in dict(probabilities["p1x2"]).items()}
        total = sum(p1x2.values())
        p1x2 = {key: value / total for key, value in p1x2.items()}
        p_btts = _probability(probabilities["btts_yes"])
        p_over = _probability(probabilities["over_2_5"])
        if min(lh, la) <= 0 or set(p1x2) != {"home", "draw", "away"}:
            return None
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    outcome = "home" if home_score > away_score else (
        "away" if away_score > home_score else "draw"
    )
    actual_btts = home_score > 0 and away_score > 0
    actual_over = home_score + away_score > 2
    return {
        "poisson_nll": round((
            lh - home_score * math.log(lh) + math.lgamma(home_score + 1)
            + la - away_score * math.log(la) + math.lgamma(away_score + 1)
        ) / 2.0, 6),
        "goal_mae": round((abs(lh - home_score) + abs(la - away_score)) / 2.0, 6),
        "log_loss_1x2": round(-math.log(max(p1x2[outcome], 1e-12)), 6),
        "brier_1x2": round(sum(
            (value - float(key == outcome)) ** 2 for key, value in p1x2.items()
        ), 6),
        "brier_btts": round((p_btts - float(actual_btts)) ** 2, 6),
        "brier_over_2_5": round((p_over - float(actual_over)) ** 2, 6),
    }


def _settlement_metrics(
    decision: UefaPhasePolicyDecisionRow,
    home_score: int,
    away_score: int,
) -> dict[str, Any] | None:
    published = _metrics_for_prediction(
        dict(decision.published_lambda_json or {}),
        dict(decision.published_probabilities_json or {}),
        home_score,
        away_score,
    )
    if published is None:
        return None
    if not bool(decision.evidence_eligible):
        # Phase-4 compatibility: settle for diagnostics, but the evaluator only
        # admits rows with explicit paired control/phase metrics.
        return published
    control = _metrics_for_prediction(
        dict(decision.control_lambda_json or {}),
        dict(decision.control_probabilities_json or {}),
        home_score,
        away_score,
    )
    phase = _metrics_for_prediction(
        dict(decision.candidate_lambda_json or {}),
        dict(decision.candidate_probabilities_json or {}),
        home_score,
        away_score,
    )
    if control is None or phase is None:
        return None
    return {"control": control, "phase": phase, "published": published}


def settle_uefa_phase_decisions(
    db: Session,
    *,
    match_id: int | None = None,
) -> dict[str, int]:
    query = (
        db.query(UefaPhasePolicyDecisionRow, Match)
        .join(Match, Match.id == UefaPhasePolicyDecisionRow.match_id)
        .outerjoin(
            UefaPhasePolicyResult,
            UefaPhasePolicyResult.decision_id == UefaPhasePolicyDecisionRow.id,
        )
        .filter(
            UefaPhasePolicyResult.id.is_(None),
            Match.status == "finished",
            UefaPhasePolicyDecisionRow.is_pre_kickoff.is_(True),
        )
    )
    if match_id is not None:
        query = query.filter(Match.id == int(match_id))
    settled = skipped = 0
    for decision, match in query.order_by(UefaPhasePolicyDecisionRow.id).all():
        score = _regulation_score(db, int(match.id))
        if score is None:
            skipped += 1
            continue
        metrics = _settlement_metrics(decision, *score)
        if metrics is None:
            skipped += 1
            continue
        result_id = hashlib.sha256(
            f"uefa-phase-result:{decision.decision_id}".encode()
        ).hexdigest()
        db.add(UefaPhasePolicyResult(
            result_id=result_id,
            decision_id=decision.id,
            match_id=int(match.id),
            regulation_home_score=score[0],
            regulation_away_score=score[1],
            result_1x2="HOME" if score[0] > score[1] else (
                "AWAY" if score[1] > score[0] else "DRAW"
            ),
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


def _decision_payload(row: UefaPhasePolicyDecisionRow | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "decision_id": row.decision_id,
        "prediction_id": row.prediction_id,
        "match_id": row.match_id,
        "competition_code": row.competition_code,
        "season_key": row.season_key,
        "captured_at": row.captured_at.isoformat() if row.captured_at else None,
        "policy_version": row.policy_version,
        "policy_checksum": row.policy_checksum,
        "artifact_version": row.artifact_version,
        "artifact_checksum": row.artifact_checksum,
        "status": row.status,
        "evidence_mode": row.evidence_mode,
        "phase_key": row.phase_key,
        "profile_key": row.profile_key,
        "rollout_status": row.rollout_status,
        "effective_arm": row.effective_arm,
        "configured_authority": dict(row.configured_authority_json or {}),
        "assignment": dict(row.assignment_json or {}),
        "match_state": dict(row.match_state_json or {}),
        "policy": dict(row.policy_snapshot_json or {}),
        "control_lambda": dict(row.control_lambda_json or {}),
        "candidate_lambda": dict(row.candidate_lambda_json or {}),
        "published_lambda": dict(row.published_lambda_json or {}),
        "control_probabilities": dict(row.control_probabilities_json or {}),
        "candidate_probabilities": dict(row.candidate_probabilities_json or {}),
        "published_probabilities": dict(row.published_probabilities_json or {}),
        "market_effects": dict(row.market_effects_json or {}),
        "reason_codes": list(row.reason_codes_json or []),
        "production_effect": row.production_effect,
        "used_for_final_prediction": bool(row.used_for_final_prediction),
        "publication_integrity_status": row.publication_integrity_status,
        "evidence_eligible": bool(row.evidence_eligible),
    }


def latest_uefa_phase_decision(db: Session, match_id: int) -> dict[str, Any] | None:
    artifact = load_uefa_phase_artifact()
    row = db.query(UefaPhasePolicyDecisionRow).filter(
        UefaPhasePolicyDecisionRow.match_id == int(match_id),
        UefaPhasePolicyDecisionRow.policy_version == UEFA_PHASE_POLICY_VERSION,
        UefaPhasePolicyDecisionRow.artifact_version == artifact.get("artifact_version"),
        UefaPhasePolicyDecisionRow.artifact_checksum == artifact.get("computed_checksum"),
    ).order_by(
        UefaPhasePolicyDecisionRow.captured_at.desc(),
        UefaPhasePolicyDecisionRow.id.desc(),
    ).first()
    return _decision_payload(row)


def _latest_uefa_evidence(db: Session, artifact: Mapping[str, Any]) -> dict[str, Any] | None:
    bind = db.get_bind()
    if bind is None or not inspect(bind).has_table("uefa_phase_evidence_runs"):
        return None
    row = db.query(UefaPhaseEvidenceRun).filter(
        UefaPhaseEvidenceRun.policy_version == UEFA_PHASE_POLICY_VERSION,
        UefaPhaseEvidenceRun.artifact_version == artifact.get("artifact_version"),
        UefaPhaseEvidenceRun.artifact_checksum == artifact.get("computed_checksum"),
    ).order_by(
        UefaPhaseEvidenceRun.finished_at.desc(),
        UefaPhaseEvidenceRun.id.desc(),
    ).first()
    if row is None:
        return None
    return {
        "run_id": row.run_id,
        "status": row.status,
        "report_checksum": row.report_checksum,
        "reason_codes": list(row.reason_codes_json or []),
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "gate": dict(row.gate_json or {}),
        "report": dict(row.report_json or {}),
    }


def build_uefa_phase_policy_status(db: Session, match: Match) -> dict[str, Any]:
    """Build the read-only match card from canonical state and rollout ledgers."""
    from backend.core.competition_formats import resolve_competition_code
    from backend.core.timeframes import availability_cutoff_utc
    from backend.services.competition_state import resolve_competition_match_state

    code = resolve_competition_code(match.league)
    artifact = load_uefa_phase_artifact()
    authority = load_uefa_rollout_authority(db, artifact)
    evidence = _latest_uefa_evidence(db, artifact)
    base = {
        "applicable": code in {"UCL", "UEL", "UECL"},
        "match_id": match.id,
        "policy_version": UEFA_PHASE_POLICY_VERSION,
        "artifact": {
            "status": artifact.get("status"),
            "artifact_version": artifact.get("artifact_version"),
            "artifact_checksum": artifact.get("computed_checksum"),
            "reason_codes": list(artifact.get("reason_codes") or []),
        },
        "rollout_authority": authority,
        "latest_evidence": evidence,
    }
    if not base["applicable"]:
        return {**base, "status": "NOT_APPLICABLE", "match_state": None}
    latest = latest_uefa_phase_decision(db, int(match.id))
    if latest is not None:
        return {**base, **latest, "applicable": True}
    try:
        state = resolve_competition_match_state(
            db, match, as_of_utc=availability_cutoff_utc(match.match_date),
        ).to_dict()
    except Exception:
        state = {
            "competition_code": code,
            "resolution_status": "UNRESOLVED",
            "reason_codes": ["UEFA_PHASE_STATE_UNAVAILABLE"],
        }
    return {
        **base,
        "status": "NO_DECISION",
        "rollout_status": "NOT_CAPTURED",
        "effective_arm": "CONTROL",
        "production_effect": "GENERIC_UEFA_ONLY",
        "used_for_final_prediction": False,
        "evidence_eligible": False,
        "match_state": state,
        "reason_codes": list(state.get("reason_codes") or []),
    }


def build_uefa_phase_policy_health(db: Session) -> dict[str, Any]:
    artifact = load_uefa_phase_artifact()
    all_decisions = db.query(UefaPhasePolicyDecisionRow).count()
    legacy_active = db.query(UefaPhasePolicyDecisionRow).filter(
        UefaPhasePolicyDecisionRow.status == "ACTIVE",
    ).count()
    authority = load_uefa_rollout_authority(db, artifact)
    current_filter = (
        UefaPhasePolicyDecisionRow.policy_version == UEFA_PHASE_POLICY_VERSION,
        UefaPhasePolicyDecisionRow.artifact_version == artifact.get("artifact_version"),
        UefaPhasePolicyDecisionRow.artifact_checksum == artifact.get("computed_checksum"),
    )
    decisions = db.query(UefaPhasePolicyDecisionRow).filter(*current_filter).count()
    current_ids = [row.id for row in db.query(UefaPhasePolicyDecisionRow.id).filter(
        *current_filter,
    ).all()]
    settled = (
        db.query(UefaPhasePolicyResult).filter(
            UefaPhasePolicyResult.decision_id.in_(current_ids),
        ).count()
        if current_ids else 0
    )
    control = db.query(UefaPhasePolicyDecisionRow).filter(
        *current_filter,
        UefaPhasePolicyDecisionRow.effective_arm == "CONTROL",
    ).count()
    canary = db.query(UefaPhasePolicyDecisionRow).filter(
        *current_filter,
        UefaPhasePolicyDecisionRow.effective_arm == "PHASE",
    ).count()
    integrity_violations = db.query(UefaPhasePolicyDecisionRow).filter(
        *current_filter,
        UefaPhasePolicyDecisionRow.evidence_eligible.is_(True),
        UefaPhasePolicyDecisionRow.publication_integrity_status != "VALID",
    ).count()
    legacy = db.query(UefaPhasePolicyDecisionRow).count() - decisions
    settlement_backlog = (
        db.query(UefaPhasePolicyDecisionRow)
        .join(Match, Match.id == UefaPhasePolicyDecisionRow.match_id)
        .outerjoin(
            UefaPhasePolicyResult,
            UefaPhasePolicyResult.decision_id == UefaPhasePolicyDecisionRow.id,
        )
        .filter(
            UefaPhasePolicyResult.id.is_(None),
            Match.status == "finished",
            UefaPhasePolicyDecisionRow.is_pre_kickoff.is_(True),
            *current_filter,
        )
        .count()
    )
    kill_switch = str(os.getenv(
        "UEFA_PHASE_POLICY_KILL_SWITCH", "0",
    )).casefold() in {"1", "true", "yes", "on"}
    evidence = _latest_uefa_evidence(db, artifact)
    state = str(authority.get("state") or "SHADOW")
    return {
        "status": (
            "KILLED" if kill_switch or state == "KILLED"
            else state if artifact.get("status") == "READY"
            else "BLOCKED"
        ),
        "policy_version": UEFA_PHASE_POLICY_VERSION,
        "artifact": {
            "status": artifact.get("status"),
            "artifact_version": artifact.get("artifact_version"),
            "artifact_checksum": artifact.get("computed_checksum"),
            "production_allowed": bool(artifact.get("production_allowed")),
            "reason_codes": list(artifact.get("reason_codes") or []),
        },
        "kill_switch_active": kill_switch,
        "rollout_authority": authority,
        "latest_evidence": evidence,
        # Backward-compatible Phase-4 counters; Phase-5 consumers should use
        # the artifact-scoped `ledger` block below.
        "decisions": all_decisions,
        "active_decisions": legacy_active,
        "generic_fallback_decisions": max(0, all_decisions - legacy_active),
        "settled_results": db.query(UefaPhasePolicyResult).count(),
        "unsettled_decisions": max(
            0, all_decisions - db.query(UefaPhasePolicyResult).count(),
        ),
        "ledger": {
            "decisions": decisions,
            "control_decisions": control,
            "canary_decisions": canary,
            "settled_results": settled,
            "unsettled_decisions": max(0, decisions - settled),
            "legacy_decisions_excluded": max(0, legacy),
            "publication_integrity_violations": integrity_violations,
        },
        "settlement_backlog": settlement_backlog,
    }


__all__ = (
    "apply_uefa_rollout_change",
    "build_uefa_phase_policy_health",
    "build_uefa_phase_policy_status",
    "latest_uefa_phase_decision",
    "load_uefa_rollout_authority",
    "plan_uefa_rollout_change",
    "persist_uefa_phase_decision",
    "policy_decision_id",
    "settle_uefa_phase_decisions",
)
