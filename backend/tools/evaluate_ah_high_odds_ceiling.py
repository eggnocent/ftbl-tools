"""Evaluasi forward kohort gate odds-tinggi AH (`AH_HIGH_ODDS_CEILING`).

Memisahkan baris ledger AH yang DIKECUALIKAN gate (entry_odds >= ceiling) dari
yang lolos (< ceiling), supaya efek gate diukur sebagai kohort terpisah — bukan
threshold in-sample. Baca-saja; tidak menyentuh DB.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS = "win", "half_win", "push", "half_loss", "loss"
_STAKE = {WIN: (1.0, 1.0), HALF_WIN: (0.5, 1.0), PUSH: (0.0, 0.0),
          HALF_LOSS: (0.0, 0.5), LOSS: (0.0, 1.0)}


def _debug(row: Any) -> dict:
    value = getattr(row, "entry_debug_json", None)
    return value if isinstance(value, dict) else {}


def _is_bet(row: Any) -> bool:
    return _debug(row).get("decision_status", "BET") == "BET"


def _executable(row: Any) -> bool:
    return (
        getattr(row, "entry_status", None) == "VALID"
        and getattr(row, "settlement_status", None) == "SETTLED"
        and getattr(row, "entry_odds", None) is not None
        and _is_bet(row)
    )


def _summary(rows: list[Any]) -> dict[str, Any]:
    profits = [float(r.profit_units) for r in rows if getattr(r, "profit_units", None) is not None]
    clv = [float(r.clv) for r in rows if getattr(r, "clv", None) is not None]
    won = sum(_STAKE.get(getattr(r, "settlement_result", None), (0.0, 0.0))[0] for r in rows)
    risked = sum(_STAKE.get(getattr(r, "settlement_result", None), (0.0, 0.0))[1] for r in rows)
    return {
        "n": len(rows),
        "profit_units": round(sum(profits), 4) if profits else 0.0,
        "roi": round(sum(profits) / len(profits), 4) if profits else None,
        "effective_rate": round(won / risked, 4) if risked else None,
        "clv_mean": round(sum(clv) / len(clv), 4) if clv else None,
        "outcomes": dict(Counter(getattr(r, "settlement_result", None) for r in rows)),
    }


def build_report(rows: list[Any], ceiling: float) -> dict[str, Any]:
    rows = [r for r in rows if _executable(r)]
    excluded = [r for r in rows if float(r.entry_odds) >= ceiling]
    surviving = [r for r in rows if float(r.entry_odds) < ceiling]
    return {
        "ceiling": ceiling,
        "all": _summary(rows),
        "excluded": _summary(excluded),
        "surviving": _summary(surviving),
        "interpretation": (
            "Gate justified bila excluded ROI tetap negatif DAN surviving tidak lebih buruk; "
            "kohort diukur terpisah, tanpa tuning threshold dari retrospektif yang sama."
        ),
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = ["# AH High-Odds Ceiling — Evaluasi Forward", "",
             f"Ceiling: **{report['ceiling']}**", "",
             "| Kohort | n | ROI | effective | CLV | profit |",
             "|---|---:|---:|---:|---:|---:|"]
    for key, label in (("all", "Semua"), ("surviving", f"Lolos (<{report['ceiling']})"),
                       ("excluded", f"Kena gate (>={report['ceiling']})")):
        s = report[key]
        lines.append(f"| {label} | {s['n']} | {s['roi']} | {s['effective_rate']} | "
                     f"{s['clv_mean']} | {s['profit_units']} |")
    lines += ["", report["interpretation"], ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluasi kohort gate odds-tinggi AH")
    parser.add_argument("--ceiling", type=float, default=2.0)
    parser.add_argument("--output-dir", default=None)
    args = parser.parse_args(argv)

    from backend.models.database import SessionLocal, AhForwardEvaluation

    db = SessionLocal()
    try:
        rows = db.query(AhForwardEvaluation).filter(
            AhForwardEvaluation.entry_status == "VALID",
            AhForwardEvaluation.settlement_status == "SETTLED",
        ).all()
    finally:
        db.close()
    report = build_report(rows, args.ceiling)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.output_dir:
        out = Path(args.output_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "ah_high_odds_ceiling_eval.json").write_text(json.dumps(report, indent=2))
        (out / "ah_high_odds_ceiling_eval.md").write_text(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
