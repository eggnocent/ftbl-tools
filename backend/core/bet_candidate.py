"""Canonical, settlement-aware AH/O-U candidates for LLM shadow assessment.

The LLM receives an immutable *evaluation* of one executable quote.  It never
prices, settles, or selects that quote.  All economics in this module are
derived from the same five-state Asian settlement contract used by the robust
Best Bet engine.

Probability convention: every probability in this module is a fraction in
``[0, 1]``.  There is deliberately no generic ``python_probability`` field:
``P(full win)`` and a push-adjusted cover rate have different meanings on
integer and quarter lines.  Consumers must use ``settlement_probabilities``
or the canonical expected return instead.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from math import isfinite
from typing import Any

from backend.core.ah_settlement import HALF_LOSS, HALF_WIN, LOSS, PUSH, WIN, settle_ah
from backend.core.prediction.ah_margin_surface import settlement_probabilities as ah_settlement_probabilities

VALID_MARKETS = {"asian_handicap", "over_under"}
VALID_ASSESSMENTS = {"support", "oppose", "neutral", "unavailable"}
SETTLEMENT_OUTCOMES = (WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS)
_ECONOMIC_RESULT_FIELDS = (
    "1x2", "asian_handicap", "over_under", "btts", "eu_handicap", "double_chance", "best_bet",
)
_PAYOFFS = {
    WIN: lambda odds: odds - 1.0,
    HALF_WIN: lambda odds: 0.5 * (odds - 1.0),
    PUSH: lambda _odds: 0.0,
    HALF_LOSS: lambda _odds: -0.5,
    LOSS: lambda _odds: -1.0,
}


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()


def market_economic_fingerprint(result: dict[str, Any]) -> str:
    """Hash all decision/economic output that Case 2 is forbidden to mutate."""
    return _hash({field: result.get(field) for field in _ECONOMIC_RESULT_FIELDS})


def _normalise_distribution(raw: dict[Any, Any]) -> dict[int, float]:
    """Validate a model distribution without accepting percentage units.

    The ensemble currently emits rounded probabilities, so a tiny rounding
    residual is normalised.  Values such as ``54`` are rejected rather than
    silently interpreted as 54%, preventing a catastrophic fair-price error.
    """
    values: dict[int, float] = {}
    for key, value in (raw or {}).items():
        try:
            bucket, probability = int(key), float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("INVALID_SETTLEMENT_DISTRIBUTION") from exc
        if not isfinite(probability) or probability < 0.0 or probability > 1.0:
            raise ValueError("INVALID_PROBABILITY_UNIT")
        values[bucket] = values.get(bucket, 0.0) + probability
    total = sum(values.values())
    if total <= 0.0 or not isfinite(total):
        raise ValueError("INVALID_SETTLEMENT_DISTRIBUTION")
    return {bucket: probability / total for bucket, probability in values.items()}


def ou_settlement_probabilities(
    total_distribution: dict[Any, Any], direction: str, line: float
) -> dict[str, float]:
    """Return the five-state Asian-total settlement distribution.

    Quarter totals are exactly a 50/50 split between their adjacent half-lines;
    this mirrors ``best_bet_economics_service._asian_total_contract``.
    """
    if direction not in {"Over", "Under"}:
        raise ValueError("INVALID_OU_DIRECTION")
    values = _normalise_distribution(total_distribution)
    result = {outcome: 0.0 for outcome in SETTLEMENT_OUTCOMES}

    def leg(total: int, value: float) -> float:
        delta = total - value if direction == "Over" else value - total
        return 1.0 if delta > 0.0 else (-1.0 if delta < 0.0 else 0.0)

    quarter = abs(round(float(line) * 4) % 2) == 1
    for total, probability in values.items():
        outcome = (
            (leg(total, float(line) - 0.25) + leg(total, float(line) + 0.25)) / 2.0
            if quarter else leg(total, float(line))
        )
        state = {1.0: WIN, 0.5: HALF_WIN, 0.0: PUSH, -0.5: HALF_LOSS, -1.0: LOSS}.get(outcome)
        if state is None:
            raise ValueError("INVALID_SETTLEMENT_STATE")
        result[state] += probability
    return _validated_states(result, rounded=False)


def _validated_states(raw: dict[str, Any], *, rounded: bool = True) -> dict[str, float]:
    states: dict[str, float] = {}
    for outcome in SETTLEMENT_OUTCOMES:
        try:
            probability = float(raw.get(outcome, 0.0))
        except (TypeError, ValueError) as exc:
            raise ValueError("INVALID_SETTLEMENT_PROBABILITIES") from exc
        if not isfinite(probability) or not 0.0 <= probability <= 1.0:
            raise ValueError("INVALID_SETTLEMENT_PROBABILITIES")
        states[outcome] = probability
    total = sum(states.values())
    if abs(total - 1.0) > 1e-6:
        raise ValueError("SETTLEMENT_PROBABILITY_MASS_INVALID")
    # eight decimal places is enough for persistence while preserving mass to
    # the tolerance enforced above (the unrounded values are used for economics).
    return {outcome: round(states[outcome], 8) if rounded else states[outcome] for outcome in SETTLEMENT_OUTCOMES}


def settlement_economics(
    *, market: str, selection: str, line: float, odds: float, distribution: dict[Any, Any]
) -> dict[str, Any]:
    """Build the canonical five-state contract and its fair price/EV.

    For a contract with states ``w, hw, p, hl, l`` and decimal price ``o``:

    ``EV(o) = (w + .5 hw) * (o - 1) - (.5 hl + l)``.

    Therefore fair decimal odds solve ``EV(o)=0`` as
    ``1 + (.5 hl + l)/(w + .5 hw)``.  This reduces to ``1/P(win)`` only for a
    binary no-push line; it is intentionally used for every Asian line.
    """
    try:
        odds = float(odds)
        line = float(line)
    except (TypeError, ValueError) as exc:
        raise ValueError("INVALID_EXECUTABLE_QUOTE") from exc
    if not isfinite(odds) or odds <= 1.0:
        raise ValueError("INVALID_EXECUTABLE_QUOTE")

    if market == "asian_handicap":
        side = selection.split(" ", 1)[0]
        states = _validated_states(ah_settlement_probabilities(_normalise_distribution(distribution), side, line))
    elif market == "over_under":
        states = ou_settlement_probabilities(distribution, selection.split(" ", 1)[0], line)
    else:
        raise ValueError("INVALID_MARKET")

    win_exposure = states[WIN] + 0.5 * states[HALF_WIN]
    loss_exposure = states[LOSS] + 0.5 * states[HALF_LOSS]
    expected_return = sum(states[outcome] * _PAYOFFS[outcome](odds) for outcome in SETTLEMENT_OUTCOMES)
    fair_odds = (1.0 + (loss_exposure / win_exposure)) if win_exposure > 0.0 else None
    settlement_class = (
        "quarter" if abs(round(line * 4) % 2) == 1
        else ("push" if abs(line - round(line)) < 1e-9 else "binary")
    )
    return {
        "settlement_probabilities": states,
        "settlement_probability_mass": round(sum(states.values()), 8),
        "settlement_class": settlement_class,
        "python_full_win_probability": states[WIN],
        "python_positive_settlement_probability": round(states[WIN] + states[HALF_WIN], 8),
        "python_fair_odds": round(fair_odds, 8) if fair_odds is not None else None,
        "python_expected_return": round(expected_return, 8),
        # Canonical edge: net expected profit for one unit of stake at the
        # exact offered price.  It is not a percentage-point probability edge.
        "python_edge": round(expected_return, 8),
        "python_price_edge": round((odds / fair_odds) - 1.0, 8) if fair_odds else None,
    }


def realized_candidate_settlement(candidate: dict[str, Any], *, home_score: int, away_score: int) -> str | None:
    """Settle an immutable exact candidate against a final score.

    Evaluators use this rather than reimplementing quarter-line rules.  It is
    deliberately independent of an LLM assessment and has no prediction-path
    authority.
    """
    try:
        market = str(candidate["market"])
        line = float(candidate["line"])
        selection = str(candidate["selection"])
        home, away = int(home_score), int(away_score)
    except (KeyError, TypeError, ValueError):
        return None
    direction = selection.split(" ", 1)[0]
    if market == "asian_handicap":
        settled = settle_ah(direction, line, home, away)
        return settled.outcome if settled else None
    if market == "over_under" and direction in {"Over", "Under"}:
        states = ou_settlement_probabilities({home + away: 1.0}, direction, line)
        return next((outcome for outcome, probability in states.items() if probability == 1.0), None)
    return None


def build_candidate(
    *,
    match_id: int,
    market: str,
    result: dict,
    settlement_distribution: dict[Any, Any],
    odds_snapshot: dict | None,
    odds_snapshot_at: str | None = None,
    model_evaluation_version: str = "ensemble_settlement_v1",
) -> dict | None:
    """Create a candidate bound to one market quote and one model evaluation.

    ``market_candidate_id`` identifies executable market state only.  A model
    refresh against the same quote retains that ID but receives a distinct
    ``candidate_evaluation_id``/``candidate_id``; an assessment is bound to the
    latter so stale economics can never be reused.
    """
    if market not in VALID_MARKETS or result.get("line") is None:
        return None
    try:
        line = float(result["line"])
        odds = float(result["entry_odds"])
    except (KeyError, TypeError, ValueError):
        return None
    if odds <= 1.0:
        return None
    side_or_direction = str(result.get("side") if market == "asian_handicap" else result.get("prediction") or "")
    if market == "asian_handicap" and side_or_direction not in {"Home", "Away"}:
        return None
    if market == "over_under" and side_or_direction not in {"Over", "Under"}:
        return None
    selection = f"{side_or_direction} {line:+g}" if market == "asian_handicap" else f"{side_or_direction} {line:g}"
    snapshot_at = odds_snapshot_at or datetime.now(timezone.utc).isoformat()
    market_snapshot_id = _hash(odds_snapshot or {
        "quote_source": result.get("quote_source"), "entry_odds": odds, "line": line, "selection": selection,
    })
    market_identity = {
        "match_id": int(match_id), "market": market, "selection": selection, "line": line,
        "odds": odds, "odds_source": str(result.get("quote_source") or ""),
        "odds_snapshot_at": snapshot_at, "market_snapshot_id": market_snapshot_id,
    }
    economics = settlement_economics(
        market=market, selection=selection, line=line, odds=odds, distribution=settlement_distribution
    )
    market_candidate_id = _hash(market_identity)
    evaluation_identity = {
        "market_candidate_id": market_candidate_id,
        "model_evaluation_version": model_evaluation_version,
        "settlement_probabilities": economics["settlement_probabilities"],
        "python_fair_odds": economics["python_fair_odds"],
        "python_expected_return": economics["python_expected_return"],
    }
    candidate_evaluation_id = _hash(evaluation_identity)
    return {
        "candidate_id": candidate_evaluation_id,  # response-binding alias
        "market_candidate_id": market_candidate_id,
        "candidate_evaluation_id": candidate_evaluation_id,
        **market_identity,
        **economics,
        "model_evaluation_version": model_evaluation_version,
        "execution_status": result.get("execution_status"),
    }


def validate_assessment(payload: Any, *, candidate: dict, evidence_snapshot: dict, allowlist: set[str]) -> dict:
    """Fail closed unless LLM response is tied to this exact evaluation ID."""
    required = {"candidate_id", "assessment", "reason_codes", "evidence_refs", "analysis"}
    if not isinstance(payload, dict) or set(payload) != required:
        raise ValueError("LLM_CANDIDATE_SCHEMA_INVALID")
    if payload.get("candidate_id") != candidate["candidate_evaluation_id"]:
        raise ValueError("LLM_CANDIDATE_MISMATCH")
    if payload.get("assessment") not in VALID_ASSESSMENTS:
        raise ValueError("LLM_CANDIDATE_ASSESSMENT_INVALID")
    refs = payload.get("evidence_refs")
    if not isinstance(refs, list) or any(
        not isinstance(ref, str) or ref not in allowlist or ref not in evidence_snapshot for ref in refs
    ):
        raise ValueError("LLM_CANDIDATE_EVIDENCE_INVALID")
    if not all(evidence_snapshot[ref] is not None for ref in refs):
        raise ValueError("LLM_CANDIDATE_EVIDENCE_UNAVAILABLE")
    if not isinstance(payload.get("reason_codes"), list) or not all(isinstance(x, str) for x in payload["reason_codes"]):
        raise ValueError("LLM_CANDIDATE_REASON_CODES_INVALID")
    if not isinstance(payload.get("analysis"), str) or len(payload["analysis"]) > 2000:
        raise ValueError("LLM_CANDIDATE_ANALYSIS_INVALID")
    return payload
