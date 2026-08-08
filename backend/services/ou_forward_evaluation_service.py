"""Forward-only exact-line O/U evidence capture and settlement.

This module never feeds market selection.  It records the executable 1xBet
quote selected at prediction time, the matching closing quote, and the final
Asian-total settlement so ROI/CLV can be evaluated without retrospective odds.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from backend.models.database import Match, OuForwardEvaluation, Prediction


BOOKMAKER = "1xBet"
CLOSE_OPEN_BEFORE = timedelta(minutes=15)
CLOSE_OPEN_AFTER = timedelta(minutes=5)
DEFAULT_SELECTOR_ARM = "production_exact_v1"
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


def _exact_totals_quote(summary: dict[str, Any] | None, line: float, direction: str) -> dict[str, Any] | None:
    """Return only an executable quote for this exact selected line/direction."""
    for item in (summary or {}).get("totals_lines") or []:
        item_line = _as_float(item.get("line"))
        if item_line is None or abs(item_line - line) >= 0.01:
            continue
        odds = _as_float(item.get("over" if direction == "Over" else "under"))
        implied = _as_float(item.get("implied_over" if direction == "Over" else "implied_under"))
        if odds is not None and odds > 1.0 and implied is not None and 0.0 < implied < 1.0:
            return {
                "odds": odds,
                "devig_implied": implied,
                "line": item_line,
                "snapshot_at": _as_datetime(item.get("fetched_at")),
            }
    return None


def _exact_model_probability(result: dict[str, Any], line: float, direction: str) -> float | None:
    poisson = result.get("poisson_probs") or {}
    raw = _as_float((poisson.get("ou_table") or {}).get(str(line)))
    if raw is None:
        return None
    probability = raw / 100.0 if raw > 1.0 else raw
    if not 0.0 <= probability <= 1.0:
        return None
    return probability if direction == "Over" else 1.0 - probability


def capture_entry_snapshot(
    db: Session,
    *,
    match: Match,
    result: dict[str, Any],
    market_odds: dict[str, Any] | None,
    selector_arm: str = DEFAULT_SELECTOR_ARM,
    captured_at: datetime | None = None,
) -> OuForwardEvaluation | None:
    """Freeze the selected exact O/U quote at prediction time.

    A row is retained even when the quote is unavailable or post-kickoff.  That
    makes missing evidence visible rather than silently dropping opportunities.
    """
    selected = result.get("over_under") or {}
    direction = str(selected.get("prediction") or "")
    line = _as_float(selected.get("line"))
    if direction not in {"Over", "Under"} or line is None:
        return None
    now = (captured_at or datetime.utcnow()).replace(tzinfo=None)
    prediction = (
        db.query(Prediction)
        .filter(Prediction.match_id == match.id, Prediction.prediction_type == "over_under")
        .order_by(Prediction.id.desc())
        .first()
    )
    quote = _exact_totals_quote(market_odds, line, direction)
    snapshot_at = (quote or {}).get("snapshot_at") or _as_datetime((market_odds or {}).get("fetched_at")) or now
    kickoff_at = _as_datetime(match.match_date)
    status = "VALID"
    debug: dict[str, Any] = {"quote_source": "exact_totals_ladder", "captured_at": now.isoformat()}
    if not kickoff_at or snapshot_at >= kickoff_at or now >= kickoff_at:
        status = "EXCLUDED_NOT_PRE_KICKOFF"
    elif quote is None:
        status = "MISSING_EXACT_QUOTE"
    evidence_status = EVIDENCE_ELIGIBLE if status == "VALID" else EVIDENCE_INELIGIBLE
    # Every state is idempotent. A later transition (e.g. missing → valid) is
    # still recorded because it has a different entry_status, while repeated
    # refreshes cannot manufacture duplicate evidence or diagnostics.
    existing_query = db.query(OuForwardEvaluation).filter(
        OuForwardEvaluation.match_id == match.id,
        OuForwardEvaluation.selector_arm == selector_arm,
        OuForwardEvaluation.entry_status == status,
    )
    if status == "VALID":
        existing_query = existing_query.filter(
            OuForwardEvaluation.evidence_status == EVIDENCE_ELIGIBLE,
        )
    existing = existing_query.order_by(OuForwardEvaluation.id).first()
    if existing is not None:
        return existing
    row = OuForwardEvaluation(
        prediction_id=prediction.id if prediction else None,
        match_id=match.id,
        bookmaker=BOOKMAKER,
        selector_arm=selector_arm,
        evidence_status=evidence_status,
        direction=direction,
        line=line,
        model_probability=_exact_model_probability(result, line, direction),
        model_edge=_as_float(selected.get("edge")),
        confidence=_as_float(selected.get("confidence")),
        is_gated=bool(selected.get("gated")),
        entry_odds=quote["odds"] if quote and status == "VALID" else None,
        entry_devig_implied_prob=quote["devig_implied"] if quote and status == "VALID" else None,
        entry_snapshot_at=snapshot_at,
        entry_status=status,
        entry_debug_json=debug,
    )
    db.add(row)
    db.commit()
    return row


def capture_closing_snapshots(
    db: Session,
    *,
    match: Match,
    closing_odds: dict[str, Any] | None,
    captured_at: datetime | None = None,
) -> dict[str, int]:
    """Attach only matching exact-line closing quotes to pending forward rows."""
    now = (captured_at or datetime.utcnow()).replace(tzinfo=None)
    rows = db.query(OuForwardEvaluation).filter(
        OuForwardEvaluation.match_id == match.id,
        OuForwardEvaluation.evidence_status == EVIDENCE_ELIGIBLE,
        OuForwardEvaluation.entry_status == "VALID",
        OuForwardEvaluation.closing_status == "PENDING",
    ).all()
    kickoff_at = _as_datetime(match.match_date)
    stats = {
        "updated": 0,
        "valid": 0,
        "retry_pending": 0,
        "missing_exact_quote": 0,
        "outside_window": 0,
    }
    for row in rows:
        quote = _exact_totals_quote(closing_odds, float(row.line), row.direction)
        snapshot_at = quote.get("snapshot_at") if quote else None
        snapshot_at = snapshot_at or _as_datetime((closing_odds or {}).get("fetched_at")) or now
        row.closing_snapshot_at = snapshot_at
        row.closing_debug_json = {"quote_source": "exact_totals_ladder", "captured_at": now.isoformat()}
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
            stats["valid"] += 1
        stats["updated"] += 1
    if rows:
        db.commit()
    return stats


def _asian_total_result(total: int, line: float, direction: str) -> tuple[str, float]:
    """Asian O/U settlement and 1u profit multiplier before odds."""
    def _single(value: float) -> float:
        signed = total - value if direction == "Over" else value - total
        return 1.0 if signed > 0 else -1.0 if signed < 0 else 0.0

    quarter = abs(round(line * 4) % 2) == 1
    result = (_single(line - 0.25) + _single(line + 0.25)) / 2 if quarter else _single(line)
    return {
        1.0: ("WIN", 1.0), 0.5: ("HALF_WIN", 0.5), 0.0: ("PUSH", 0.0),
        -0.5: ("HALF_LOSS", -0.5), -1.0: ("LOSS", -1.0),
    }[result]


def settle_finished_evaluations(db: Session, *, limit: int | None = None) -> dict[str, int]:
    """Settle finished exact-line rows; no odds retrieval and no selector writes."""
    query = db.query(OuForwardEvaluation, Match).join(Match, Match.id == OuForwardEvaluation.match_id).filter(
        OuForwardEvaluation.evidence_status == EVIDENCE_ELIGIBLE,
        OuForwardEvaluation.settlement_status == "PENDING",
        Match.status == "finished", Match.home_score.isnot(None), Match.away_score.isnot(None),
    ).order_by(OuForwardEvaluation.id)
    if limit:
        query = query.limit(limit)
    settled = 0
    for row, match in query.all():
        result, multiplier = _asian_total_result(int(match.home_score) + int(match.away_score), float(row.line), row.direction)
        row.actual_home_score = int(match.home_score)
        row.actual_away_score = int(match.away_score)
        row.settlement_result = result
        row.profit_units = (
            (float(row.entry_odds) - 1.0) * multiplier if multiplier > 0 else multiplier
        ) if row.entry_odds and row.entry_odds > 1.0 else None
        row.settlement_status = "SETTLED"
        row.settled_at = datetime.utcnow()
        settled += 1
    if settled:
        db.commit()
    return {"settled": settled}
