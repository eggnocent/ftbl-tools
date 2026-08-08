"""Read-only audit of Asian Handicap odds/edge persistence.

This complements ``audit_ah_settlement``.  It does not claim ROI: it checks
whether the selected line, reasoning edge, persisted derived fields, and odds
snapshot still describe the same decision.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.tools.audit_ah_settlement import load_audit_rows


_REASONING = re.compile(
    r"side=(Home|Away)\s+line=([+-]?\d+(?:\.\d+)?)\s+"
    r"model=([+-]?\d+(?:\.\d+)?)%\s+vs\s+implied=([+-]?\d+(?:\.\d+)?)%"
    r".*?edge=([+-]?\d+(?:\.\d+)?)%"
)
_TOLERANCE_PP = 0.11


def audit_odds_row(row: dict[str, Any]) -> dict[str, Any]:
    """Annotate one settlement row with odds/edge consistency states."""

    result = dict(row)
    reasoning = str(row.get("reasoning") or "")
    match = _REASONING.search(reasoning)
    snapshot = None
    raw_snapshot = row.get("odds_at_prediction")
    if isinstance(raw_snapshot, str):
        try:
            snapshot = json.loads(raw_snapshot)
        except (TypeError, json.JSONDecodeError):
            snapshot = None
    elif isinstance(raw_snapshot, dict):
        snapshot = raw_snapshot

    # The settlement row deliberately keeps only a boolean snapshot marker.  The
    # odds audit needs the raw snapshot too, so callers can inject it without
    # changing the settlement report contract.
    spreads = snapshot.get("spreads") if isinstance(snapshot, dict) else None
    result.update(
        {
            "reasoning_parseable": bool(match),
            "no_odds_policy": "[AH-no-odds" in reasoning,
            "reasoning_model_pct": None,
            "reasoning_implied_pct": None,
            "reasoning_edge_pct": None,
            "reasoning_edge_arithmetic_ok": None,
            "snapshot_main_line": None,
            "selected_home_perspective_line": None,
            "snapshot_selected_line_match": None,
            "entry_quote_reconstructible": False,
            "derived_field_status": "missing",
            "odds_snapshot": snapshot,
        }
    )

    if match:
        side, line, model, implied, edge = match.groups()
        line = float(line)
        model, implied, edge = float(model), float(implied), float(edge)
        result.update(
            {
                "reasoning_model_pct": model,
                "reasoning_implied_pct": implied,
                "reasoning_edge_pct": edge,
                "reasoning_edge_arithmetic_ok": abs(model - implied - edge) <= _TOLERANCE_PP
                or (result["no_odds_policy"] and edge == 0.0 and implied == 50.0),
                "selected_home_perspective_line": line if side == "Home" else -line,
            }
        )

        if isinstance(spreads, dict) and spreads.get("line") is not None:
            snapshot_line = float(spreads["line"])
            result["snapshot_main_line"] = snapshot_line
            result["snapshot_selected_line_match"] = abs(
                snapshot_line - result["selected_home_perspective_line"]
            ) <= 0.01
            # Prediction.odds_at_prediction stores implied fields and line, but
            # not selected-line raw odds or the full spreads ladder. Therefore a
            # true entry quote cannot be reconstructed from this field alone.
            result["entry_quote_reconstructible"] = all(
                key in spreads for key in ("home", "away")
            ) and bool(result["snapshot_selected_line_match"])

    stored_implied = row.get("market_implied_prob")
    stored_edge = row.get("value_bet_edge")
    if stored_implied is not None or stored_edge is not None:
        result["derived_field_status"] = "consistent"
        if match:
            if stored_implied is not None and abs(float(stored_implied) * 100 - float(match.group(4))) > _TOLERANCE_PP:
                result["derived_field_status"] = "implied_stale"
            if stored_edge is not None and abs(float(stored_edge) * 100 - float(match.group(5))) > _TOLERANCE_PP:
                result["derived_field_status"] = (
                    "edge_and_implied_stale"
                    if result["derived_field_status"] == "implied_stale"
                    else "edge_stale"
                )
    return result


def build_report(settlement_report: dict[str, Any]) -> dict[str, Any]:
    rows = [audit_odds_row(row) for row in settlement_report["rows"]]
    status = Counter(row["derived_field_status"] for row in rows)
    reasoning = Counter()
    for row in rows:
        if not row["reasoning_parseable"]:
            reasoning["unparseable"] += 1
        elif row["no_odds_policy"]:
            reasoning["no_odds_policy"] += 1
        elif row["reasoning_edge_arithmetic_ok"]:
            reasoning["real_edge_arithmetic_ok"] += 1
        else:
            reasoning["real_edge_arithmetic_mismatch"] += 1

    snapshot = Counter()
    for row in rows:
        if row["snapshot_main_line"] is None:
            snapshot["no_spreads_snapshot"] += 1
        elif row["snapshot_selected_line_match"]:
            snapshot["main_line_equals_selected"] += 1
        else:
            snapshot["main_line_differs_from_selected"] += 1
        if row["entry_quote_reconstructible"]:
            snapshot["entry_quote_reconstructible"] += 1

    field_mismatches = [
        row
        for row in rows
        if row["derived_field_status"] not in ("missing", "consistent")
    ]
    return {
        "metadata": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": "reports/ah_settlement_audit_*.json",
            "scope": "valid persisted Asian Handicap predictions",
            "roi_included": False,
            "tolerance_percentage_points": _TOLERANCE_PP,
        },
        "counts": {
            "valid_predictions": len(rows),
            "reasoning": dict(reasoning),
            "snapshot": dict(snapshot),
            "derived_fields": dict(status),
            "field_mismatch_rows": len(field_mismatches),
        },
        "field_mismatch_rows": field_mismatches,
        "rows": rows,
    }


def render_markdown(report: dict[str, Any]) -> str:
    counts = report["counts"]
    lines = [
        "# Asian Handicap Odds/Edge Audit",
        "",
        f"Generated: `{report['metadata']['generated_at']}`",
        "",
        "## Findings",
        "",
        f"- Valid predictions: **{counts['valid_predictions']}**",
        f"- Reasoning parseable: **{sum(v for k, v in counts['reasoning'].items() if k != 'unparseable')}**",
        f"- Real-edge arithmetic mismatches: **{counts['reasoning'].get('real_edge_arithmetic_mismatch', 0)}**",
        f"- No-odds policy rows: **{counts['reasoning'].get('no_odds_policy', 0)}**",
        f"- Snapshot main line differs from selected line: **{counts['snapshot'].get('main_line_differs_from_selected', 0)}**",
        f"- Reconstructible selected-line entry quotes: **{counts['snapshot'].get('entry_quote_reconstructible', 0)}**",
        f"- Derived-field mismatch rows: **{counts['field_mismatch_rows']}**",
        "",
        "## Reasoning Status",
        "",
        "| Status | Count |",
        "|---|---:|",
    ]
    for key, value in sorted(counts["reasoning"].items()):
        lines.append(f"| {key} | {value} |")
    lines.extend(
        [
            "",
            "## Snapshot Status",
            "",
            "| Status | Count |",
            "|---|---:|",
        ]
    )
    for key, value in sorted(counts["snapshot"].items()):
        lines.append(f"| {key} | {value} |")
    lines.extend(
        [
            "",
            "## Interpretation",
            "",
            "- `odds_at_prediction` currently stores the main spread line and implied fields, not the selected-line raw quote or full spread ladder.",
            "- A reasoning edge can therefore exist without a reconstructible entry price.",
            "- Derived-field mismatches indicate that stored edge/implied values may have been recomputed from a later odds snapshot or are legacy residue.",
            "- This report is diagnostic only; it does not modify predictions or odds.",
            "",
        ]
    )
    if report["field_mismatch_rows"]:
        def _stored_pct(value: Any) -> str:
            return "—" if value is None else f"{float(value) * 100:.1f}%"

        lines.extend(
            [
                "## Derived-Field Mismatches",
                "",
                "| Prediction | Selection | Status | Reasoning edge | Stored edge | Reasoning implied | Stored implied |",
                "|---:|---|---|---:|---:|---:|---:|",
            ]
        )
        for row in report["field_mismatch_rows"]:
            lines.append(
                f"| {row['prediction_id']} | {row['selection']} | {row['derived_field_status']} | "
                f"{row['reasoning_edge_pct']}% | "
                f"{_stored_pct(row.get('value_bet_edge'))} | "
                f"{row['reasoning_implied_pct']}% | "
                f"{_stored_pct(row.get('market_implied_prob'))} |"
            )
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only AH odds/edge audit")
    parser.add_argument("--settlement-json", required=True)
    parser.add_argument("--output-dir", default="reports")
    args = parser.parse_args(argv)

    settlement_path = Path(args.settlement_json)
    settlement_report = json.loads(settlement_path.read_text())
    report = build_report(settlement_report)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    date_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    json_path = output_dir / f"ah_odds_edge_audit_{date_tag}.json"
    markdown_path = output_dir / f"ah_odds_edge_audit_{date_tag}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    markdown_path.write_text(render_markdown(report))
    print(json.dumps({"counts": report["counts"], "written": [str(markdown_path), str(json_path)]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
