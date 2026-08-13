"""Deterministic settlement for hypothetical paper-trading experiment arms."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from backend.core.bet_candidate import realized_candidate_settlement
from backend.models.database import LLMProductionCanarySnapshot, Match, PaperTradingExperimentSnapshot


_FIVE_STATE_INDEX = {"win": 0, "half_win": 1, "push": 2, "half_loss": 3, "loss": 4}


def _binary_win(candidate: Mapping[str, Any], match: Match) -> bool | None:
    if match.home_score is None or match.away_score is None:
        return None
    home, away = int(match.home_score), int(match.away_score)
    market, selection = str(candidate.get("market") or ""), str(candidate.get("selection") or "")
    outcome = "Home" if home > away else "Draw" if home == away else "Away"
    if market == "1x2":
        return selection == outcome
    if market == "btts":
        return (home > 0 and away > 0) if selection.lower() == "yes" else not (home > 0 and away > 0)
    if market == "double_chance":
        return {"1X": outcome in {"Home", "Draw"}, "X2": outcome in {"Away", "Draw"}, "12": outcome != "Draw"}.get(selection)
    if market == "eu_handicap":
        try:
            side, line = selection.split(" ", 1)[0], float(candidate.get("line"))
        except (TypeError, ValueError):
            return None
        margin = home - away if side == "Home" else away - home
        return margin + line > 0.0
    return None


def settle_economic_arm(arm: Mapping[str, Any], match: Match) -> dict[str, Any]:
    """Settle the selected canonical Python contract, never an LLM quantity."""
    best = dict(arm.get("best_bet") or {})
    if not best:
        return {"status": "NO_BET", "realized_return_per_unit": 0.0, "stake": float(arm.get("stake") or 0.0)}
    payout = ((best.get("settlement_contract") or {}).get("profit_by_outcome") or [])
    market = str(best.get("market") or "")
    outcome: str | None = None
    if market in {"asian_handicap", "over_under"}:
        outcome = realized_candidate_settlement(
            {"market": market, "selection": best.get("selection"), "line": best.get("line")},
            home_score=int(match.home_score), away_score=int(match.away_score),
        )
        index = _FIVE_STATE_INDEX.get(str(outcome))
    else:
        won = _binary_win(best, match)
        outcome = "win" if won is True else "loss" if won is False else None
        index = 0 if won is True else 1 if won is False else None
    if index is None or index >= len(payout):
        return {"status": "SETTLEMENT_UNAVAILABLE", "reason": "CANONICAL_CONTRACT_UNAVAILABLE"}
    net = float(payout[index])
    stake = float(arm.get("stake") or 0.0)
    return {
        "status": "SETTLED", "market": market, "selection": best.get("selection"),
        "settlement": outcome, "stake": stake, "realized_return_per_unit": net,
        "realized_return": net * stake,
    }


def settle_match_snapshots(db, match: Match) -> int:
    """Append deterministic outcome data once a stored match is final."""
    if match.status != "finished" or match.home_score is None or match.away_score is None:
        return 0
    paper_rows = db.query(PaperTradingExperimentSnapshot).filter(
        PaperTradingExperimentSnapshot.match_id == match.id,
        PaperTradingExperimentSnapshot.settlement_json.is_(None),
    ).all()
    for row in paper_rows:
        row.settlement_json = {
            "settled_at": datetime.utcnow().isoformat(),
            "home_score": int(match.home_score), "away_score": int(match.away_score),
            "python_base": settle_economic_arm(row.control_json or {}, match),
            "llm_adjusted": settle_economic_arm(row.treatment_json or {}, match),
            "real_money_execution": False,
        }
    canary_rows = db.query(LLMProductionCanarySnapshot).filter(
        LLMProductionCanarySnapshot.match_id == match.id,
        LLMProductionCanarySnapshot.settlement_json.is_(None),
    ).all()
    for row in canary_rows:
        row.settlement_json = {
            "settled_at": datetime.utcnow().isoformat(),
            "home_score": int(match.home_score), "away_score": int(match.away_score),
            "control": settle_economic_arm(row.control_json or {}, match),
            "treatment": (
                settle_economic_arm(row.treatment_json or {}, match)
                if row.assigned_arm == "CANARY" and row.treatment_json
                else {"status": "NOT_ASSIGNED", "realized_return_per_unit": None}
            ),
            "real_money_execution": False,
        }
    rows = [*paper_rows, *canary_rows]
    if rows:
        db.commit()
    return len(rows)
