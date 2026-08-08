"""Read-only evaluator for immutable Asian Handicap forward evidence."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from backend.core.ah_settlement import HALF_LOSS, HALF_WIN, LOSS, PUSH, WIN


_SETTLEMENT_STAKE = {
    WIN: (1.0, 1.0),
    HALF_WIN: (0.5, 0.5),
    PUSH: (0.0, 0.0),
    HALF_LOSS: (0.0, 0.5),
    LOSS: (0.0, 1.0),
}


def _selection(row: Any) -> str:
    side = getattr(row, "side", "")
    line = float(getattr(row, "line", 0.0))
    return f"{side} {line:+.2f}" if line else f"{side} 0.00"


def _arm(row: Any) -> str:
    return str(getattr(row, "selector_arm", None) or "legacy_production")


def _unique_metric_rows(rows: list[Any]) -> tuple[list[Any], list[dict[str, Any]]]:
    """Keep the first valid sample per match-arm and expose legacy duplicates."""
    metric_rows: list[Any] = []
    counts: dict[tuple[int, str], int] = {}
    for row in rows:
        if getattr(row, "entry_status", None) != "VALID":
            metric_rows.append(row)
            continue
        match_id = getattr(row, "match_id", None)
        try:
            key = (int(match_id), _arm(row))
        except (TypeError, ValueError):
            # Ad-hoc/legacy rows without a match ID cannot safely be grouped.
            metric_rows.append(row)
            continue
        counts[key] = counts.get(key, 0) + 1
        if counts[key] == 1:
            metric_rows.append(row)
    duplicates = [
        {"match_id": match_id, "selector_arm": arm, "count": count}
        for (match_id, arm), count in sorted(counts.items())
        if count > 1
    ]
    return metric_rows, duplicates


def _summary(rows: list[Any]) -> dict[str, Any]:
    settled = [row for row in rows if getattr(row, "settlement_status", None) == "SETTLED"]
    executable = [
        row for row in settled
        if getattr(row, "entry_status", None) == "VALID" and getattr(row, "entry_odds", None) is not None
    ]
    profits = [float(row.profit_units) for row in executable if getattr(row, "profit_units", None) is not None]
    clv_values = [float(row.clv) for row in executable if getattr(row, "clv", None) is not None]
    won = sum(_SETTLEMENT_STAKE.get(getattr(row, "settlement_result", None), (0.0, 0.0))[0] for row in executable)
    risked = sum(_SETTLEMENT_STAKE.get(getattr(row, "settlement_result", None), (0.0, 0.0))[1] for row in executable)
    return {
        "n": len(executable),
        "profit_units": sum(profits) if profits else 0.0,
        "roi": sum(profits) / len(executable) if executable and profits else None,
        "clv_mean": sum(clv_values) / len(clv_values) if clv_values else None,
        "effective_rate": won / risked if risked else None,
        "outcomes": {
            outcome: sum(1 for row in executable if getattr(row, "settlement_result", None) == outcome)
            for outcome in (WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS)
        },
    }


def build_report(rows: Iterable[Any]) -> dict[str, Any]:
    rows = list(rows)
    metric_rows, duplicate_valid_match_arms = _unique_metric_rows(rows)
    valid_entries = [row for row in metric_rows if getattr(row, "entry_status", None) == "VALID"]
    settled = [row for row in metric_rows if getattr(row, "settlement_status", None) == "SETTLED"]
    executable_settled = [
        row for row in settled
        if getattr(row, "entry_status", None) == "VALID" and getattr(row, "entry_odds", None) is not None
    ]
    by_selection: dict[str, list[Any]] = defaultdict(list)
    by_arm: dict[str, list[Any]] = defaultdict(list)
    for row in executable_settled:
        by_selection[_selection(row)].append(row)
        by_arm[_arm(row)].append(row)
    shadow_rows = by_arm.get("exact_shadow", [])
    shadow_close_rows = [row for row in shadow_rows if getattr(row, "clv", None) is not None]
    promotion_eligible = (
        not duplicate_valid_match_arms
        and len(shadow_rows) >= 100
        and len(shadow_close_rows) >= 70
    )
    if duplicate_valid_match_arms:
        promotion_reason = "DUPLICATE_VALID_MATCH_ARM"
    elif len(shadow_rows) < 100:
        promotion_reason = "INSUFFICIENT_EXECUTABLE_SAMPLE"
    elif len(shadow_close_rows) < 70:
        promotion_reason = "INSUFFICIENT_VALID_CLOSING_SAMPLE"
    else:
        promotion_reason = "SAMPLE_READY_FOR_COMPARATIVE_REVIEW"
    report = {
        "metadata": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": "ah_forward_evaluations",
            "scope": "valid exact selected-line AH entry quotes only",
            "production_write": False,
        },
        "counts": {
            "rows": len(rows),
            "valid_entry_rows": len(valid_entries),
            "settled_rows": len(settled),
            "executable_settled_rows": len(executable_settled),
            "missing_quote_rows": sum(1 for row in rows if getattr(row, "entry_status", None) == "MISSING_EXACT_QUOTE"),
        },
        "overall": _summary(metric_rows),
        "by_selection": {key: _summary(value) for key, value in sorted(by_selection.items())},
        "by_arm": {key: _summary(value) for key, value in sorted(by_arm.items())},
        "integrity": {
            "duplicate_valid_match_arms": duplicate_valid_match_arms,
            "discarded_duplicate_valid_rows": sum(item["count"] - 1 for item in duplicate_valid_match_arms),
        },
    }
    report["promotion_gate"] = {
        "eligible": promotion_eligible,
        "reason": promotion_reason,
        "arm": "exact_shadow",
        "executable_rows": len(shadow_rows),
        "valid_closing_rows": len(shadow_close_rows),
        "minimum_executable_rows": 100,
        "minimum_valid_closing_rows": 70,
    }
    return report


def load_rows(db) -> list[Any]:
    from backend.models.database import AhForwardEvaluation

    return db.query(AhForwardEvaluation).order_by(AhForwardEvaluation.id).all()


def render_markdown(report: dict[str, Any]) -> str:
    overall = report["overall"]
    lines = [
        "# Asian Handicap Forward Evidence Evaluation",
        "",
        f"Generated: `{report['metadata']['generated_at']}`",
        "",
        "## Summary",
        "",
        f"- Evidence rows: **{report['counts']['rows']}**",
        f"- Valid exact entry quotes: **{report['counts']['valid_entry_rows']}**",
        f"- Executable settled rows: **{report['counts']['executable_settled_rows']}**",
        f"- ROI: **{overall['roi'] if overall['roi'] is not None else '—'}**",
        f"- Mean CLV: **{overall['clv_mean'] if overall['clv_mean'] is not None else '—'}**",
        f"- Effective rate: **{overall['effective_rate'] if overall['effective_rate'] is not None else '—'}**",
        f"- Promotion gate: **{report['promotion_gate']['reason']}**",
        f"- Duplicate valid match-arm rows discarded: **{report['integrity']['discarded_duplicate_valid_rows']}**",
        "",
        "## Selection Segments",
        "",
        "| Selection | N | ROI | CLV | Effective |",
        "|---|---:|---:|---:|---:|",
    ]
    for selection, metrics in report["by_selection"].items():
        fmt = lambda value: "—" if value is None else f"{value:.4f}"
        lines.append(
            f"| {selection} | {metrics['n']} | {fmt(metrics['roi'])} | "
            f"{fmt(metrics['clv_mean'])} | {fmt(metrics['effective_rate'])} |"
        )
    lines.extend([
        "",
        "## Selector Arms",
        "",
        "| Arm | N | ROI | CLV | Effective |",
        "|---|---:|---:|---:|---:|",
    ])
    for arm, metrics in report["by_arm"].items():
        fmt = lambda value: "—" if value is None else f"{value:.4f}"
        lines.append(
            f"| {arm} | {metrics['n']} | {fmt(metrics['roi'])} | "
            f"{fmt(metrics['clv_mean'])} | {fmt(metrics['effective_rate'])} |"
        )
    lines.extend([
        "",
        "Rows without an exact pre-kickoff selected-line quote are excluded from ROI and are retained only as coverage diagnostics.",
        "",
    ])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate AH forward evidence")
    parser.add_argument("--output-dir", default="reports")
    args = parser.parse_args(argv)
    from backend.models.database import SessionLocal

    db = SessionLocal()
    try:
        report = build_report(load_rows(db))
    finally:
        db.close()
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    json_path = output_dir / f"ah_forward_evidence_{tag}.json"
    md_path = output_dir / f"ah_forward_evidence_{tag}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    md_path.write_text(render_markdown(report))
    print(json.dumps({"counts": report["counts"], "written": [str(md_path), str(json_path)]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
