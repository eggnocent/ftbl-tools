"""Read-only evaluator for immutable Asian Handicap forward evidence."""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from backend.core.ah_settlement import HALF_LOSS, HALF_WIN, LOSS, PUSH, WIN
from backend.core.prediction.ah_margin_surface import TARGET_MATCHED_EXACT_SELECTOR_ARM
from backend.services.ah_forward_evaluation_service import (
    PRICE_AWARE_SELECTOR_ARM,
)


_SETTLEMENT_STAKE = {
    WIN: (1.0, 1.0),
    HALF_WIN: (0.5, 0.5),
    PUSH: (0.0, 0.0),
    HALF_LOSS: (0.0, 0.5),
    LOSS: (0.0, 1.0),
}
_PROMOTION_ARM = TARGET_MATCHED_EXACT_SELECTOR_ARM
_PRICE_AWARE_ARM = PRICE_AWARE_SELECTOR_ARM
_MIN_EXECUTABLE_ROWS = 200
_MIN_VALID_CLOSING_ROWS = 140
_MIN_EXECUTABLE_COVERAGE = 0.70
_BOOTSTRAP_ITERATIONS = 2_000


def _selection(row: Any) -> str:
    side = getattr(row, "side", "")
    line = float(getattr(row, "line", 0.0))
    return f"{side} {line:+.2f}" if line else f"{side} 0.00"


def _arm(row: Any) -> str:
    return str(getattr(row, "selector_arm", None) or "legacy_production")


def _direction_policy(row: Any) -> str:
    value = getattr(row, "direction_policy_version", None)
    return str(value).strip() if value is not None and str(value).strip() else "UNRECORDED_LEGACY"


def _debug(row: Any) -> dict[str, Any]:
    value = getattr(row, "entry_debug_json", None)
    return value if isinstance(value, dict) else {}


def _is_bet_decision(row: Any) -> bool:
    """No-bet diagnostics retain quote coverage but cannot enter performance."""
    return _debug(row).get("decision_status", "BET") == "BET"


def _version_counts(rows: list[Any], key: str, present) -> dict[str, int]:
    """Segment captured rows by a trust marker; unmarked rows are pre-fix legacy.

    `model_edge_capture_version` and `profit_units_version` are written at capture
    time.  Rows that predate the corresponding fix carry no marker, so exposing
    them as `UNVERSIONED` lets a reader exclude the pre-fix cohort instead of
    pooling incomparable evidence.
    """
    counts: Counter = Counter()
    for row in rows:
        if not present(row):
            continue
        counts[str(_debug(row).get(key) or "UNVERSIONED")] += 1
    return dict(sorted(counts.items()))


def _effective_cover_actual(outcome: str | None) -> float | None:
    """Map settlement to the same effective-cover scale as model_probability."""
    return {
        WIN: 1.0,
        HALF_WIN: 0.75,
        PUSH: 0.5,
        HALF_LOSS: 0.25,
        LOSS: 0.0,
    }.get(outcome)


def _brier_score(rows: list[Any]) -> float | None:
    values: list[float] = []
    for row in rows:
        probability = getattr(row, "model_probability", None)
        actual = _effective_cover_actual(getattr(row, "settlement_result", None))
        try:
            probability = float(probability)
        except (TypeError, ValueError):
            probability = None
        if probability is None or not 0.0 <= probability <= 1.0 or actual is None:
            continue
        values.append((probability - actual) ** 2)
    return sum(values) / len(values) if values else None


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
        if (
            getattr(row, "entry_status", None) == "VALID"
            and getattr(row, "entry_odds", None) is not None
            and _is_bet_decision(row)
        )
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
        "brier_effective_cover": _brier_score(executable),
        "effective_rate": won / risked if risked else None,
        "outcomes": {
            outcome: sum(1 for row in executable if getattr(row, "settlement_result", None) == outcome)
            for outcome in (WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS)
        },
    }


def _coverage(rows: list[Any]) -> dict[str, Any]:
    """Describe selector availability without treating un-settled rows as ROI."""
    valid = [row for row in rows if getattr(row, "entry_status", None) == "VALID"]
    debug_rows = [_debug(row) for row in rows]
    exclusion_reasons = Counter(
        str(reason)
        for debug in debug_rows
        for reason in (debug.get("best_bet_hard_exclusion_reasons") or [])
    )
    decision_roles = Counter(
        str(debug.get("decision_role", "PRODUCTION"))
        for debug in debug_rows
    )
    counterfactual_actions = Counter(
        str(debug["fwb_action"])
        for debug in debug_rows
        if debug.get("fwb_action")
    )
    decision_statuses = Counter(
        str(debug.get("decision_status", "BET"))
        for debug in debug_rows
    )
    snap_statuses = Counter(
        str(debug["snap_status"])
        for debug in debug_rows
        if debug.get("snap_status")
    )
    snap_policy_rejections = Counter()
    for debug in debug_rows:
        for reason, raw_count in (debug.get("snap_policy_rejections") or {}).items():
            try:
                count = max(0, int(raw_count))
            except (TypeError, ValueError):
                count = 1
            snap_policy_rejections[str(reason)] += count
    return {
        "rows": len(rows),
        "valid_entry_rows": len(valid),
        "missing_quote_rows": sum(
            1 for row in rows if getattr(row, "entry_status", None) == "MISSING_EXACT_QUOTE"
        ),
        "missing_allowed_quote_rows": sum(
            1 for row in rows if getattr(row, "entry_status", None) == "MISSING_ALLOWED_EXACT_QUOTE"
        ),
        "valid_closing_rows": sum(
            1 for row in valid if getattr(row, "closing_status", None) == "VALID"
        ),
        "settled_rows": sum(
            1 for row in valid if getattr(row, "settlement_status", None) == "SETTLED"
        ),
        "snapped_rows": sum(1 for debug in debug_rows if debug.get("was_snapped") is True),
        "shallow_fallback_rows": sum(
            1 for debug in debug_rows if debug.get("snap_fallback_used") is True
        ),
        "best_bet_selected_rows": sum(
            1 for debug in debug_rows if debug.get("best_bet_selected") is True
        ),
        "edge_metrics": sorted({
            str(debug.get("edge_metric"))
            for debug in debug_rows if debug.get("edge_metric")
        }),
        "hard_exclusion_reasons": dict(sorted(exclusion_reasons.items())),
        "decision_roles": dict(sorted(decision_roles.items())),
        "counterfactual_actions": dict(sorted(counterfactual_actions.items())),
        "decision_statuses": dict(sorted(decision_statuses.items())),
        "snap_statuses": dict(sorted(snap_statuses.items())),
        "snap_policy_rejections": dict(sorted(snap_policy_rejections.items())),
        "price_aware_outside_production_depth_cap_rows": sum(
            1 for debug in debug_rows
            if debug.get("price_aware_outside_production_depth_cap") is True
        ),
        "model_edge_capture_versions": _version_counts(
            rows, "model_edge_capture_version",
            lambda row: getattr(row, "model_edge", None) is not None,
        ),
        "profit_units_versions": _version_counts(
            rows, "profit_units_version",
            lambda row: getattr(row, "profit_units", None) is not None,
        ),
    }


def _valid_settled_by_match(rows: list[Any], arm: str) -> dict[int, Any]:
    result: dict[int, Any] = {}
    for row in rows:
        if (
            _arm(row) != arm
            or getattr(row, "entry_status", None) != "VALID"
            or getattr(row, "settlement_status", None) != "SETTLED"
            or getattr(row, "entry_odds", None) is None
            or not _is_bet_decision(row)
        ):
            continue
        try:
            match_id = int(getattr(row, "match_id", None))
        except (TypeError, ValueError):
            continue
        result.setdefault(match_id, row)
    return result


def _bootstrap_lower_bound(values: list[float]) -> float | None:
    """Deterministic paired-bootstrap 95% lower bound for a mean delta."""
    if not values:
        return None
    rng = random.Random(20260809)
    size = len(values)
    means = [
        sum(values[rng.randrange(size)] for _ in range(size)) / size
        for _ in range(_BOOTSTRAP_ITERATIONS)
    ]
    means.sort()
    return means[max(0, int(0.025 * len(means)) - 1)]


def _paired_selector_comparison(rows: list[Any]) -> dict[str, Any]:
    """Compare the production and price-aware arms on identical fixtures only."""
    production = _valid_settled_by_match(rows, _PROMOTION_ARM)
    candidate = _valid_settled_by_match(rows, _PRICE_AWARE_ARM)
    shared_ids = sorted(set(production) & set(candidate))
    paired = [(production[match_id], candidate[match_id]) for match_id in shared_ids]
    profit_deltas = [
        float(candidate_row.profit_units) - float(production_row.profit_units)
        for production_row, candidate_row in paired
        if production_row.profit_units is not None and candidate_row.profit_units is not None
    ]
    clv_deltas = [
        float(candidate_row.clv) - float(production_row.clv)
        for production_row, candidate_row in paired
        if production_row.clv is not None and candidate_row.clv is not None
    ]
    changed_contracts = sum(
        1
        for production_row, candidate_row in paired
        if (
            getattr(production_row, "side", None) != getattr(candidate_row, "side", None)
            or float(getattr(production_row, "line", 0.0)) != float(getattr(candidate_row, "line", 0.0))
        )
    )
    return {
        "baseline_arm": _PROMOTION_ARM,
        "candidate_arm": _PRICE_AWARE_ARM,
        "paired_settled_rows": len(paired),
        "changed_contract_rows": changed_contracts,
        "profit_delta_mean": sum(profit_deltas) / len(profit_deltas) if profit_deltas else None,
        "profit_delta_lower_95": _bootstrap_lower_bound(profit_deltas),
        "clv_delta_mean": sum(clv_deltas) / len(clv_deltas) if clv_deltas else None,
        "clv_delta_lower_95": _bootstrap_lower_bound(clv_deltas),
    }


def build_report(rows: Iterable[Any]) -> dict[str, Any]:
    rows = list(rows)
    metric_rows, duplicate_valid_match_arms = _unique_metric_rows(rows)
    valid_entries = [row for row in metric_rows if getattr(row, "entry_status", None) == "VALID"]
    settled = [row for row in metric_rows if getattr(row, "settlement_status", None) == "SETTLED"]
    executable_settled = [
        row for row in settled
        if (
            getattr(row, "entry_status", None) == "VALID"
            and getattr(row, "entry_odds", None) is not None
            and _is_bet_decision(row)
        )
    ]
    by_selection: dict[str, list[Any]] = defaultdict(list)
    by_arm: dict[str, list[Any]] = defaultdict(list)
    by_arm_policy: dict[str, dict[str, list[Any]]] = defaultdict(lambda: defaultdict(list))
    policy_coverage_by_arm: dict[str, Counter[str]] = defaultdict(Counter)
    coverage_by_arm: dict[str, list[Any]] = defaultdict(list)
    for row in metric_rows:
        coverage_by_arm[_arm(row)].append(row)
        policy_coverage_by_arm[_arm(row)][_direction_policy(row)] += 1
    for row in executable_settled:
        by_selection[_selection(row)].append(row)
        by_arm[_arm(row)].append(row)
        by_arm_policy[_arm(row)][_direction_policy(row)].append(row)
    production_rows = list(_valid_settled_by_match(metric_rows, _PROMOTION_ARM).values())
    price_aware_rows = list(_valid_settled_by_match(metric_rows, _PRICE_AWARE_ARM).values())
    production_close_rows = [row for row in production_rows if getattr(row, "clv", None) is not None]
    price_aware_close_rows = [row for row in price_aware_rows if getattr(row, "clv", None) is not None]
    production_coverage = _coverage(coverage_by_arm.get(_PROMOTION_ARM, []))
    price_aware_coverage = _coverage(coverage_by_arm.get(_PRICE_AWARE_ARM, []))
    comparison = _paired_selector_comparison(metric_rows)
    production_coverage_rate = (
        production_coverage["valid_entry_rows"] / production_coverage["rows"]
        if production_coverage["rows"] else 0.0
    )
    price_aware_coverage_rate = (
        price_aware_coverage["valid_entry_rows"] / price_aware_coverage["rows"]
        if price_aware_coverage["rows"] else 0.0
    )
    promotion_eligible = (
        not duplicate_valid_match_arms
        and len(production_rows) >= _MIN_EXECUTABLE_ROWS
        and len(price_aware_rows) >= _MIN_EXECUTABLE_ROWS
        and len(production_close_rows) >= _MIN_VALID_CLOSING_ROWS
        and len(price_aware_close_rows) >= _MIN_VALID_CLOSING_ROWS
        and production_coverage_rate >= _MIN_EXECUTABLE_COVERAGE
        and price_aware_coverage_rate >= _MIN_EXECUTABLE_COVERAGE
        and comparison["profit_delta_lower_95"] is not None
        and comparison["profit_delta_lower_95"] >= 0.0
        and comparison["clv_delta_lower_95"] is not None
        and comparison["clv_delta_lower_95"] >= 0.0
    )
    if duplicate_valid_match_arms:
        promotion_reason = "DUPLICATE_VALID_MATCH_ARM"
    elif len(production_rows) < _MIN_EXECUTABLE_ROWS:
        promotion_reason = "INSUFFICIENT_EXECUTABLE_SAMPLE"
    elif len(price_aware_rows) < _MIN_EXECUTABLE_ROWS:
        promotion_reason = "INSUFFICIENT_PRICE_AWARE_SAMPLE"
    elif len(production_close_rows) < _MIN_VALID_CLOSING_ROWS:
        promotion_reason = "INSUFFICIENT_VALID_CLOSING_SAMPLE"
    elif len(price_aware_close_rows) < _MIN_VALID_CLOSING_ROWS:
        promotion_reason = "INSUFFICIENT_PRICE_AWARE_CLOSING_SAMPLE"
    elif production_coverage_rate < _MIN_EXECUTABLE_COVERAGE:
        promotion_reason = "INSUFFICIENT_PRODUCTION_EXECUTABLE_COVERAGE"
    elif price_aware_coverage_rate < _MIN_EXECUTABLE_COVERAGE:
        promotion_reason = "INSUFFICIENT_PRICE_AWARE_EXECUTABLE_COVERAGE"
    elif comparison["profit_delta_lower_95"] is None or comparison["profit_delta_lower_95"] < 0.0:
        promotion_reason = "PRICE_AWARE_PROFIT_NOT_NONINFERIOR"
    elif comparison["clv_delta_lower_95"] is None or comparison["clv_delta_lower_95"] < 0.0:
        promotion_reason = "PRICE_AWARE_CLV_NOT_NONINFERIOR"
    else:
        promotion_reason = "MANUAL_REVIEW_REQUIRED"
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
        "by_arm_and_direction_policy_version": {
            arm: {policy: _summary(group) for policy, group in sorted(policies.items())}
            for arm, policies in sorted(by_arm_policy.items())
        },
        "direction_policy_version_coverage_by_arm": {
            arm: dict(sorted(counts.items()))
            for arm, counts in sorted(policy_coverage_by_arm.items())
        },
        "coverage_by_arm": {key: _coverage(value) for key, value in sorted(coverage_by_arm.items())},
        "price_aware_comparison": comparison,
        "integrity": {
            "duplicate_valid_match_arms": duplicate_valid_match_arms,
            "discarded_duplicate_valid_rows": sum(item["count"] - 1 for item in duplicate_valid_match_arms),
        },
    }
    report["promotion_gate"] = {
        "eligible": promotion_eligible,
        "reason": promotion_reason,
        "arm": _PRICE_AWARE_ARM,
        "executable_rows": len(production_rows),
        "valid_closing_rows": len(production_close_rows),
        "price_aware_executable_rows": len(price_aware_rows),
        "price_aware_valid_closing_rows": len(price_aware_close_rows),
        "production_executable_coverage": production_coverage_rate,
        "price_aware_executable_coverage": price_aware_coverage_rate,
        "minimum_executable_rows": _MIN_EXECUTABLE_ROWS,
        "minimum_valid_closing_rows": _MIN_VALID_CLOSING_ROWS,
        "minimum_executable_coverage": _MIN_EXECUTABLE_COVERAGE,
        "automatic_cutover": False,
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
        f"- Effective-cover Brier: **{overall['brier_effective_cover'] if overall['brier_effective_cover'] is not None else '—'}**",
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
        "| Arm | N | ROI | CLV | Brier | Effective |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    for arm, metrics in report["by_arm"].items():
        fmt = lambda value: "—" if value is None else f"{value:.4f}"
        lines.append(
            f"| {arm} | {metrics['n']} | {fmt(metrics['roi'])} | "
            f"{fmt(metrics['clv_mean'])} | {fmt(metrics['brier_effective_cover'])} | "
            f"{fmt(metrics['effective_rate'])} |"
        )
    lines.extend([
        "",
        "## Frozen Direction Policy Cohorts",
        "",
        "Historical entries without a frozen version remain `UNRECORDED_LEGACY`; no Prediction join is used.",
        "",
        "| Arm | Direction policy | Rows | Executable settled | ROI | Effective |",
        "|---|---|---:|---:|---:|---:|",
    ])
    for arm, versions in report["direction_policy_version_coverage_by_arm"].items():
        for version, row_count in versions.items():
            metrics = report["by_arm_and_direction_policy_version"].get(arm, {}).get(version)
            fmt = lambda value: "—" if value is None else f"{value:.4f}"
            lines.append(
                f"| {arm} | {version} | {row_count} | {metrics['n'] if metrics else 0} | "
                f"{fmt(metrics['roi'] if metrics else None)} | "
                f"{fmt(metrics['effective_rate'] if metrics else None)} |"
            )
    lines.extend([
        "",
        "## Selector Coverage",
        "",
        "| Arm | Rows | Valid entry | Missing exact | Missing allowed | Shallow fallback | AH as Best Bet |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ])
    for arm, coverage in report["coverage_by_arm"].items():
        lines.append(
            f"| {arm} | {coverage['rows']} | {coverage['valid_entry_rows']} | "
            f"{coverage['missing_quote_rows']} | {coverage['missing_allowed_quote_rows']} | "
            f"{coverage['shallow_fallback_rows']} | "
            f"{coverage['best_bet_selected_rows']} |"
        )
        if coverage["hard_exclusion_reasons"]:
            reasons = ", ".join(
                f"{reason}={count}"
                for reason, count in coverage["hard_exclusion_reasons"].items()
            )
            lines.append(f"  - `{arm}` hard exclusions: {reasons}")
        if coverage["decision_roles"]:
            roles = ", ".join(
                f"{role}={count}"
                for role, count in coverage["decision_roles"].items()
            )
            lines.append(f"  - `{arm}` decision roles: {roles}")
        if coverage["decision_statuses"]:
            statuses = ", ".join(
                f"{status}={count}"
                for status, count in coverage["decision_statuses"].items()
            )
            lines.append(f"  - `{arm}` decision statuses: {statuses}")
        if coverage["counterfactual_actions"]:
            actions = ", ".join(
                f"{action}={count}"
                for action, count in coverage["counterfactual_actions"].items()
            )
            lines.append(f"  - `{arm}` FwB actions: {actions}")
        if coverage["snap_statuses"]:
            statuses = ", ".join(
                f"{status}={count}"
                for status, count in coverage["snap_statuses"].items()
            )
            lines.append(f"  - `{arm}` snap statuses: {statuses}")
        if coverage["snap_policy_rejections"]:
            rejections = ", ".join(
                f"{reason}={count}"
                for reason, count in coverage["snap_policy_rejections"].items()
            )
            lines.append(f"  - `{arm}` snap policy rejections: {rejections}")
        if coverage["price_aware_outside_production_depth_cap_rows"]:
            lines.append(
                f"  - `{arm}` price-aware candidates outside production depth cap: "
                f"{coverage['price_aware_outside_production_depth_cap_rows']}"
            )
    comparison = report["price_aware_comparison"]
    fmt = lambda value: "—" if value is None else f"{value:.4f}"
    lines.extend([
        "",
        "## Price-aware Comparison",
        "",
        "| Paired settled | Changed contract | Mean profit Δ | Profit Δ lower 95% | Mean CLV Δ | CLV Δ lower 95% |",
        "|---:|---:|---:|---:|---:|---:|",
        (
            f"| {comparison['paired_settled_rows']} | {comparison['changed_contract_rows']} | "
            f"{fmt(comparison['profit_delta_mean'])} | {fmt(comparison['profit_delta_lower_95'])} | "
            f"{fmt(comparison['clv_delta_mean'])} | {fmt(comparison['clv_delta_lower_95'])} |"
        ),
        "",
        "Promotion remains a manual decision; this report never changes the production selector.",
    ])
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
