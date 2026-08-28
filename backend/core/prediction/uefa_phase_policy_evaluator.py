"""Conservative forward-evidence gates for UEFA Phase-5 rollout."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
import math
import random
from typing import Any, Iterable, Mapping

from backend.core.prediction.uefa_phase_rollout import phase_family


PRIMARY_METRICS = ("poisson_nll", "brier_1x2")
SECONDARY_METRICS = (
    "goal_mae", "log_loss_1x2", "brier_btts", "brier_over_2_5",
)
MIN_PAIRED_SETTLED = 150
MIN_CANARY_SETTLED = 30
MIN_CANARY_DAYS = 14.0
MIN_PER_COMPETITION = 30
MIN_PER_PHASE_FAMILY = 30
MIN_SUBGROUP = 20
MAX_SECONDARY_REGRESSION = 0.02
MAX_SUBGROUP_REGRESSION = 0.05


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else math.nan


def _quantile(values: list[float], probability: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return math.nan
    position = (len(ordered) - 1) * probability
    low, high = int(math.floor(position)), int(math.ceil(position))
    if low == high:
        return ordered[low]
    weight = position - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _metric_pair(row: Mapping[str, Any]) -> tuple[dict[str, float], dict[str, float]] | None:
    metrics = dict(row.get("metrics") or {})
    control, phase = metrics.get("control"), metrics.get("phase")
    if not isinstance(control, Mapping) or not isinstance(phase, Mapping):
        return None
    required = {*PRIMARY_METRICS, *SECONDARY_METRICS}
    try:
        left = {key: float(control[key]) for key in required}
        right = {key: float(phase[key]) for key in required}
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in (*left.values(), *right.values())):
        return None
    return left, right


def _bootstrap_ci(
    pairs: list[tuple[dict[str, float], dict[str, float]]],
    metric: str,
    *,
    samples: int,
    random_seed: int,
) -> tuple[float, float]:
    rng = random.Random(f"uefa:{random_seed}:{metric}:{len(pairs)}")
    deltas: list[float] = []
    for _ in range(max(100, int(samples))):
        draw = [pairs[rng.randrange(len(pairs))] for _ in pairs]
        deltas.append(_mean([
            phase[metric] - control[metric] for control, phase in draw
        ]))
    return (
        round(_quantile(deltas, 0.025), 6),
        round(_quantile(deltas, 0.975), 6),
    )


def _relative_regression(control: float, candidate: float) -> float:
    if control == 0:
        return 0.0 if candidate <= 0 else math.inf
    return (candidate - control) / abs(control)


def _row_phase_family(row: Mapping[str, Any]) -> str:
    explicit = str(row.get("phase_family") or "").upper()
    return explicit or phase_family(dict(row.get("match_state") or {}))


def _subgroups(row: Mapping[str, Any]) -> list[str]:
    state = dict(row.get("match_state") or {})
    values = [
        f"competition:{row.get('competition_code') or 'UNKNOWN'}",
        f"phase:{_row_phase_family(row)}",
    ]
    if state.get("leg_number") is not None:
        values.append(f"leg:{state.get('leg_number')}")
    if state.get("venue_mode"):
        values.append(f"venue:{state.get('venue_mode')}")
    return values


def evaluate_uefa_phase_evidence(
    rows: Iterable[Mapping[str, Any]],
    *,
    bootstrap_samples: int = 2000,
    random_seed: int = 20260826,
) -> dict[str, Any]:
    """Evaluate paired forward rows and return a decision-complete FULL gate."""
    eligible_rows: list[dict[str, Any]] = []
    pairs: list[tuple[dict[str, float], dict[str, float]]] = []
    rejected = Counter()
    for raw in rows:
        row = dict(raw)
        pair = _metric_pair(row)
        if pair is None:
            rejected["UNPAIRED_METRICS"] += 1
            continue
        if row.get("is_pre_kickoff") is not True:
            rejected["NOT_PRE_KICKOFF"] += 1
            continue
        if row.get("evidence_eligible") is not True:
            rejected["NOT_EVIDENCE_ELIGIBLE"] += 1
            continue
        if row.get("publication_integrity_status") != "VALID":
            rejected["PUBLICATION_INTEGRITY_INVALID"] += 1
            continue
        state = dict(row.get("match_state") or {})
        if (
            state.get("evidence_mode") != "FORWARD_PIT"
            or state.get("resolution_status") != "READY"
        ):
            rejected["FORWARD_PIT_STATE_REQUIRED"] += 1
            continue
        eligible_rows.append(row)
        pairs.append(pair)

    reasons: list[str] = []
    if len(pairs) < MIN_PAIRED_SETTLED:
        reasons.append("UEFA_PHASE_PAIRED_SAMPLE_GATE_FAILED")

    canary_rows = [
        row for row in eligible_rows if row.get("effective_arm") == "PHASE"
    ]
    if len(canary_rows) < MIN_CANARY_SETTLED:
        reasons.append("UEFA_PHASE_CANARY_SAMPLE_GATE_FAILED")
    canary_dates = sorted(
        value for row in canary_rows
        if (value := _as_datetime(row.get("captured_at"))) is not None
    )
    duration_days = (
        (canary_dates[-1] - canary_dates[0]).total_seconds() / 86400.0
        if len(canary_dates) >= 2 else 0.0
    )
    if duration_days < MIN_CANARY_DAYS:
        reasons.append("UEFA_PHASE_CANARY_DURATION_GATE_FAILED")

    competitions = Counter(str(row.get("competition_code") or "UNKNOWN") for row in eligible_rows)
    competition_gate = all(
        competitions.get(code, 0) >= MIN_PER_COMPETITION
        for code in ("UCL", "UEL", "UECL")
    )
    if not competition_gate:
        reasons.append("UEFA_PHASE_COMPETITION_COVERAGE_GATE_FAILED")

    phases = Counter(_row_phase_family(row) for row in eligible_rows)
    phase_gate = all(
        phases.get(key, 0) >= MIN_PER_PHASE_FAMILY
        for key in ("QUALIFYING", "LEAGUE", "KNOCKOUT")
    )
    if not phase_gate:
        reasons.append("UEFA_PHASE_FAMILY_COVERAGE_GATE_FAILED")

    bootstrap_ci = {
        metric: _bootstrap_ci(
            pairs, metric, samples=bootstrap_samples, random_seed=random_seed,
        )
        for metric in PRIMARY_METRICS
    } if pairs else {}
    primary_passed = bool(bootstrap_ci) and all(
        interval[1] <= 0.0 for interval in bootstrap_ci.values()
    )
    if not primary_passed:
        reasons.append("UEFA_PHASE_PRIMARY_METRIC_CI_NOT_SAFE")

    averages = {"control": {}, "phase": {}}
    for metric in (*PRIMARY_METRICS, *SECONDARY_METRICS):
        averages["control"][metric] = (
            round(_mean([control[metric] for control, _ in pairs]), 6)
            if pairs else None
        )
        averages["phase"][metric] = (
            round(_mean([phase[metric] for _, phase in pairs]), 6)
            if pairs else None
        )
    secondary_regression = {
        metric: round(_relative_regression(
            float(averages["control"][metric]),
            float(averages["phase"][metric]),
        ), 6)
        for metric in SECONDARY_METRICS if pairs
    }
    if not pairs or any(
        value > MAX_SECONDARY_REGRESSION
        for value in secondary_regression.values()
    ):
        reasons.append("UEFA_PHASE_SECONDARY_METRIC_REGRESSION")

    grouped: dict[str, list[tuple[dict[str, float], dict[str, float]]]] = defaultdict(list)
    for row, pair in zip(eligible_rows, pairs):
        for subgroup in _subgroups(row):
            grouped[subgroup].append(pair)
    subgroup_regressions: dict[str, dict[str, float]] = {}
    subgroup_passed = True
    for subgroup, group_pairs in sorted(grouped.items()):
        if len(group_pairs) < MIN_SUBGROUP:
            continue
        values = {
            metric: round(_relative_regression(
                _mean([control[metric] for control, _ in group_pairs]),
                _mean([phase[metric] for _, phase in group_pairs]),
            ), 6)
            for metric in PRIMARY_METRICS
        }
        subgroup_regressions[subgroup] = values
        if any(value > MAX_SUBGROUP_REGRESSION for value in values.values()):
            subgroup_passed = False
    if not subgroup_passed:
        reasons.append("UEFA_PHASE_SUBGROUP_REGRESSION")

    eligible = not reasons
    # Two tiers, deliberately different questions.  CANARY exposes 10% of real
    # matches and only needs proof the phase arm is not HARMFUL on production
    # lambda; FULL needs proof it HELPS.  Kept separate from
    # ``paired_sample_gate_passed`` on purpose: a flag named "non regressive"
    # must not also secretly mean "enough samples".
    paired_primary_non_regressive = bool(bootstrap_ci) and all(
        interval[0] <= 0.0 for interval in bootstrap_ci.values()
    )
    paired_sample_gate_passed = len(pairs) >= MIN_PAIRED_SETTLED
    return {
        "status": "FULL_READY" if eligible else "CANARY_MONITORING",
        "eligible_for_full": eligible,
        "eligible_for_canary": bool(
            paired_sample_gate_passed and paired_primary_non_regressive
        ),
        "paired_primary_non_regressive": paired_primary_non_regressive,
        "paired_sample_gate_passed": paired_sample_gate_passed,
        "reason_codes": list(dict.fromkeys(reasons)),
        "settled_paired": len(pairs),
        "minimum_settled_paired": MIN_PAIRED_SETTLED,
        "settled_canary": len(canary_rows),
        "minimum_settled_canary": MIN_CANARY_SETTLED,
        "canary_duration_days": round(duration_days, 3),
        "minimum_canary_duration_days": MIN_CANARY_DAYS,
        "competition_counts": dict(sorted(competitions.items())),
        "minimum_per_competition": MIN_PER_COMPETITION,
        "phase_family_counts": dict(sorted(phases.items())),
        "minimum_per_phase_family": MIN_PER_PHASE_FAMILY,
        "final_count_report_only": phases.get("FINAL", 0),
        "bootstrap_ci95": bootstrap_ci,
        "averages": averages,
        "secondary_regression": secondary_regression,
        "subgroup_regressions": subgroup_regressions,
        "rejected_rows": dict(sorted(rejected.items())),
        "gate_version": "uefa_phase_forward_gate_v1",
    }


__all__ = (
    "PRIMARY_METRICS",
    "SECONDARY_METRICS",
    "evaluate_uefa_phase_evidence",
)
