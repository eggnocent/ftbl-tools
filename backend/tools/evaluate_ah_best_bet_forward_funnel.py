"""Read-only post-fix AH selection and Best Bet publication funnel.

AH market rows and Best Bet decisions are separate immutable entry ledgers.
Only rows carrying the new capture/contract versions enter this report; old
rows are not relabelled from mutable Prediction or Match.best_bet records.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Iterable

from backend.core.ah_settlement import HALF_LOSS, HALF_WIN, LOSS, PUSH, WIN, settle_ah
from backend.services.ah_forward_evaluation_service import MODEL_EDGE_CAPTURE_VERSION, PRODUCTION_SELECTOR_ARM
from backend.services.best_bet_aggressive_service import AH_CANDIDATE_CONTRACT_VERSION, POLICY_VERSION

_OUTCOMES = (WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS)
_STAKES = {
    WIN: (1.0, 1.0), HALF_WIN: (.5, .5), PUSH: (0.0, 0.0),
    HALF_LOSS: (0.0, .5), LOSS: (0.0, 1.0),
}


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _metrics(rows: list[tuple[str, float]]) -> dict[str, Any]:
    outcomes = Counter(outcome for outcome, _ in rows)
    won = sum(_STAKES[outcome][0] for outcome, _ in rows)
    risked = sum(_STAKES[outcome][1] for outcome, _ in rows)
    profit = sum(value for _, value in rows)
    return {
        "settled": len(rows), "profit_units": profit,
        "roi": profit / len(rows) if rows else None,
        "effective_rate": won / risked if risked else None,
        "outcomes": {outcome: outcomes[outcome] for outcome in _OUTCOMES},
    }


def _ledger_metrics(rows: list[Any]) -> dict[str, Any]:
    settled = []
    for row in rows:
        debug = row.entry_debug_json or {}
        if (row.entry_status != "VALID" or _number(row.entry_odds) is None
                or _number(row.entry_odds) <= 1 or row.settlement_status != "SETTLED"
                or debug.get("decision_status", "BET") != "BET"
                or row.settlement_result not in _STAKES or _number(row.profit_units) is None):
            continue
        settled.append((row.settlement_result, float(row.profit_units)))
    return {"rows": len(rows), **_metrics(settled)}


def _candidate_metrics(rows: list[tuple[int, dict]], matches: dict[int, Any]) -> dict[str, Any]:
    settled = []
    for match_id, candidate in rows:
        match = matches.get(match_id)
        odds = _number(candidate.get("entry_odds", candidate.get("odds")))
        if (match is None or match.status != "finished" or match.home_score is None
                or match.away_score is None or odds is None or odds <= 1
                or candidate.get("quote_source") != "exact_ladder"):
            continue
        outcome = settle_ah(candidate.get("side"), candidate.get("line"),
                            match.home_score, match.away_score)
        if outcome is None:
            continue
        profit = {
            WIN: odds - 1, HALF_WIN: .5 * (odds - 1), PUSH: 0.0,
            HALF_LOSS: -.5, LOSS: -1.0,
        }[outcome.outcome]
        settled.append((outcome.outcome, profit))
    return {"contracts": len(rows), **_metrics(settled)}


def _same_final_contract(decision: Any, candidate: dict) -> bool:
    return (
        candidate.get("eligible") is True
        and candidate.get("economics_status") == "AVAILABLE"
        and candidate.get("quote_source") == "exact_ladder"
        and decision.active_contract_key == candidate.get("contract_key")
        and decision.active_selection == candidate.get("selection")
        and _number(decision.active_line) == _number(candidate.get("line"))
        and _number(decision.active_odds) == _number(candidate.get("odds"))
        and _number(decision.active_odds) is not None
    )


def build_report(ah_rows: Iterable[Any], decisions: Iterable[Any], matches: Iterable[Any]) -> dict[str, Any]:
    """Report distinct forward cohorts; never infer old versions from links."""
    match_map = {match.id: match for match in matches}
    latest_ah: dict[int, Any] = {}
    for row in sorted(ah_rows, key=lambda item: item.id):
        debug = row.entry_debug_json or {}
        if (row.selector_arm != PRODUCTION_SELECTOR_ARM
                or debug.get("model_edge_capture_version") != MODEL_EDGE_CAPTURE_VERSION):
            continue
        previous = latest_ah.get(row.match_id)
        # One first executable entry per fixture; a preceding missing-quote
        # diagnostic must not conceal the first later valid quote.
        if previous is None or (previous.entry_status != "VALID" and row.entry_status == "VALID"):
            latest_ah[row.match_id] = row
    selected_ah = list(latest_ah.values())
    ungated = [row for row in selected_ah if not row.is_gated and row.entry_status == "VALID"
               and _number(row.entry_odds) is not None and _number(row.entry_odds) > 1]

    selected_decisions: dict[int, Any] = {}
    ignored = 0
    for decision in sorted(decisions, key=lambda item: (item.computed_at or datetime.min, item.id)):
        payload = decision.candidate_payload or {}
        if (decision.policy_version != POLICY_VERSION
                or decision.selector_arm not in {"deepseek", "robust_ev_shadow", "robust_ev_production"}
                or payload.get("ah_candidate_contract_version") != AH_CANDIDATE_CONTRACT_VERSION):
            continue
        if decision.match_id in selected_decisions:
            ignored += 1
            continue
        selected_decisions[decision.match_id] = decision

    all_candidates: list[tuple[int, dict]] = []
    eligible_candidates: list[tuple[int, dict]] = []
    final_candidates: list[tuple[int, dict]] = []
    mismatched = 0
    other_market = 0
    no_bet = 0
    input_eligible = 0
    for match_id, decision in selected_decisions.items():
        payload = decision.candidate_payload or {}
        if (payload.get("coverage") or {}).get("input_eligible") is True:
            input_eligible += 1
        candidates = [row for row in payload.get("candidates") or []
                      if isinstance(row, dict) and row.get("market") == "asian_handicap"]
        all_candidates.extend((match_id, row) for row in candidates)
        eligible_candidates.extend(
            (match_id, row) for row in candidates
            if row.get("eligible") is True and row.get("economics_status") == "AVAILABLE"
            and row.get("quote_source") == "exact_ladder" and _number(row.get("odds")) is not None
            and _number(row.get("odds")) > 1
        )
        if decision.selection_status == "PRODUCTION_PICK" and decision.active_market == "asian_handicap":
            matching = next((row for row in candidates if _same_final_contract(decision, row)), None)
            if matching is None:
                mismatched += 1
            else:
                final_candidates.append((match_id, matching))
        elif decision.selection_status == "PRODUCTION_PICK" and decision.active_market:
            other_market += 1
        else:
            no_bet += 1

    return {
        "metadata": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "ah_edge_capture_version": MODEL_EDGE_CAPTURE_VERSION,
            "ah_candidate_contract_version": AH_CANDIDATE_CONTRACT_VERSION,
            "best_bet_policy_version": POLICY_VERSION,
            "source": "immutable AH and Best Bet entry snapshots; final scores for candidate counterfactuals",
            "historical_backfill": False,
        },
        "all_ah": _ledger_metrics(selected_ah),
        "ungated_executable_ah": _ledger_metrics(ungated),
        "all_ah_candidates": _candidate_metrics(all_candidates, match_map),
        "eligible_ah_candidates": _candidate_metrics(eligible_candidates, match_map),
        "final_published_ah": _candidate_metrics(final_candidates, match_map),
        "funnel": {
            "decision_fixtures": len(selected_decisions),
            "input_eligible_fixtures": input_eligible,
            "ah_candidate_fixtures": len({match_id for match_id, _ in all_candidates}),
            "ah_eligible_candidate_fixtures": len({match_id for match_id, _ in eligible_candidates}),
            "final_published_ah_fixtures": len(final_candidates),
            "final_other_market_fixtures": other_market,
            "no_bet_fixtures": no_bet,
        },
        "integrity": {
            "later_post_fix_decisions_ignored": ignored,
            "mismatched_final_ah_contracts": mismatched,
        },
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    from backend.models.database import AhForwardEvaluation, BestBetDecisionSnapshot, Match, SessionLocal

    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    with SessionLocal() as db:
        ah_rows = db.query(AhForwardEvaluation).filter(
            AhForwardEvaluation.selector_arm == PRODUCTION_SELECTOR_ARM,
        ).order_by(AhForwardEvaluation.id).all()
        decisions = db.query(BestBetDecisionSnapshot).filter(
            BestBetDecisionSnapshot.policy_version == POLICY_VERSION,
            BestBetDecisionSnapshot.selector_arm.in_(("deepseek", "robust_ev_shadow", "robust_ev_production")),
        ).order_by(BestBetDecisionSnapshot.computed_at, BestBetDecisionSnapshot.id).all()
        match_ids = {row.match_id for row in ah_rows} | {row.match_id for row in decisions}
        matches = db.query(Match).filter(Match.id.in_(match_ids)).all() if match_ids else []
        report = build_report(ah_rows, decisions, matches)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
