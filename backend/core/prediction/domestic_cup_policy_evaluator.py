"""Conservative forward-evidence gates for domestic-cup rollout authority."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
import math
import random
from typing import Any, Iterable, Mapping


PRIMARY_METRICS = ("poisson_nll", "brier_1x2")
SECONDARY_METRICS = (
    "goal_mae",
    "log_loss_1x2",
    "brier_btts",
    "brier_over25",
)
MIN_SETTLED = {"strength": 100, "match_state": 150, "joint": 150}
MIN_FACTOR_SETTLED = 30
MIN_COMPETITIONS = 3
MAX_COMPETITION_SHARE = 0.60
MAX_SECONDARY_REGRESSION = 0.02
MAX_SUBGROUP_REGRESSION = 0.05
MIN_SUBGROUP = 20


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else math.nan


def _quantile(values: list[float], probability: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return math.nan
    position = (len(ordered) - 1) * probability
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _metric_pair(row: Mapping[str, Any], component: str) -> tuple[dict, dict] | None:
    metrics = dict(row.get("metrics") or {})
    control = metrics.get("control")
    candidate = metrics.get(component)
    if not isinstance(control, Mapping) or not isinstance(candidate, Mapping):
        return None
    required = {*PRIMARY_METRICS, *SECONDARY_METRICS}
    try:
        parsed_control = {key: float(control[key]) for key in required}
        parsed_candidate = {key: float(candidate[key]) for key in required}
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in (
        *parsed_control.values(), *parsed_candidate.values(),
    )):
        return None
    return parsed_control, parsed_candidate


def _bootstrap_ci(
    pairs: list[tuple[dict, dict]],
    metric: str,
    *,
    samples: int,
    random_seed: int,
) -> tuple[float, float]:
    rng = random.Random(f"{random_seed}:{metric}:{len(pairs)}")
    deltas: list[float] = []
    for _ in range(max(100, int(samples))):
        drawn = [pairs[rng.randrange(len(pairs))] for _ in pairs]
        deltas.append(_mean([
            candidate[metric] - control[metric]
            for control, candidate in drawn
        ]))
    return (
        round(_quantile(deltas, 0.025), 6),
        round(_quantile(deltas, 0.975), 6),
    )


def _relative_regression(control: float, candidate: float) -> float:
    if control == 0:
        return 0.0 if candidate <= 0 else math.inf
    return (candidate - control) / abs(control)


def _factor_values(row: Mapping[str, Any], component: str) -> list[str]:
    if component not in {"match_state", "joint"}:
        return []
    state = dict(row.get("match_state") or {})
    return [
        f"tie_state:{state.get('tie_state') or 'UNKNOWN'}",
        f"venue_mode:{state.get('venue_mode') or 'UNKNOWN'}",
    ]


def _subgroups(row: Mapping[str, Any], component: str) -> list[str]:
    groups = [f"competition:{row.get('competition_key') or 'UNKNOWN'}"]
    if component in {"strength", "joint"}:
        scope = dict(row.get("input_scope") or {})
        home = dict(scope.get("home") or {})
        away = dict(scope.get("away") or {})
        try:
            gap = abs(int(home["pyramid_level"]) - int(away["pyramid_level"]))
        except (KeyError, TypeError, ValueError):
            gap = "UNKNOWN"
        groups.append(f"division_gap:{gap}")
    groups.extend(_factor_values(row, component))
    return groups


def _forward_pit_eligible(row: Mapping[str, Any], component: str) -> bool:
    scope = dict(row.get("input_scope") or {})
    state = dict(row.get("match_state") or {})
    strength_ready = bool(
        scope.get("domestic_cup") is True
        and str(scope.get("mode") or "").casefold() == "active"
        and scope.get("evidence_mode") == "FORWARD_PIT"
        and dict(scope.get("home") or {}).get("scope_source") == "PARENT_LEAGUE"
        and dict(scope.get("away") or {}).get("scope_source") == "PARENT_LEAGUE"
    )
    state_ready = bool(
        state.get("evidence_mode") == "FORWARD_PIT"
        and state.get("resolution_status") == "READY"
    )
    return {
        "strength": strength_ready,
        "match_state": state_ready,
        "joint": strength_ready and state_ready,
    }[component]


def _component_report(
    rows: list[Mapping[str, Any]],
    component: str,
    *,
    bootstrap_samples: int,
    random_seed: int,
    minimum_settled: int | None = None,
) -> dict[str, Any]:
    eligible_rows: list[Mapping[str, Any]] = []
    pairs: list[tuple[dict, dict]] = []
    rejected_non_forward = 0
    for row in rows:
        pair = _metric_pair(row, component)
        if pair is None:
            continue
        if row.get("is_pre_kickoff", True) is not True:
            continue
        if row.get("production_boundary_violation") is True:
            continue
        if not _forward_pit_eligible(row, component):
            rejected_non_forward += 1
            continue
        eligible_rows.append(row)
        pairs.append(pair)

    reasons: list[str] = []
    minimum = int(minimum_settled or MIN_SETTLED[component])
    if len(pairs) < minimum:
        reasons.append("FORWARD_SAMPLE_GATE_FAILED")
    if rejected_non_forward and not pairs:
        reasons.append("FORWARD_PIT_SCOPE_GATE_FAILED")

    competitions = Counter(
        str(row.get("competition_key") or "UNKNOWN") for row in eligible_rows
    )
    largest_share = (
        max(competitions.values()) / len(eligible_rows) if eligible_rows else 1.0
    )
    coverage_passed = (
        len(competitions) >= MIN_COMPETITIONS
        and largest_share <= MAX_COMPETITION_SHARE
    )
    if not coverage_passed:
        reasons.append("COMPETITION_COVERAGE_GATE_FAILED")

    factor_counts = Counter(
        factor
        for row in eligible_rows
        for factor in _factor_values(row, component)
    )
    factor_passed = (
        True
        if component == "strength"
        else bool(factor_counts)
        and all(count >= MIN_FACTOR_SETTLED for count in factor_counts.values())
        and not any(key.endswith(":UNKNOWN") for key in factor_counts)
    )
    if not factor_passed:
        reasons.append("FACTOR_SAMPLE_GATE_FAILED")

    bootstrap_ci: dict[str, tuple[float, float]] = {}
    if pairs:
        bootstrap_ci = {
            metric: _bootstrap_ci(
                pairs,
                metric,
                samples=bootstrap_samples,
                random_seed=random_seed,
            )
            for metric in PRIMARY_METRICS
        }
    primary_passed = bool(bootstrap_ci) and all(
        interval[1] <= 0.0 for interval in bootstrap_ci.values()
    )
    if not primary_passed:
        reasons.append("PRIMARY_METRIC_CI_NOT_SAFE")

    averages: dict[str, dict[str, float | None]] = {
        "control": {}, "candidate": {},
    }
    for metric in (*PRIMARY_METRICS, *SECONDARY_METRICS):
        averages["control"][metric] = round(_mean([
            control[metric] for control, _ in pairs
        ]), 6) if pairs else None
        averages["candidate"][metric] = round(_mean([
            candidate[metric] for _, candidate in pairs
        ]), 6) if pairs else None
    secondary_regression = {
        metric: round(_relative_regression(
            averages["control"][metric], averages["candidate"][metric]
        ), 6)
        for metric in SECONDARY_METRICS
        if pairs
    }
    secondary_passed = bool(pairs) and all(
        value <= MAX_SECONDARY_REGRESSION
        for value in secondary_regression.values()
    )
    if not secondary_passed:
        reasons.append("SECONDARY_METRIC_REGRESSION")

    grouped: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    for row, pair in zip(eligible_rows, pairs):
        for key in _subgroups(row, component):
            grouped[key].append(pair)
    subgroup_regressions: dict[str, dict[str, float]] = {}
    subgroup_passed = True
    for key, group_pairs in sorted(grouped.items()):
        if len(group_pairs) < MIN_SUBGROUP:
            continue
        values = {
            metric: round(_relative_regression(
                _mean([control[metric] for control, _ in group_pairs]),
                _mean([candidate[metric] for _, candidate in group_pairs]),
            ), 6)
            for metric in PRIMARY_METRICS
        }
        subgroup_regressions[key] = values
        if any(value > MAX_SUBGROUP_REGRESSION for value in values.values()):
            subgroup_passed = False
    if not subgroup_passed:
        reasons.append("SUBGROUP_REGRESSION")

    eligible = not reasons
    return {
        "component": component,
        "settled_snapshots": len(pairs),
        "rejected_non_forward": rejected_non_forward,
        "minimum_settled": minimum,
        "eligible_for_canary": eligible,
        "reason_codes": list(dict.fromkeys(reasons)),
        "competition_gate": {
            "passed": coverage_passed,
            "competitions": dict(sorted(competitions.items())),
            "largest_share": round(largest_share, 6),
            "minimum_competitions": MIN_COMPETITIONS,
            "maximum_share": MAX_COMPETITION_SHARE,
        },
        "factor_gate": {
            "passed": factor_passed,
            "counts": dict(sorted(factor_counts.items())),
            "minimum_per_factor": MIN_FACTOR_SETTLED,
        },
        "bootstrap_ci95": bootstrap_ci,
        "averages": averages,
        "secondary_regression": secondary_regression,
        "subgroup_regressions": subgroup_regressions,
    }


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _full_gate(
    rows: list[Mapping[str, Any]],
    component: str,
    *,
    bootstrap_samples: int,
    random_seed: int,
) -> dict[str, Any]:
    arm = {
        "strength": "STRENGTH",
        "match_state": "MATCH_STATE",
        "joint": "JOINT",
    }[component]
    treated = [row for row in rows if row.get("effective_arm") == arm]
    metrics = _component_report(
        treated,
        component,
        bootstrap_samples=bootstrap_samples,
        random_seed=random_seed + 101,
        minimum_settled=100,
    )
    dates = sorted(
        value
        for row in treated
        if (value := _as_datetime(row.get("captured_at"))) is not None
    )
    duration_days = (
        (dates[-1] - dates[0]).total_seconds() / 86400.0
        if len(dates) >= 2 else 0.0
    )
    no_kill = not any(row.get("automatic_kill") is True for row in treated)
    reasons = list(metrics["reason_codes"])
    if duration_days < 14.0:
        reasons.append("CANARY_DURATION_GATE_FAILED")
    if not no_kill:
        reasons.append("CANARY_KILL_EVENT_PRESENT")
    return {
        "eligible_for_full": not reasons,
        "reason_codes": list(dict.fromkeys(reasons)),
        "settled_canary_decisions": metrics["settled_snapshots"],
        "minimum_settled_canary": 100,
        "duration_days": round(duration_days, 3),
        "minimum_duration_days": 14,
        "competition_gate": metrics["competition_gate"],
        "factor_gate": metrics["factor_gate"],
        "bootstrap_ci95": metrics["bootstrap_ci95"],
        "secondary_regression": metrics["secondary_regression"],
        "subgroup_regressions": metrics["subgroup_regressions"],
        "automatic_kill_free": no_kill,
    }


def evaluate_policy_evidence(
    rows: Iterable[Mapping[str, Any]],
    *,
    bootstrap_samples: int = 2000,
    random_seed: int = 20260826,
) -> dict[str, Any]:
    """Evaluate strength, match-state, and joint forward candidates."""
    frozen = [dict(row) for row in rows]
    components = {
        component: _component_report(
            frozen,
            component,
            bootstrap_samples=bootstrap_samples,
            random_seed=random_seed,
        )
        for component in ("strength", "match_state", "joint")
    }
    for component, report in components.items():
        full_gate = _full_gate(
            frozen,
            component,
            bootstrap_samples=bootstrap_samples,
            random_seed=random_seed,
        )
        report["full_gate"] = full_gate
        report["eligible_for_full"] = full_gate["eligible_for_full"]
    if components["joint"]["eligible_for_canary"] and not (
        components["strength"]["eligible_for_canary"]
        and components["match_state"]["eligible_for_canary"]
    ):
        components["joint"]["eligible_for_canary"] = False
        components["joint"]["reason_codes"].append(
            "INDIVIDUAL_COMPONENT_GATES_REQUIRED"
        )
    ready = [
        key for key, value in components.items()
        if value["eligible_for_canary"]
    ]
    return {
        "status": "CANARY_READY" if ready else "INSUFFICIENT_FORWARD_EVIDENCE",
        "forward_rows": len(frozen),
        "eligible_components": ready,
        "components": components,
        "gate_version": "domestic_cup_conservative_gate_v1",
    }


__all__ = (
    "evaluate_policy_evidence",
)
