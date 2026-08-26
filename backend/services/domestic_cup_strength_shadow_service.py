"""Persistence adapter for immutable domestic-cup strength shadow evidence."""
from __future__ import annotations

from datetime import datetime
import math
from typing import Any, Mapping

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.prediction.domestic_cup_strength_shadow import (
    STRENGTH_SHADOW_POLICY_VERSION,
    shadow_observation_id,
)
from backend.models.database import (
    DomesticCupStrengthShadowResult,
    DomesticCupStrengthShadowSnapshot,
    Match,
)


def persist_strength_shadow(
    db: Session,
    *,
    prediction_id: str,
    match: Match,
    shadow: Mapping[str, Any],
    context_resolver_version: str | None = None,
) -> DomesticCupStrengthShadowSnapshot:
    """Insert one frozen observation, idempotent for a prediction run."""
    observation_id = shadow_observation_id(prediction_id)
    existing = db.query(DomesticCupStrengthShadowSnapshot).filter_by(
        observation_id=observation_id,
    ).one_or_none()
    if existing is not None:
        return existing
    features = dict(shadow.get("features") or {})
    captured_at = datetime.fromisoformat(str(shadow["captured_at"]))
    row = DomesticCupStrengthShadowSnapshot(
        observation_id=observation_id,
        prediction_id=prediction_id,
        match_id=int(match.id),
        competition_key=str(features.get("competition_key") or match.league),
        season_key=features.get("season_key"),
        kickoff_at=match.match_date,
        captured_at=captured_at,
        is_pre_kickoff=bool(shadow.get("is_pre_kickoff")),
        policy_version=str(
            shadow.get("policy_version") or STRENGTH_SHADOW_POLICY_VERSION),
        context_resolver_version=context_resolver_version,
        coefficient_version=shadow.get("coefficient_version"),
        eligible=bool(shadow.get("eligible")),
        status=str(shadow.get("status") or "INELIGIBLE"),
        reason_codes_json=list(shadow.get("reason_codes") or []),
        feature_snapshot_json=features,
        production_lambda_json=shadow.get("production_lambda"),
        candidate_lambda_json=shadow.get("candidate_lambda"),
        production_probabilities_json=shadow.get("production_probabilities"),
        candidate_probabilities_json=shadow.get("candidate_probabilities"),
        used_for_final_prediction=False,
        production_allowed=False,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return db.query(DomesticCupStrengthShadowSnapshot).filter_by(
            observation_id=observation_id,
        ).one()
    db.refresh(row)
    return row


def _poisson_nll(score_home: int, score_away: int, lambdas: Mapping[str, Any]) -> float:
    home = float(lambdas["home"])
    away = float(lambdas["away"])
    value = (
        home - score_home * math.log(home) + math.lgamma(score_home + 1)
        + away - score_away * math.log(away) + math.lgamma(score_away + 1)
    )
    return round(value, 6)


def _brier(result: str, probabilities: Mapping[str, Any]) -> float:
    keys = {"HOME": "home", "DRAW": "draw", "AWAY": "away"}
    values = {key: float(probabilities.get(value, 0.0)) for key, value in keys.items()}
    scale = 100.0 if sum(values.values()) > 1.5 else 1.0
    scaled = {key: value / scale for key, value in values.items()}
    total = sum(scaled.values())
    if total <= 0:
        raise ValueError("1X2 probabilities have no positive mass")
    normalized = {key: value / total for key, value in scaled.items()}
    return round(sum(
        (probability - (1.0 if key == result else 0.0)) ** 2
        for key, probability in normalized.items()
    ), 6)


def _goal_mae(score_home: int, score_away: int, lambdas: Mapping[str, Any]) -> float:
    return round((
        abs(float(lambdas["home"]) - score_home)
        + abs(float(lambdas["away"]) - score_away)
    ) / 2.0, 6)


def settle_strength_shadow_snapshots(
    db: Session,
    *,
    match_id: int | None = None,
) -> dict[str, int]:
    """Append results for finished eligible snapshots without updating evidence."""
    query = (
        db.query(DomesticCupStrengthShadowSnapshot, Match)
        .join(Match, Match.id == DomesticCupStrengthShadowSnapshot.match_id)
        .outerjoin(
            DomesticCupStrengthShadowResult,
            DomesticCupStrengthShadowResult.snapshot_id
            == DomesticCupStrengthShadowSnapshot.id,
        )
        .filter(
            DomesticCupStrengthShadowResult.id.is_(None),
            DomesticCupStrengthShadowSnapshot.eligible.is_(True),
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
        )
    )
    if match_id is not None:
        query = query.filter(Match.id == match_id)
    settled = skipped = 0
    for snapshot, match in query.order_by(DomesticCupStrengthShadowSnapshot.id).all():
        baseline_lambda = dict(snapshot.production_lambda_json or {})
        candidate_lambda = dict(snapshot.candidate_lambda_json or {})
        baseline_probs = dict(snapshot.production_probabilities_json or {})
        candidate_probs = dict(snapshot.candidate_probabilities_json or {})
        if not all((baseline_lambda, candidate_lambda, baseline_probs, candidate_probs)):
            skipped += 1
            continue
        result = (
            "HOME" if match.home_score > match.away_score
            else "AWAY" if match.away_score > match.home_score
            else "DRAW"
        )
        db.add(DomesticCupStrengthShadowResult(
            snapshot_id=snapshot.id,
            match_id=match.id,
            home_score=match.home_score,
            away_score=match.away_score,
            result_1x2=result,
            baseline_poisson_nll=_poisson_nll(
                match.home_score, match.away_score, baseline_lambda),
            candidate_poisson_nll=_poisson_nll(
                match.home_score, match.away_score, candidate_lambda),
            baseline_brier=_brier(result, baseline_probs),
            candidate_brier=_brier(result, candidate_probs),
            baseline_goal_mae=_goal_mae(
                match.home_score, match.away_score, baseline_lambda),
            candidate_goal_mae=_goal_mae(
                match.home_score, match.away_score, candidate_lambda),
        ))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            skipped += 1
            continue
        settled += 1
    return {"settled": settled, "skipped": skipped}


__all__ = (
    "persist_strength_shadow",
    "settle_strength_shadow_snapshots",
)
