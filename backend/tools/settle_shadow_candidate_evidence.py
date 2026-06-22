"""
Settle Shadow Candidate Evidence — Phase 27.

Settles market results for shadow evidence rows of ended matches.
Computes WIN/LOSS/PUSH/VOID/UNKNOWN for each market/selection.

Settlement rules:
  1x2:
    WIN  = selection matches actual_result (Home/Draw/Away ↔ H/D/A)
    LOSS = selection doesn't match
    VOID = actual_result missing/unknown
  over_under:
    WIN  = (Under N and actual_total < N) or (Over N and actual_total > N)
    PUSH = actual_total == N and half-ball → not applicable here (use integer lines)
    LOSS = opposite
    VOID = scores missing
  btts:
    WIN  = (Yes and home_score≥1 and away_score≥1) or (No and not both scored)
    LOSS = opposite
    VOID = scores missing

Usage:
  PYTHONPATH=. venv/bin/python -m backend.tools.settle_shadow_candidate_evidence \\
    --candidate-contract shadow_v2_pit_candidate_v1 \\
    --output-json /tmp/shadow_candidate_evidence_settlement.json

Guardrails: no Prediction writes, no Match.best_bet, no LLM, no calibration.
"""
from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

_CANDIDATE_ID = "shadow_v2_pit_candidate_v1"


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _compute_market_result(market: str, selection: str, line: float | None,
                            match) -> str:
    """Compute WIN/LOSS/PUSH/VOID/UNKNOWN for a market/selection."""
    try:
        hs = int(match.home_score)
        as_ = int(match.away_score)
    except (TypeError, ValueError):
        return "VOID"

    actual_total = hs + as_
    actual_1x2 = "H" if hs > as_ else ("D" if hs == as_ else "A")

    if market == "1x2":
        _sel_map = {"Home": "H", "Draw": "D", "Away": "A"}
        sel_code = _sel_map.get(selection)
        if sel_code is None:
            return "UNKNOWN"
        return "WIN" if actual_1x2 == sel_code else "LOSS"

    if market == "over_under":
        if line is None:
            return "VOID"
        if selection.startswith("Under"):
            if actual_total < line:
                return "WIN"
            if actual_total == line:
                return "PUSH"
            return "LOSS"
        if selection.startswith("Over"):
            if actual_total > line:
                return "WIN"
            if actual_total == line:
                return "PUSH"
            return "LOSS"
        return "UNKNOWN"

    if market == "btts":
        btts_actual = hs >= 1 and as_ >= 1
        if selection == "Yes":
            return "WIN" if btts_actual else "LOSS"
        if selection == "No":
            return "WIN" if not btts_actual else "LOSS"
        return "UNKNOWN"

    return "UNKNOWN"


def _actual_1x2(match) -> str | None:
    try:
        hs, as_ = int(match.home_score), int(match.away_score)
        return "H" if hs > as_ else ("D" if hs == as_ else "A")
    except (TypeError, ValueError):
        return None


def run(
    candidate_contract: str = _CANDIDATE_ID,
    output_json: str | None = None,
) -> dict:
    """Settle market results for ended matches. No Prediction writes."""
    from backend.models.database import (
        SessionLocal, Match, GraphShadowCandidateEvidence)

    db = SessionLocal()
    now = datetime.now(timezone.utc)
    settled_count = 0
    already_settled = 0
    no_score = 0
    errors = 0
    results: list[dict] = []

    try:
        # Find evidence rows needing settlement
        rows = db.query(GraphShadowCandidateEvidence).filter(
            GraphShadowCandidateEvidence.candidate_id == candidate_contract,
            GraphShadowCandidateEvidence.settlement_status == "pending",
            GraphShadowCandidateEvidence.kickoff_at.isnot(None),
        ).all()

        for ev in rows:
            match = db.query(Match).filter(Match.id == ev.match_id).first()
            if match is None:
                errors += 1
                results.append({"evidence_id": ev.id, "match_id": ev.match_id,
                                 "status": "MATCH_NOT_FOUND"})
                continue

            # Primary guard: settle only once match is confirmed finished.
            # Do NOT gate on kickoff_at > now — matches can finish early (score
            # scraped before scheduled kickoff passes in DB) or be re-scraped
            # after kickoff while wall-clock hasn't advanced yet.
            if match.status != "finished":
                continue  # not yet ended

            if match.home_score is None or match.away_score is None:
                no_score += 1
                results.append({"evidence_id": ev.id, "match_id": ev.match_id,
                                 "fixture": ev.fixture,
                                 "status": "NO_SCORE_AVAILABLE"})
                continue

            try:
                mkt_result = _compute_market_result(
                    ev.market, ev.selection, ev.line, match)
            except Exception as e:
                errors += 1
                results.append({"evidence_id": ev.id, "match_id": ev.match_id,
                                 "status": "SETTLEMENT_ERROR", "error": str(e)})
                continue

            actual = _actual_1x2(match)
            ev.actual_result = actual
            ev.market_result = mkt_result
            ev.settlement_status = "settled"
            ev.updated_at = now.replace(tzinfo=None)
            settled_count += 1
            results.append({
                "evidence_id": ev.id,
                "match_id": ev.match_id,
                "fixture": ev.fixture,
                "market": ev.market,
                "selection": ev.selection,
                "line": ev.line,
                "actual_result": actual,
                "market_result": mkt_result,
                "status": "SETTLED",
            })

        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[settlement] error: {e}", exc_info=True)
        raise
    finally:
        db.close()

    outcome_counts = {}
    for r in results:
        mr = r.get("market_result")
        if mr:
            outcome_counts[mr] = outcome_counts.get(mr, 0) + 1

    out = {
        "tool": "settle_shadow_candidate_evidence",
        "candidate_id": candidate_contract,
        "rows_checked": len(rows) if "rows" in dir() else 0,
        "settled": settled_count,
        "no_score_available": no_score,
        "errors": errors,
        "outcome_counts": outcome_counts,
        "results": results,
        "production_write": False,
        "used_for_final_prediction": False,
        "llm_guardrail": {"uses_llm": False, "llm_call_count": 0, "status": "OK_NO_LLM"},
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[settlement] Written to {output_json}")
    return out


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Settle Shadow Candidate Evidence (Phase 27)")
    ap.add_argument("--candidate-contract", default=_CANDIDATE_ID)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(candidate_contract=args.candidate_contract, output_json=args.output_json)
    if not args.quiet:
        print(json.dumps({k: v for k, v in out.items() if k != "results"}, indent=2, default=str))


if __name__ == "__main__":
    main()
