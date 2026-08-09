"""Report exact-contract EU Handicap forward ROI, CLV, and evidence coverage."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from typing import Any

from backend.models.database import EuForwardEvaluation, Match, SessionLocal


def _metrics(rows: list[EuForwardEvaluation]) -> dict[str, Any]:
    settled = [row for row in rows if row.settlement_status == "SETTLED"]
    pnl = [float(row.profit_units) for row in settled if row.profit_units is not None]
    clv = [float(row.clv) for row in rows if row.clv is not None]
    wins = sum(row.settlement_result == "WIN" for row in settled)
    return {
        "entries": len(rows),
        "settled": len(settled),
        "wins": wins,
        "hit_rate": round(wins / len(settled), 4) if settled else None,
        "roi": round(sum(pnl) / len(pnl), 4) if pnl else None,
        "profit_units": round(sum(pnl), 4) if pnl else None,
        "mean_clv": round(sum(clv) / len(clv), 4) if clv else None,
        "clv_samples": len(clv),
    }


def run(*, include_gated: bool = False) -> dict[str, Any]:
    db = SessionLocal()
    try:
        rows = db.query(EuForwardEvaluation).order_by(EuForwardEvaluation.id).all()
        eligible = [row for row in rows if row.evidence_status == "ELIGIBLE"]
        included = [row for row in eligible if include_gated or not row.is_gated]
        by_stratum: dict[str, list[EuForwardEvaluation]] = defaultdict(list)
        for row in included:
            by_stratum[f"{row.side} {row.line:+g}"].append(row)
        return {
            "status_counts": {
                "entry": dict(Counter(row.entry_status for row in rows)),
                "closing": dict(Counter(row.closing_status for row in rows)),
                "settlement": dict(Counter(row.settlement_status for row in rows)),
            },
            "all_eligible": _metrics(included),
            "by_selection": {key: _metrics(value) for key, value in sorted(by_stratum.items())},
            "include_gated": include_gated,
        }
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-gated", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(include_gated=args.include_gated), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
