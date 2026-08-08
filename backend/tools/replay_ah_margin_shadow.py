"""PIT-safe replay harness for the AH margin-surface shadow selector.

Input is explicit pre-cutoff data.  The tool does not query mutable production
state and never writes Prediction or Match.best_bet.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.core.ah_settlement import settle_ah
from backend.core.prediction.ah_shadow_selector import select_shadow_ah
from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2


def _dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return result.replace(tzinfo=None)


def _profit(outcome: str, odds: float) -> float:
    if outcome == "win":
        return odds - 1.0
    if outcome == "half_win":
        return 0.5 * (odds - 1.0)
    if outcome == "half_loss":
        return -0.5
    if outcome == "loss":
        return -1.0
    return 0.0


def _score(row: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    settlement = settle_ah(
        candidate["side"], candidate["line"],
        int(row["actual_home_score"]), int(row["actual_away_score"]),
    )
    if settlement is None:
        return {"outcome": None, "profit_units": None}
    return {
        "outcome": settlement.outcome,
        "profit_units": _profit(settlement.outcome, float(candidate["raw_odds"])),
    }


def evaluate_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    output_rows: list[dict[str, Any]] = []
    skipped_rows: list[dict[str, Any]] = []
    profits: list[float] = []
    for row in rows:
        kickoff = _dt(row.get("kickoff_at"))
        cutoff = _dt(row.get("cutoff_at"))
        fetched = _dt((row.get("odds_summary") or {}).get("fetched_at"))
        if not kickoff or not cutoff or cutoff >= kickoff:
            skipped_rows.append({"match_id": row.get("match_id"), "reason": "CUTOFF_NOT_PRE_KICKOFF"})
            continue
        if not fetched or fetched >= cutoff or fetched >= kickoff:
            skipped_rows.append({"match_id": row.get("match_id"), "reason": "ODDS_AFTER_CUTOFF_OR_KICKOFF"})
            continue
        probabilities = build_shadow_probabilities_v2(
            float(row["lambda_home"]),
            float(row["lambda_away"]),
            match_context=row.get("match_context"),
            variance_context=row.get("variance_context"),
        )
        selector = select_shadow_ah(probabilities, row.get("odds_summary"))
        candidate = selector.get("best_candidate")
        evaluated = {
            "match_id": row.get("match_id"),
            "selector": selector,
            "actual_score": f"{row.get('actual_home_score')}-{row.get('actual_away_score')}",
            "candidate_settled": False,
        }
        if candidate:
            settlement = _score(row, candidate)
            evaluated["settlement"] = settlement
            evaluated["candidate_settled"] = settlement["outcome"] is not None
            if settlement["profit_units"] is not None:
                profits.append(float(settlement["profit_units"]))
        output_rows.append(evaluated)

    processed = len(output_rows)
    return {
        "metadata": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "tool": "replay_ah_margin_shadow",
            "pit_policy": "odds_before_cutoff_before_kickoff",
            "production_write": False,
        },
        "counts": {"input": len(rows), "processed": processed, "skipped": len(skipped_rows)},
        "metrics": {
            "executable_bets": len(profits),
            "profit_units": sum(profits),
            "roi": sum(profits) / len(profits) if profits else None,
        },
        "rows": output_rows,
        "skipped_rows": skipped_rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay AH shadow selector from PIT snapshots")
    parser.add_argument("input_json")
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)
    payload = json.loads(Path(args.input_json).read_text())
    rows = payload.get("rows", payload) if isinstance(payload, (dict, list)) else []
    report = evaluate_rows(rows)
    serialized = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output:
        Path(args.output).write_text(serialized)
    print(serialized)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
