"""Forward-only BTTS entry, close, and settlement evidence.

The module is downstream of selection.  It freezes the exact 1xBet direction
quote visible when a prediction is persisted, then records a matching close and
the final binary outcome.  It never feeds a historical result or close back
into production selection.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.models.database import BttsForwardEvaluation, Match, Prediction
from backend.core.best_bet_surface import bb_surface_debug


BOOKMAKER = "1xBet"
DEFAULT_SELECTOR_ARM = "production_directional_v2"
CLOSE_OPEN_BEFORE = timedelta(minutes=15)
CLOSE_OPEN_AFTER = timedelta(minutes=5)
EVIDENCE_ELIGIBLE = "ELIGIBLE"
EVIDENCE_INELIGIBLE = "INELIGIBLE"


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _selected_btts(result: dict[str, Any]) -> dict[str, Any] | None:
    selected = result.get("btts") or {}
    direction = str(selected.get("prediction") or "")
    if direction not in {"Yes", "No"}:
        return None
    return selected


def _exact_btts_quote(summary: dict[str, Any] | None, direction: str) -> dict[str, Any] | None:
    """Return only an executable quote for the selected Yes/No event."""
    market = (summary or {}).get("btts") or {}
    odds_key = "home_odds" if direction == "Yes" else "away_odds"
    implied_key = "implied_yes" if direction == "Yes" else "implied_no"
    odds = _as_float(market.get(odds_key))
    implied = _as_float(market.get(implied_key))
    if odds is None or odds <= 1.0 or implied is None or not 0.0 < implied < 1.0:
        return None
    return {
        "odds": odds,
        "devig_implied": implied,
        "snapshot_at": _as_datetime(market.get("fetched_at")),
    }


def _model_probability(selected: dict[str, Any]) -> float | None:
    value = _as_float(selected.get("model_pct"))
    if value is None:
        return None
    probability = value / 100.0 if value > 1.0 else value
    return probability if 0.0 <= probability <= 1.0 else None


def _model_edge(selected: dict[str, Any]) -> float | None:
    value = _as_float(selected.get("edge"))
    if value is None:
        return None
    return value / 100.0 if abs(value) > 1.0 else value


def capture_entry_snapshot(
    db: Session,
    *,
    match: Match,
    result: dict[str, Any],
    market_odds: dict[str, Any] | None,
    selector_arm: str = DEFAULT_SELECTOR_ARM,
    captured_at: datetime | None = None,
    entry_metadata: dict[str, Any] | None = None,
) -> BttsForwardEvaluation | None:
    """Freeze one selected BTTS quote per match and selector arm.

    Missing/post-kickoff states are retained as diagnostics.  Only valid,
    pre-kickoff exact quotes enter the forward evidence cohort.
    """
    selected = _selected_btts(result)
    if selected is None:
        return None
    direction = str(selected["prediction"])
    now = (captured_at or datetime.utcnow()).replace(tzinfo=None)
    prediction = (
        db.query(Prediction)
        .filter(Prediction.match_id == match.id, Prediction.prediction_type == "btts")
        .order_by(Prediction.id.desc())
        .first()
    )
    quote = _exact_btts_quote(market_odds, direction)
    snapshot_at = (
        (quote or {}).get("snapshot_at")
        or _as_datetime((market_odds or {}).get("fetched_at"))
        or now
    )
    kickoff_at = _as_datetime(match.match_date)
    if not kickoff_at or snapshot_at >= kickoff_at or now >= kickoff_at:
        status = "EXCLUDED_NOT_PRE_KICKOFF"
    elif quote is None:
        status = "MISSING_EXACT_QUOTE"
    else:
        status = "VALID"
    evidence_status = EVIDENCE_ELIGIBLE if status == "VALID" else EVIDENCE_INELIGIBLE

    query = db.query(BttsForwardEvaluation).filter(
        BttsForwardEvaluation.match_id == match.id,
        BttsForwardEvaluation.selector_arm == selector_arm,
        BttsForwardEvaluation.entry_status == status,
    )
    if status == "VALID":
        query = query.filter(BttsForwardEvaluation.evidence_status == EVIDENCE_ELIGIBLE)
    existing = query.order_by(BttsForwardEvaluation.id).first()
    if existing is not None:
        return existing

    row = BttsForwardEvaluation(
        prediction_id=prediction.id if prediction else None,
        match_id=match.id,
        bookmaker=BOOKMAKER,
        selector_arm=selector_arm,
        evidence_status=evidence_status,
        direction=direction,
        model_probability=_model_probability(selected),
        model_edge=_model_edge(selected),
        confidence=_as_float(selected.get("confidence")),
        is_gated=bool(selected.get("gated")),
        gate_reason=selected.get("gate_reason"),
        entry_odds=quote["odds"] if quote and status == "VALID" else None,
        entry_devig_implied_prob=quote["devig_implied"] if quote and status == "VALID" else None,
        entry_snapshot_at=snapshot_at,
        entry_status=status,
        entry_debug_json={
            "quote_source": "exact_btts_market",
            "captured_at": now.isoformat(),
            "gate_reasons": list(selected.get("gate_reasons") or []),
            **bb_surface_debug(result, "btts"),
            **(entry_metadata or {}),
        },
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        # The database partial unique index is the concurrency boundary.  Two
        # workers may both miss the read-before-insert query; return the winner
        # instead of manufacturing duplicate forward evidence.
        db.rollback()
        canonical = db.query(BttsForwardEvaluation).filter(
            BttsForwardEvaluation.match_id == match.id,
            BttsForwardEvaluation.selector_arm == selector_arm,
            BttsForwardEvaluation.entry_status == "VALID",
            BttsForwardEvaluation.evidence_status == EVIDENCE_ELIGIBLE,
        ).order_by(BttsForwardEvaluation.id).first()
        if canonical is not None:
            return canonical
        raise
    return row


def capture_closing_snapshots(
    db: Session,
    *,
    match: Match,
    closing_odds: dict[str, Any] | None,
    captured_at: datetime | None = None,
) -> dict[str, int]:
    """Attach an exact same-direction close quote inside the close window."""
    now = (captured_at or datetime.utcnow()).replace(tzinfo=None)
    rows = db.query(BttsForwardEvaluation).filter(
        BttsForwardEvaluation.match_id == match.id,
        BttsForwardEvaluation.evidence_status == EVIDENCE_ELIGIBLE,
        BttsForwardEvaluation.entry_status == "VALID",
        BttsForwardEvaluation.closing_status == "PENDING",
    ).all()
    kickoff_at = _as_datetime(match.match_date)
    stats = {"updated": 0, "valid": 0, "retry_pending": 0, "missing_exact_quote": 0, "outside_window": 0}
    for row in rows:
        quote = _exact_btts_quote(closing_odds, row.direction)
        snapshot_at = (
            (quote or {}).get("snapshot_at")
            or _as_datetime((closing_odds or {}).get("fetched_at"))
            or now
        )
        row.closing_snapshot_at = snapshot_at
        row.closing_debug_json = {"quote_source": "exact_btts_market", "captured_at": now.isoformat()}
        if quote is None:
            if kickoff_at and now <= kickoff_at + CLOSE_OPEN_AFTER:
                stats["retry_pending"] += 1
            else:
                row.closing_status = "MISSING_EXACT_QUOTE"
                stats["missing_exact_quote"] += 1
        elif not kickoff_at or not (kickoff_at - CLOSE_OPEN_BEFORE <= snapshot_at <= kickoff_at + CLOSE_OPEN_AFTER):
            row.closing_odds = quote["odds"]
            row.closing_devig_implied_prob = quote["devig_implied"]
            row.closing_status = "EXCLUDED_OUTSIDE_CLOSE_WINDOW"
            stats["outside_window"] += 1
        else:
            row.closing_odds = quote["odds"]
            row.closing_devig_implied_prob = quote["devig_implied"]
            row.closing_status = "VALID"
            row.clv = round(quote["devig_implied"] - (row.entry_devig_implied_prob or 0.0), 4)
            stats["valid"] += 1
        stats["updated"] += 1
    if rows:
        db.commit()
    return stats


def settle_finished_evaluations(db: Session, *, limit: int | None = None) -> dict[str, int]:
    """Settle eligible BTTS evidence from final scores only."""
    query = db.query(BttsForwardEvaluation, Match).join(
        Match, Match.id == BttsForwardEvaluation.match_id
    ).filter(
        BttsForwardEvaluation.evidence_status == EVIDENCE_ELIGIBLE,
        BttsForwardEvaluation.settlement_status == "PENDING",
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
    ).order_by(BttsForwardEvaluation.id)
    if limit:
        query = query.limit(limit)
    settled = 0
    for row, match in query.all():
        actual_yes = int(match.home_score) > 0 and int(match.away_score) > 0
        won = actual_yes if row.direction == "Yes" else not actual_yes
        row.actual_home_score = int(match.home_score)
        row.actual_away_score = int(match.away_score)
        row.settlement_result = "WIN" if won else "LOSS"
        row.profit_units = (float(row.entry_odds) - 1.0) if won and row.entry_odds and row.entry_odds > 1.0 else -1.0
        row.settlement_status = "SETTLED"
        row.settled_at = datetime.utcnow()
        settled += 1
    if settled:
        db.commit()
    # PIT feature settlement is independent of forward betting evidence.  It is
    # intentionally best-effort: a later run can safely settle missed rows.
    try:
        from backend.services.btts_pit_shadow_service import settle_feature_snapshots
        settle_feature_snapshots(db, limit=limit)
    except Exception:
        db.rollback()
    return {"settled": settled}
