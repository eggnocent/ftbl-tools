"""Immutable PIT feature capture and lifecycle for the BTTS shadow model.

This service is intentionally downstream of production selection.  It never
changes a production BTTS decision: it freezes non-market inputs, fits one
forward-only artifact after a bootstrap cohort, then writes a comparable shadow
entry only for matches that were not part of that fit.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from backend.core.prediction.btts_shadow_probability import (
    ARM,
    FEATURE_VERSION,
    FIT_DATA_CONTRACT,
    fit_shadow_coefficients,
    predict_shadow_btts,
    validate_frozen_features,
)
from backend.models.database import (
    BttsPitFeatureSnapshot,
    BttsShadowModelArtifact,
    Match,
)


BOOTSTRAP_SETTLED = 100


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _as_probability(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    if number > 1.0:
        number /= 100.0
    return number if 0.0 < number < 1.0 else None


def _as_nonnegative(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0.0 else None


def _feature_payload(
    *,
    match: Match,
    poisson_data: dict[str, Any] | None,
    captured_at: datetime,
) -> dict[str, Any]:
    data = poisson_data or {}
    pressures = data.get("gap_btts_pressures") or {}
    return {
        "feature_version": FEATURE_VERSION,
        "source_contract": FIT_DATA_CONTRACT,
        "snapshot_at": captured_at.isoformat(),
        "kickoff_at": _as_datetime(match.match_date).isoformat() if _as_datetime(match.match_date) else None,
        "poisson_yes": _as_probability((data.get("p_btts") or {}).get("yes")),
        "home_pressure": _as_nonnegative(pressures.get("home_pressure")),
        "away_pressure": _as_nonnegative(pressures.get("away_pressure")),
    }


def _research_payload(*, poisson_data: dict[str, Any] | None) -> dict[str, Any]:
    """Freeze non-feature BTTS provenance outside the fitted PIT contract."""
    data = poisson_data or {}
    production = data.get("p_btts_production") or {}
    ownership = data.get("btts_xga_ownership") or {}
    return {
        # PIT-only provenance.  These are frozen in debug_json below rather
        # than becoming inputs to the existing shadow feature fit.  A residual
        # xGA model must earn a new explicit feature contract before it can use
        # them, and may never retroactively mutate this snapshot.
        "prediction_id": data.get("prediction_id"),
        "prediction_as_of": data.get("prediction_as_of"),
        "lambda_home": _as_nonnegative(data.get("lambda_home")),
        "lambda_away": _as_nonnegative(data.get("lambda_away")),
        "p_btts_score_matrix": data.get("p_btts_score_matrix"),
        "p_btts_production": production,
        "home_xga": _as_nonnegative(ownership.get("xga_home")),
        "away_xga": _as_nonnegative(ownership.get("xga_away")),
        "xga_lineage": ownership,
        "legacy_xga_counterfactual": {
            "signal_probability": ownership.get("legacy_xga_signal_probability"),
            "blend_triggered": ownership.get("legacy_xga_blend_triggered"),
            "blend_probability": ownership.get("legacy_xga_blend_probability"),
            "delta_pp": ownership.get("legacy_xga_delta_pp"),
            "production_effect": ownership.get("production_effect"),
        },
        # The result is intentionally unknown at entry.  Settlement is
        # appended only by ``settle_feature_snapshots``.
        "match_outcome": None,
        "policy_version": data.get("btts_probability_policy_version"),
    }


def capture_feature_snapshot(
    db: Session,
    *,
    match: Match,
    poisson_data: dict[str, Any] | None,
    captured_at: datetime | None = None,
) -> BttsPitFeatureSnapshot:
    """Freeze exactly one non-market feature payload for a match.

    A first invalid capture remains diagnostic rather than being silently
    replaced.  This prevents a later refresh from rewriting what was actually
    available at prediction time.
    """
    existing = db.query(BttsPitFeatureSnapshot).filter(
        BttsPitFeatureSnapshot.match_id == match.id
    ).first()
    if existing is not None:
        return existing

    now = (captured_at or datetime.utcnow()).replace(tzinfo=None)
    payload = _feature_payload(match=match, poisson_data=poisson_data, captured_at=now)
    research = _research_payload(poisson_data=poisson_data)
    valid, reason = validate_frozen_features(payload)
    canonical = json.dumps(
        {"features": payload, "research": research}, sort_keys=True, separators=(",", ":")
    )
    row = BttsPitFeatureSnapshot(
        match_id=match.id,
        snapshot_at=now,
        kickoff_at=_as_datetime(match.match_date),
        feature_version=FEATURE_VERSION,
        source_contract=FIT_DATA_CONTRACT,
        status="VALID" if valid else "INVALID",
        poisson_yes=payload["poisson_yes"],
        home_pressure=payload["home_pressure"],
        away_pressure=payload["away_pressure"],
        payload_hash=hashlib.sha256(canonical.encode()).hexdigest(),
        debug_json={"validation": reason, "frozen_payload": payload, "frozen_research": research},
    )
    db.add(row)
    db.commit()
    return row


def settle_feature_snapshots(db: Session, *, limit: int | None = None) -> dict[str, int]:
    """Append final BTTS outcome without changing any frozen feature value."""
    query = db.query(BttsPitFeatureSnapshot, Match).join(
        Match, Match.id == BttsPitFeatureSnapshot.match_id
    ).filter(
        BttsPitFeatureSnapshot.status == "VALID",
        BttsPitFeatureSnapshot.settlement_status == "PENDING",
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
    ).order_by(BttsPitFeatureSnapshot.id)
    if limit:
        query = query.limit(limit)
    settled = 0
    for snapshot, match in query.all():
        snapshot.outcome_yes = int(match.home_score) > 0 and int(match.away_score) > 0
        snapshot.settlement_status = "SETTLED"
        snapshot.settled_at = datetime.utcnow()
        settled += 1
    if settled:
        db.commit()
    return {"settled": settled}


def _snapshot_features(snapshot: BttsPitFeatureSnapshot) -> dict[str, Any]:
    return {
        "feature_version": snapshot.feature_version,
        "source_contract": snapshot.source_contract,
        "snapshot_at": snapshot.snapshot_at.isoformat() if snapshot.snapshot_at else None,
        "kickoff_at": snapshot.kickoff_at.isoformat() if snapshot.kickoff_at else None,
        "poisson_yes": snapshot.poisson_yes,
        "home_pressure": snapshot.home_pressure,
        "away_pressure": snapshot.away_pressure,
    }


def fit_bootstrap_artifact(db: Session) -> BttsShadowModelArtifact | None:
    """Fit once from the first 100 chronologically settled PIT snapshots."""
    existing = db.query(BttsShadowModelArtifact).filter(
        BttsShadowModelArtifact.arm == ARM
    ).first()
    if existing is not None:
        return existing
    snapshots = db.query(BttsPitFeatureSnapshot).filter(
        BttsPitFeatureSnapshot.status == "VALID",
        BttsPitFeatureSnapshot.settlement_status == "SETTLED",
        BttsPitFeatureSnapshot.feature_version == FEATURE_VERSION,
        BttsPitFeatureSnapshot.source_contract == FIT_DATA_CONTRACT,
    ).order_by(BttsPitFeatureSnapshot.snapshot_at, BttsPitFeatureSnapshot.id).limit(BOOTSTRAP_SETTLED).all()
    if len(snapshots) < BOOTSTRAP_SETTLED:
        return None

    rows = [{"features": _snapshot_features(row), "outcome_yes": int(bool(row.outcome_yes))} for row in snapshots]
    fitted = fit_shadow_coefficients(rows)
    if fitted.get("status") != "FITTED_SHADOW_ONLY" or not fitted.get("optimisation_success"):
        return None
    digest = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    artifact = BttsShadowModelArtifact(
        arm=ARM,
        feature_version=FEATURE_VERSION,
        source_contract=FIT_DATA_CONTRACT,
        status="FROZEN",
        n_training_samples=len(snapshots),
        training_snapshot_first_id=snapshots[0].id,
        training_snapshot_last_id=snapshots[-1].id,
        training_cutoff_at=snapshots[-1].snapshot_at,
        training_hash=digest,
        coefficients_json=fitted,
    )
    db.add(artifact)
    db.commit()
    return artifact


def capture_shadow_entry_snapshot(
    db: Session,
    *,
    match: Match,
    production_result: dict[str, Any],
    market_odds: dict[str, Any] | None,
    captured_at: datetime | None = None,
):
    """Write a target-matched shadow quote only after bootstrap is frozen."""
    artifact = fit_bootstrap_artifact(db)
    if artifact is None:
        return None
    snapshot = db.query(BttsPitFeatureSnapshot).filter(
        BttsPitFeatureSnapshot.match_id == match.id,
        BttsPitFeatureSnapshot.status == "VALID",
        BttsPitFeatureSnapshot.id > artifact.training_snapshot_last_id,
        BttsPitFeatureSnapshot.snapshot_at > artifact.training_cutoff_at,
    ).first()
    if snapshot is None:
        return None
    prediction = predict_shadow_btts(_snapshot_features(snapshot), artifact.coefficients_json)
    if prediction.get("status") != "SHADOW_ONLY":
        return None

    probability_yes = float(prediction["probability_yes"])
    direction = "Yes" if probability_yes >= 0.5 else "No"
    selected_probability = probability_yes if direction == "Yes" else 1.0 - probability_yes
    production = production_result.get("btts") or {}
    shadow_result = {
        "btts": {
            "prediction": direction,
            "model_pct": round(selected_probability * 100.0, 4),
            "confidence": 0.52 if production.get("gated") else round(selected_probability, 6),
            "edge": None,
            "gated": bool(production.get("gated")),
            "gate_reason": production.get("gate_reason"),
            "gate_reasons": list(production.get("gate_reasons") or []),
        }
    }
    from backend.services.btts_forward_evaluation_service import capture_entry_snapshot

    return capture_entry_snapshot(
        db,
        match=match,
        result=shadow_result,
        market_odds=market_odds,
        selector_arm=ARM,
        captured_at=captured_at,
        entry_metadata={
            "shadow_model_artifact_id": artifact.id,
            "training_snapshot_last_id": artifact.training_snapshot_last_id,
            "feature_snapshot_id": snapshot.id,
            "feature_hash": snapshot.payload_hash,
        },
    )
