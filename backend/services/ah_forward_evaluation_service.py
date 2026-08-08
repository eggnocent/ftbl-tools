"""Forward-only exact-line Asian Handicap evidence and settlement.

The service is deliberately downstream of production selection.  It records
what was selected and what quote was available at that moment; it never
recomputes or changes ``Prediction`` or ``Match.best_bet``.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from backend.core.ah_settlement import settle_ah
from backend.core.ah_quote import resolve_ah_quote
from backend.models.database import AhForwardEvaluation, Match, Prediction


BOOKMAKER = "1xBet"
CLOSE_OPEN_BEFORE = timedelta(minutes=15)
CLOSE_OPEN_AFTER = timedelta(minutes=5)
_REASONING = re.compile(
    r"side=(Home|Away)\s+line=([+-]?\d+(?:\.\d+)?)\s+"
    r"model=([+-]?\d+(?:\.\d+)?)%.*?edge=([+-]?\d+(?:\.\d+)?)%"
)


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


def _normalise_selection(selected: dict[str, Any] | None) -> dict[str, Any] | None:
    selected = selected or {}
    side = str(selected.get("side") or "")
    line = _as_float(selected.get("line"))
    if side not in {"Home", "Away"} or line is None:
        return None
    return {**selected, "side": side, "line": line}


def _selected_ah(result: dict[str, Any]) -> dict[str, Any] | None:
    return _normalise_selection(result.get("asian_handicap") or {})


def _exact_ah_quote(summary: dict[str, Any] | None, side: str, line: float) -> dict[str, float] | None:
    """Return an executable quote only for the exact selected line."""
    quote = resolve_ah_quote(
        side,
        line,
        (summary or {}).get("spreads"),
        (summary or {}).get("spreads_lines"),
    )
    if not quote["executable"]:
        return None
    return {
        "odds": float(quote["raw_odds"]),
        "devig_implied": float(quote["implied_prob"]),
        "line": float(quote["line"]),
    }


def _model_probability(selected: dict[str, Any]) -> float | None:
    value = _as_float(selected.get("model_probability"))
    if value is None:
        value = _as_float(selected.get("model_pct"))
        if value is not None:
            value /= 100.0
    if value is None:
        match = _REASONING.search(str(selected.get("reasoning") or ""))
        if match:
            value = float(match.group(3)) / 100.0
    return value if value is not None and 0.0 <= value <= 1.0 else None


def _model_edge(selected: dict[str, Any]) -> float | None:
    value = _as_float(selected.get("edge"))
    if value is not None:
        return value / 100.0 if abs(value) > 1.0 else value
    match = _REASONING.search(str(selected.get("reasoning") or ""))
    return float(match.group(4)) / 100.0 if match else None


def capture_entry_snapshot(
    db: Session,
    *,
    match: Match,
    result: dict[str, Any],
    market_odds: dict[str, Any] | None,
    selection: dict[str, Any] | None = None,
    selector_arm: str = "legacy_production",
    captured_at: datetime | None = None,
) -> AhForwardEvaluation | None:
    """Freeze the selected AH line and exact quote, including missing evidence."""
    selected = _normalise_selection(selection) if selection is not None else _selected_ah(result)
    if selected is None:
        return None

    now = (captured_at or datetime.utcnow()).replace(tzinfo=None)
    prediction = (
        db.query(Prediction)
        .filter(Prediction.match_id == match.id, Prediction.prediction_type == "asian_handicap")
        .order_by(Prediction.id.desc())
        .first()
    )
    snapshot_at = _as_datetime((market_odds or {}).get("fetched_at")) or now
    kickoff_at = _as_datetime(match.match_date)
    quote = _exact_ah_quote(market_odds, selected["side"], selected["line"])

    if not kickoff_at or snapshot_at >= kickoff_at or now >= kickoff_at:
        status = "EXCLUDED_NOT_PRE_KICKOFF"
    elif quote is None:
        status = "MISSING_EXACT_QUOTE"
    else:
        status = "VALID"

    # A forward performance sample is a match-level decision, not a count of
    # prediction refreshes.  Freeze the first executable contract per arm.
    # Missing/post-kickoff diagnostics remain observable, but each status is
    # retained at most once until an executable entry can be frozen.
    existing = (
        db.query(AhForwardEvaluation)
        .filter(
            AhForwardEvaluation.match_id == match.id,
            AhForwardEvaluation.selector_arm == selector_arm,
            AhForwardEvaluation.entry_status == ("VALID" if status == "VALID" else status),
        )
        .order_by(AhForwardEvaluation.id)
        .first()
    )
    if existing is not None:
        return existing

    row = AhForwardEvaluation(
        prediction_id=prediction.id if prediction else None,
        match_id=match.id,
        bookmaker=BOOKMAKER,
        selector_arm=selector_arm,
        side=selected["side"],
        line=selected["line"],
        home_perspective_line=(selected["line"] if selected["side"] == "Home" else -selected["line"]),
        model_probability=_model_probability(selected),
        model_edge=_model_edge(selected),
        confidence=_as_float(selected.get("confidence")),
        is_gated=bool(selected.get("gated")),
        entry_odds=quote["odds"] if quote and status == "VALID" else None,
        entry_devig_implied_prob=quote["devig_implied"] if quote and status == "VALID" else None,
        entry_snapshot_at=snapshot_at,
        entry_status=status,
        entry_debug_json={
            "quote_source": "exact_spreads_ladder",
            "captured_at": now.isoformat(),
            "selected_line": selected["line"],
            "home_perspective_line": (selected["line"] if selected["side"] == "Home" else -selected["line"]),
        },
    )
    db.add(row)
    db.commit()
    return row


def capture_target_matched_shadow_snapshot(
    db: Session,
    *,
    match: Match,
    result: dict[str, Any],
    market_odds: dict[str, Any] | None,
    captured_at: datetime | None = None,
) -> AhForwardEvaluation | None:
    """Freeze the nearest executable exact-line alternative for later cutover.

    The production target remains the input; this helper never changes the
    result, Prediction, or Match.best_bet.  If no exact alternative exists, it
    deliberately records the target as missing evidence so coverage loss is
    measurable rather than silently dropped.
    """
    target = _selected_ah(result)
    if target is None:
        return None
    margin_distribution = ((result.get("poisson_probs") or {}).get("margin_distribution") or {})
    if margin_distribution:
        from backend.core.prediction.ah_shadow_selector import select_target_matched_shadow_ah

        selector = select_target_matched_shadow_ah(
            {
                "engine": "production_ensemble_margin_distribution",
                "margin_distribution": margin_distribution,
            },
            market_odds,
            target=target,
        )
        candidate = selector.get("best_candidate")
    else:
        selector = {"selector": "ah_target_matched_exact_selector_v1", "reason": "MARGIN_DISTRIBUTION_MISSING"}
        candidate = None

    selection = target
    if candidate is not None:
        selection = {
            "side": candidate["side"],
            "line": candidate["line"],
            "model_probability": candidate["model_probability"],
            "edge": candidate["edge"],
            "confidence": target.get("confidence"),
            "gated": False,
        }
    row = capture_entry_snapshot(
        db,
        match=match,
        result=result,
        market_odds=market_odds,
        selection=selection,
        selector_arm="exact_shadow",
        captured_at=captured_at,
    )
    if row is not None:
        row.entry_debug_json = {
            **(row.entry_debug_json or {}),
            "shadow_selector": selector.get("selector"),
            "shadow_target": {"side": target["side"], "line": target["line"]},
            "shadow_candidate_found": candidate is not None,
        }
        db.commit()
    return row


def capture_closing_snapshot(
    db: Session,
    *,
    match: Match,
    closing_odds: dict[str, Any] | None,
    captured_at: datetime | None = None,
) -> dict[str, int]:
    """Attach exact-line close quotes to pending valid AH evidence rows."""
    now = (captured_at or datetime.utcnow()).replace(tzinfo=None)
    rows = db.query(AhForwardEvaluation).filter(
        AhForwardEvaluation.match_id == match.id,
        AhForwardEvaluation.entry_status == "VALID",
        AhForwardEvaluation.closing_status == "PENDING",
    ).all()
    kickoff_at = _as_datetime(match.match_date)
    stats = {"updated": 0, "valid": 0, "missing_exact_quote": 0, "outside_window": 0}
    for row in rows:
        quote = _exact_ah_quote(closing_odds, row.side, float(row.line))
        snapshot_at = _as_datetime((closing_odds or {}).get("fetched_at")) or now
        row.closing_snapshot_at = snapshot_at
        row.closing_debug_json = {"quote_source": "exact_spreads_ladder", "captured_at": now.isoformat()}
        if quote is None:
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
            row.clv = round(row.closing_devig_implied_prob - (row.entry_devig_implied_prob or 0.0), 4)
            stats["valid"] += 1
        stats["updated"] += 1
    if rows:
        db.commit()
    return stats


def _profit_units(entry_odds: float | None, outcome: str) -> float | None:
    if outcome == "push":
        return 0.0
    if outcome == "half_loss":
        return -0.5
    if outcome == "loss":
        return -1.0
    if entry_odds is None or entry_odds <= 1.0:
        return None
    if outcome == "win":
        return entry_odds - 1.0
    if outcome == "half_win":
        return 0.5 * (entry_odds - 1.0)
    return None


def settle_finished_evaluations(db: Session, *, limit: int | None = None) -> dict[str, int]:
    """Settle finished AH evidence rows from final scores only."""
    query = db.query(AhForwardEvaluation, Match).join(
        Match, Match.id == AhForwardEvaluation.match_id
    ).filter(
        AhForwardEvaluation.settlement_status == "PENDING",
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
    ).order_by(AhForwardEvaluation.id)
    if limit:
        query = query.limit(limit)
    settled = 0
    for row, match in query.all():
        outcome = settle_ah(row.side, row.line, int(match.home_score), int(match.away_score))
        if outcome is None:
            row.settlement_status = "VOID"
            continue
        row.actual_home_score = int(match.home_score)
        row.actual_away_score = int(match.away_score)
        row.settlement_result = outcome.outcome
        row.profit_units = _profit_units(row.entry_odds, outcome.outcome)
        row.settlement_status = "SETTLED"
        row.settled_at = datetime.utcnow()
        settled += 1
    if settled:
        db.commit()
    return {"settled": settled}
