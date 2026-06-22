"""
Shadow Candidate Forward Evidence Report — Phase 27.

Aggregates forward evidence statistics for shadow_v2_pit_candidate_v1:
  - Sample counts (total, CLV-tracked, settled)
  - CLV stats (positive/negative/avg)
  - Settlement stats (win/loss/push, ROI shadow)
  - Eligibility thresholds

Usage:
  PYTHONPATH=. venv/bin/python -m backend.tools.report_shadow_candidate_forward_evidence \\
    --candidate-contract shadow_v2_pit_candidate_v1 \\
    --output-json /tmp/shadow_candidate_forward_evidence_report.json

Guardrails: no Prediction writes, no Match.best_bet, no LLM, no calibration.
"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_CANDIDATE_ID = "shadow_v2_pit_candidate_v1"
_MIN_MONITORING = 20
_MIN_CALIBRATION = 100


def run(
    candidate_contract: str = _CANDIDATE_ID,
    output_json: str | None = None,
) -> dict:
    """Aggregate forward evidence report. No DB writes."""
    from backend.models.database import SessionLocal, GraphShadowCandidateEvidence

    db = SessionLocal()
    try:
        rows = db.query(GraphShadowCandidateEvidence).filter(
            GraphShadowCandidateEvidence.candidate_id == candidate_contract,
            GraphShadowCandidateEvidence.excluded_from_metrics.is_(False),
        ).all()

        total = len(rows)
        forward_only = [r for r in rows if r.snapshot_mode == "FORWARD" and not r.excluded_from_metrics]

        # CLV
        clv_rows = [r for r in forward_only if r.clv is not None]
        pos_clv = [r for r in clv_rows if r.clv > 0]
        neg_clv = [r for r in clv_rows if r.clv < 0]
        avg_clv = round(sum(r.clv for r in clv_rows) / len(clv_rows), 4) if clv_rows else None

        # Settlement
        settled = [r for r in forward_only if r.settlement_status == "settled"]
        wins = [r for r in settled if r.market_result == "WIN"]
        losses = [r for r in settled if r.market_result == "LOSS"]
        pushes = [r for r in settled if r.market_result == "PUSH"]

        # ROI shadow: avg(result) where win=1, loss=-1, push=0
        roi_shadow = None
        if settled:
            _val = {"WIN": 1.0, "LOSS": -1.0, "PUSH": 0.0, "VOID": 0.0, "UNKNOWN": 0.0}
            roi_shadow = round(
                sum(_val.get(r.market_result, 0.0) for r in settled) / len(settled), 4)

        n_forward = len(forward_only)
        eligible_monitoring = n_forward >= _MIN_MONITORING
        eligible_calibration = n_forward >= _MIN_CALIBRATION

        blockers = []
        if n_forward == 0:
            blockers.append("NO_FORWARD_SAMPLE")
        elif n_forward < _MIN_MONITORING:
            blockers.append("FORWARD_SAMPLE_MIN_20_NOT_MET")
        elif n_forward < _MIN_CALIBRATION:
            blockers.append("FORWARD_SAMPLE_MIN_100_NOT_MET")
        blockers.append("CALIBRATION_NOT_VALIDATED")

        out = {
            "tool": "report_shadow_candidate_forward_evidence",
            "candidate_id": candidate_contract,
            "bookmaker": "1xBet",
            "forward_sample": {
                "total": n_forward,
                "all_rows_including_excluded": total,
                "eligible_for_monitoring": eligible_monitoring,
                "eligible_for_calibration": eligible_calibration,
                "minimum_monitoring": _MIN_MONITORING,
                "minimum_calibration": _MIN_CALIBRATION,
            },
            "clv": {
                "with_closing_odds": len(clv_rows),
                "positive_clv_count": len(pos_clv),
                "negative_clv_count": len(neg_clv),
                "avg_clv": avg_clv,
                "note": "CLV = closing_devig_implied - entry_devig_implied; >0 = market moved in our favour",
            },
            "settlement": {
                "settled": len(settled),
                "win": len(wins),
                "loss": len(losses),
                "push": len(pushes),
                "roi_shadow": roi_shadow,
                "note": "roi_shadow: WIN=+1, LOSS=-1, PUSH=0 per unit; not adjusted for odds",
            },
            "blockers": blockers,
            "production_write": False,
            "used_for_final_prediction": False,
            "llm_guardrail": {"uses_llm": False, "llm_call_count": 0, "status": "OK_NO_LLM"},
        }
    finally:
        db.close()

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[fwd-evidence-report] Written to {output_json}")
    return out


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Shadow Candidate Forward Evidence Report (Phase 27)")
    ap.add_argument("--candidate-contract", default=_CANDIDATE_ID)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(candidate_contract=args.candidate_contract, output_json=args.output_json)
    if not args.quiet:
        print(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()
