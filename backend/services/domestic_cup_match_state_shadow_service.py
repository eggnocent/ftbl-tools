"""Persistence and regulation-time settlement for match-state shadow rows."""
from __future__ import annotations

from datetime import datetime
import math
from typing import Any, Mapping

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.prediction.domestic_cup_match_state_shadow import (
    MATCH_STATE_SHADOW_POLICY_VERSION,
    shadow_observation_id,
)
from backend.models.database import (
    DomesticCupMatchStateObservation,
    DomesticCupMatchStateShadowResult,
    DomesticCupMatchStateShadowSnapshot,
    Match,
)


def persist_match_state_shadow(
    db: Session,
    *,
    prediction_id: str,
    match: Match,
    shadow: Mapping[str, Any],
) -> DomesticCupMatchStateShadowSnapshot:
    """Insert one immutable shadow observation, idempotent per prediction."""
    observation_id = shadow_observation_id(prediction_id)
    existing = db.query(DomesticCupMatchStateShadowSnapshot).filter_by(
        observation_id=observation_id,
    ).one_or_none()
    if existing is not None:
        return existing
    state = dict(shadow.get("state") or {})
    row = DomesticCupMatchStateShadowSnapshot(
        observation_id=observation_id,
        prediction_id=prediction_id,
        match_id=int(match.id),
        competition_key=str(state.get("competition_key") or match.league),
        season_key=state.get("season_key") or match.season,
        kickoff_at=match.match_date,
        captured_at=datetime.fromisoformat(str(shadow["captured_at"])),
        is_pre_kickoff=bool(shadow.get("is_pre_kickoff")),
        policy_version=str(
            shadow.get("policy_version") or MATCH_STATE_SHADOW_POLICY_VERSION
        ),
        coefficient_version=shadow.get("coefficient_version"),
        eligible=bool(shadow.get("eligible")),
        status=str(shadow.get("status") or "INELIGIBLE"),
        reason_codes_json=list(shadow.get("reason_codes") or []),
        state_snapshot_json=state,
        applied_components_json=list(shadow.get("applied_components") or []),
        published_production_lambda_json=shadow.get("published_production_lambda"),
        published_production_probabilities_json=shadow.get(
            "published_production_probabilities"
        ),
        control_lambda_json=shadow.get("control_lambda"),
        control_probabilities_json=shadow.get("control_probabilities"),
        candidate_lambda_json=shadow.get("candidate_lambda"),
        candidate_probabilities_json=shadow.get("candidate_probabilities"),
        used_for_final_prediction=False,
        production_allowed=False,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return db.query(DomesticCupMatchStateShadowSnapshot).filter_by(
            observation_id=observation_id,
        ).one()
    db.refresh(row)
    return row


def _probability(value: Any) -> float:
    parsed = float(value)
    if parsed > 1.0:
        parsed /= 100.0
    if not math.isfinite(parsed) or not 0.0 <= parsed <= 1.0:
        raise ValueError("probability must be finite and within [0, 1]")
    return parsed


def _poisson_nll(home_score: int, away_score: int, lambdas: Mapping[str, Any]) -> float:
    home = float(lambdas["home"])
    away = float(lambdas["away"])
    return round(
        home - home_score * math.log(home) + math.lgamma(home_score + 1)
        + away - away_score * math.log(away) + math.lgamma(away_score + 1),
        6,
    )


def _goal_mae(home_score: int, away_score: int, lambdas: Mapping[str, Any]) -> float:
    return round((
        abs(float(lambdas["home"]) - home_score)
        + abs(float(lambdas["away"]) - away_score)
    ) / 2.0, 6)


def _brier_1x2(result: str, probabilities: Mapping[str, Any]) -> float:
    raw = dict(probabilities.get("p1x2") or {})
    keys = {"HOME": "home", "DRAW": "draw", "AWAY": "away"}
    values = {label: _probability(raw.get(key, 0.0)) for label, key in keys.items()}
    total = sum(values.values())
    if total <= 0:
        raise ValueError("1X2 probabilities have no positive mass")
    values = {key: value / total for key, value in values.items()}
    return round(sum(
        (value - (1.0 if key == result else 0.0)) ** 2
        for key, value in values.items()
    ), 6)


def _brier_binary(actual: bool, probability: Any) -> float:
    parsed = _probability(probability)
    return round((parsed - (1.0 if actual else 0.0)) ** 2, 6)


def _regulation_score(
    db: Session,
    match_id: int,
) -> tuple[int, int] | None:
    observation = db.query(DomesticCupMatchStateObservation).filter(
        DomesticCupMatchStateObservation.match_id == match_id,
        DomesticCupMatchStateObservation.result_period_status != "UNKNOWN",
        DomesticCupMatchStateObservation.regulation_home_score.isnot(None),
        DomesticCupMatchStateObservation.regulation_away_score.isnot(None),
    ).order_by(
        DomesticCupMatchStateObservation.observed_at.desc(),
        DomesticCupMatchStateObservation.id.desc(),
    ).first()
    if observation is None:
        return None
    return (
        int(observation.regulation_home_score),
        int(observation.regulation_away_score),
    )


def settle_match_state_shadow_snapshots(
    db: Session,
    *,
    match_id: int | None = None,
) -> dict[str, int]:
    """Append regulation-only results without mutating frozen snapshots."""
    query = (
        db.query(DomesticCupMatchStateShadowSnapshot, Match)
        .join(Match, Match.id == DomesticCupMatchStateShadowSnapshot.match_id)
        .outerjoin(
            DomesticCupMatchStateShadowResult,
            DomesticCupMatchStateShadowResult.snapshot_id
            == DomesticCupMatchStateShadowSnapshot.id,
        )
        .filter(
            DomesticCupMatchStateShadowResult.id.is_(None),
            DomesticCupMatchStateShadowSnapshot.eligible.is_(True),
            Match.status == "finished",
        )
    )
    if match_id is not None:
        query = query.filter(Match.id == match_id)
    settled = skipped = 0
    for snapshot, match in query.order_by(DomesticCupMatchStateShadowSnapshot.id).all():
        score = _regulation_score(db, int(match.id))
        control_lambda = dict(snapshot.control_lambda_json or {})
        candidate_lambda = dict(snapshot.candidate_lambda_json or {})
        control_probs = dict(snapshot.control_probabilities_json or {})
        candidate_probs = dict(snapshot.candidate_probabilities_json or {})
        if score is None or not all((
            control_lambda, candidate_lambda, control_probs, candidate_probs,
        )):
            skipped += 1
            continue
        home_score, away_score = score
        result = (
            "HOME" if home_score > away_score
            else "AWAY" if away_score > home_score
            else "DRAW"
        )
        try:
            row = DomesticCupMatchStateShadowResult(
                snapshot_id=snapshot.id,
                match_id=match.id,
                regulation_home_score=home_score,
                regulation_away_score=away_score,
                result_1x2=result,
                control_poisson_nll=_poisson_nll(
                    home_score, away_score, control_lambda,
                ),
                candidate_poisson_nll=_poisson_nll(
                    home_score, away_score, candidate_lambda,
                ),
                control_goal_mae=_goal_mae(
                    home_score, away_score, control_lambda,
                ),
                candidate_goal_mae=_goal_mae(
                    home_score, away_score, candidate_lambda,
                ),
                control_brier_1x2=_brier_1x2(result, control_probs),
                candidate_brier_1x2=_brier_1x2(result, candidate_probs),
                control_brier_btts=_brier_binary(
                    home_score > 0 and away_score > 0,
                    (control_probs.get("btts") or {}).get("yes"),
                ),
                candidate_brier_btts=_brier_binary(
                    home_score > 0 and away_score > 0,
                    (candidate_probs.get("btts") or {}).get("yes"),
                ),
                control_brier_over25=_brier_binary(
                    home_score + away_score > 2.5,
                    control_probs.get("over_2_5"),
                ),
                candidate_brier_over25=_brier_binary(
                    home_score + away_score > 2.5,
                    candidate_probs.get("over_2_5"),
                ),
            )
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            skipped += 1
            continue
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            skipped += 1
            continue
        settled += 1
    return {"settled": settled, "skipped": skipped}


__all__ = (
    "persist_match_state_shadow",
    "settle_match_state_shadow_snapshots",
)
