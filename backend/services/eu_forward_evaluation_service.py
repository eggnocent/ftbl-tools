"""Forward-only exact-contract evidence for European Handicap.

EU selections are evaluated only through an exact quoted equivalent: Double
Chance for +1, 1X2 for legacy 0, and an AH half-line for -1/-2.  Interpolated
anchors remain visible in production reasoning but never enter this evidence
cohort, ROI, or CLV.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from backend.core.eu_anchor import eu_level_from_line
from backend.core.best_bet_surface import bb_surface_debug
from backend.core.eu_quote import resolve_eu_quote
from backend.models.database import EuForwardEvaluation, Match, Prediction


BOOKMAKER = "1xBet"
DEFAULT_SELECTOR_ARM = "production_exact_equivalent_v1"
CLOSE_OPEN_BEFORE = timedelta(minutes=15)
CLOSE_OPEN_AFTER = timedelta(minutes=5)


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


def _selected(result: dict[str, Any]) -> tuple[dict[str, Any], str, float, int] | None:
    selected = result.get("eu_handicap") or {}
    side = str(selected.get("side") or "")
    line = _as_float(selected.get("line"))
    level = eu_level_from_line(line) if line is not None else None
    if side not in {"Home", "Away"} or line is None or level is None:
        return None
    return selected, side, line, level


def _contract(level: int, quote_source: str) -> tuple[str, float | None]:
    if level == -1:
        return "double_chance", 1.0
    if level == 0:
        return "1x2", 0.0
    return "asian_handicap", -(level + 0.5)


def _model_probability(selected: dict[str, Any]) -> float | None:
    value = _as_float(selected.get("model_pct"))
    if value is None:
        return None
    value = value / 100.0 if value > 1.0 else value
    return value if 0.0 <= value <= 1.0 else None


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
) -> EuForwardEvaluation | None:
    """Freeze one pre-kickoff EU selection and its exact equivalent quote."""
    parsed = _selected(result)
    if parsed is None:
        return None
    selected, side, line, level = parsed
    now = (captured_at or datetime.utcnow()).replace(tzinfo=None)
    quote = resolve_eu_quote(side, level, market_odds)
    snapshot_at = _as_datetime((market_odds or {}).get("fetched_at")) or now
    kickoff_at = _as_datetime(match.match_date)
    if not kickoff_at or snapshot_at >= kickoff_at or now >= kickoff_at:
        status = "EXCLUDED_NOT_PRE_KICKOFF"
    elif not quote["executable"]:
        status = str(quote["status"])
    else:
        status = "VALID"
    evidence_status = "ELIGIBLE" if status == "VALID" else "INELIGIBLE"

    query = db.query(EuForwardEvaluation).filter(
        EuForwardEvaluation.match_id == match.id,
        EuForwardEvaluation.selector_arm == selector_arm,
        EuForwardEvaluation.entry_status == status,
    )
    if status == "VALID":
        query = query.filter(EuForwardEvaluation.evidence_status == "ELIGIBLE")
    existing = query.order_by(EuForwardEvaluation.id).first()
    if existing is not None:
        return existing

    prediction = (
        db.query(Prediction)
        .filter(Prediction.match_id == match.id, Prediction.prediction_type == "eu_handicap")
        .order_by(Prediction.id.desc())
        .first()
    )
    contract_market, contract_line = _contract(level, str(quote["source"]))
    row = EuForwardEvaluation(
        prediction_id=prediction.id if prediction else None,
        match_id=match.id,
        bookmaker=BOOKMAKER,
        selector_arm=selector_arm,
        evidence_status=evidence_status,
        side=side,
        line=line,
        contract_market=contract_market,
        contract_line=contract_line,
        model_probability=_model_probability(selected),
        model_edge=_model_edge(selected),
        confidence=_as_float(selected.get("confidence")),
        is_gated=bool(selected.get("gated")),
        gate_reason=selected.get("gate_reason"),
        entry_odds=float(quote["raw_odds"]) if status == "VALID" else None,
        entry_devig_implied_prob=float(quote["implied_prob"]) if status == "VALID" else None,
        entry_snapshot_at=snapshot_at,
        entry_status=status,
        entry_debug_json={
            "quote_source": quote["source"],
            "quote_status": quote["status"],
            "analysis_implied_prob": quote.get("analysis_implied_prob"),
            "captured_at": now.isoformat(),
            **bb_surface_debug(result, "eu_handicap"),
        },
    )
    db.add(row)
    db.commit()
    return row


def capture_closing_snapshot(
    db: Session,
    *,
    match: Match,
    closing_odds: dict[str, Any] | None,
    captured_at: datetime | None = None,
) -> dict[str, int]:
    """Attach same-contract closing quotes within the standard close window."""
    now = (captured_at or datetime.utcnow()).replace(tzinfo=None)
    rows = db.query(EuForwardEvaluation).filter(
        EuForwardEvaluation.match_id == match.id,
        EuForwardEvaluation.evidence_status == "ELIGIBLE",
        EuForwardEvaluation.entry_status == "VALID",
        EuForwardEvaluation.closing_status == "PENDING",
    ).all()
    kickoff_at = _as_datetime(match.match_date)
    stats = {"updated": 0, "valid": 0, "retry_pending": 0, "missing_exact_quote": 0, "outside_window": 0}
    for row in rows:
        level = eu_level_from_line(float(row.line))
        quote = resolve_eu_quote(row.side, level, closing_odds) if level is not None else None
        snapshot_at = _as_datetime((closing_odds or {}).get("fetched_at")) or now
        row.closing_snapshot_at = snapshot_at
        row.closing_debug_json = {
            "quote_source": quote["source"] if quote else "missing",
            "quote_status": quote["status"] if quote else "INVALID_LINE",
            "captured_at": now.isoformat(),
        }
        if quote is None or not quote["executable"]:
            if kickoff_at and now <= kickoff_at + CLOSE_OPEN_AFTER:
                stats["retry_pending"] += 1
            else:
                row.closing_status = "MISSING_EXACT_QUOTE"
                stats["missing_exact_quote"] += 1
        elif not kickoff_at or not (kickoff_at - CLOSE_OPEN_BEFORE <= snapshot_at <= kickoff_at + CLOSE_OPEN_AFTER):
            row.closing_odds = float(quote["raw_odds"])
            row.closing_devig_implied_prob = float(quote["implied_prob"])
            row.closing_status = "EXCLUDED_OUTSIDE_CLOSE_WINDOW"
            stats["outside_window"] += 1
        else:
            row.closing_odds = float(quote["raw_odds"])
            row.closing_devig_implied_prob = float(quote["implied_prob"])
            row.closing_status = "VALID"
            row.clv = round(row.closing_devig_implied_prob - (row.entry_devig_implied_prob or 0.0), 4)
            stats["valid"] += 1
        stats["updated"] += 1
    if rows:
        db.commit()
    return stats


def settle_finished_evaluations(db: Session, *, limit: int | None = None) -> dict[str, int]:
    """Settle eligible EU entries: a draw after handicap is a loss."""
    query = db.query(EuForwardEvaluation, Match).join(
        Match, Match.id == EuForwardEvaluation.match_id
    ).filter(
        EuForwardEvaluation.evidence_status == "ELIGIBLE",
        EuForwardEvaluation.settlement_status == "PENDING",
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
    ).order_by(EuForwardEvaluation.id)
    if limit:
        query = query.limit(limit)
    settled = 0
    for row, match in query.all():
        home, away = int(match.home_score), int(match.away_score)
        adjusted = (home + float(row.line) - away) if row.side == "Home" else (away + float(row.line) - home)
        won = adjusted > 0.0
        row.actual_home_score = home
        row.actual_away_score = away
        row.settlement_result = "WIN" if won else "LOSS"
        row.profit_units = (float(row.entry_odds) - 1.0) if won and row.entry_odds and row.entry_odds > 1.0 else -1.0
        row.settlement_status = "SETTLED"
        row.settled_at = datetime.utcnow()
        settled += 1
    if settled:
        db.commit()
    return {"settled": settled}
