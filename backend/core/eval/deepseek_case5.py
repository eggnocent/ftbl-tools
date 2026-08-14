"""Case 5: PIT-only, research-only evaluation for DeepSeek treatments.

This module deliberately has no import from the prediction or market-selection
path.  It can describe evidence and gate a *manual* review, but cannot promote
or alter a live prediction.  The small dependency-free meta-model is intended
for reproducible research, not serving.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from statistics import median
from typing import Any, Iterable, Mapping, Sequence


OUTCOMES = ("Home", "Draw", "Away")
TREATMENT_STATES = (
    "SHADOW", "ELIGIBLE_FOR_REVIEW", "CANARY_APPROVED", "CANARY",
    "FULL_APPROVED", "FULL", "REVALIDATION_REQUIRED",
)
PROMOTION_DECISIONS = ("PASS", "FAIL", "INSUFFICIENT_EVIDENCE", "MANUAL_REVIEW_REQUIRED")
SCIENTIFIC_EVALUATION_STATUSES = PROMOTION_DECISIONS
DEPLOYMENT_DECISIONS = (
    "NO_CHANGE", "OPERATOR_EARLY_CANARY_APPROVED", "CANARY_APPROVED",
    "FULL_APPROVED", "OPERATOR_MANUAL_FULL_OVERRIDE", "REJECTED", "REVERTED",
)
METRIC_ROLES = ("exploratory", "pre_registered", "promotion_metric")
EPSILON = 1e-12


@dataclass(frozen=True)
class EvaluationThresholds:
    """Versioned *recommended* scientific thresholds.

    These thresholds still determine the scientific conclusion.  Whether a
    human may deploy a deliberately small canary is a separate governance
    decision controlled by :class:`Case5GovernanceConfig`.
    """

    config_version: str = "deepseek_case5_thresholds_v1"
    min_settled_overall: int = 500
    min_settled_per_primary_segment: int = 100
    min_walk_forward_folds: int = 3
    max_lookahead_violation_rate: float = 0.0
    max_integrity_violation_rate: float = 0.0
    max_log_loss_degradation: float = 0.005
    max_brier_degradation: float = 0.003
    max_ece_degradation: float = 0.02
    max_economic_roi_degradation: float = 0.02
    max_provider_failure_rate: float = 0.05
    max_schema_failure_rate: float = 0.02
    max_evidence_invalid_rate: float = 0.02
    max_p95_latency_ms: int = 30_000

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "EvaluationThresholds":
        env = os.environ if env is None else env
        return cls(
            config_version=str(env.get("CASE5_THRESHOLD_CONFIG_VERSION", "deepseek_case5_thresholds_v1")),
            min_settled_overall=int(env.get("CASE5_MIN_SETTLED_RECOMMENDED", "500")),
            min_settled_per_primary_segment=int(env.get("CASE5_MIN_SEGMENT_RECOMMENDED", "100")),
            min_walk_forward_folds=int(env.get("CASE5_MIN_FOLDS_RECOMMENDED", "3")),
        )


@dataclass(frozen=True)
class Case5GovernanceConfig:
    """Deployment governance, deliberately separate from scientific metrics."""

    policy_version: str = "case5_governance_advisory_v1"
    sample_gate_mode: str = "advisory"
    early_canary_percent: float = 5.0
    canary_assignment_version: str = "case5_early_canary_v1"
    canary_assignment_salt: str = "case5_early_canary_v1"
    full_requires_scientific_pass: bool = True

    def __post_init__(self) -> None:
        if self.sample_gate_mode not in {"hard", "advisory"}:
            raise ValueError("INVALID_CASE5_SAMPLE_GATE_MODE")
        if not 0 < float(self.early_canary_percent) <= 100:
            raise ValueError("INVALID_EARLY_CANARY_PERCENT")
        if not self.canary_assignment_version or not self.canary_assignment_salt:
            raise ValueError("INCOMPLETE_CANARY_ASSIGNMENT_CONFIG")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Case5GovernanceConfig":
        env = os.environ if env is None else env
        full_pass = str(env.get("CASE5_FULL_REQUIRES_SCIENTIFIC_PASS", "true")).lower() in {
            "1", "true", "yes",
        }
        return cls(
            policy_version=str(env.get("CASE5_GOVERNANCE_POLICY_VERSION", "case5_governance_advisory_v1")),
            sample_gate_mode=str(env.get("CASE5_SAMPLE_GATE_MODE", "advisory")).strip().lower(),
            early_canary_percent=float(env.get("CASE5_EARLY_CANARY_PERCENT", "5")),
            canary_assignment_version=str(env.get("CASE5_CANARY_ASSIGNMENT_VERSION", "case5_early_canary_v1")),
            canary_assignment_salt=str(env.get("CASE5_CANARY_ASSIGNMENT_SALT", "case5_early_canary_v1")),
            full_requires_scientific_pass=full_pass,
        )


_NON_OVERRIDABLE_INTEGRITY_CODES = frozenset({
    "LOOKAHEAD_VIOLATION", "PIT_INVALID", "INVALID_POINT_IN_TIME_SNAPSHOT",
    "PREDICTION_NOT_PRE_EVENT", "TREATMENT_CONTAMINATION_DETECTED",
    "TREATMENT_IDENTITY_MISMATCH", "EVIDENCE_SNAPSHOT_MISMATCH",
    "CANDIDATE_MISMATCH", "ECONOMIC_INTEGRITY_VIOLATION",
    "SHADOW_PURITY_VIOLATION", "INVALID_PROBABILITY_NORMALIZATION",
    "SETTLEMENT_INCONSISTENCY", "COMPLIANCE_SCOPE_NOT_APPROVED",
    "COMPLIANCE_REVALIDATION_REQUIRED", "EXECUTION_BOUNDARY_VIOLATION",
    "KILL_SWITCH_ACTIVE", "TREATMENT_REVALIDATION_REQUIRED",
    "UNREGISTERED_TREATMENT", "CORRUPTED_EVALUATION_DATA",
    "DATA_INTEGRITY",
})


def scientific_report_hash(report: Mapping[str, Any]) -> str:
    """Stable hash binding approval to science, excluding deployment output.

    Evaluator adapters attach ``promotion_gate`` after the gate has hashed the
    scientific payload.  Hashing that attached field on approval made the same
    report appear corrupted.  Science and governance are deliberately separate,
    so the deployment/gate projection is never part of the scientific snapshot.
    """
    snapshot = {key: value for key, value in report.items() if key not in {
        "promotion_gate", "promotion_decision", "deployment_decision",
    }}
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _non_overridable_blockers(report: Mapping[str, Any]) -> list[str]:
    integrity = report.get("integrity") or {}
    # This field is emitted only by the canonical evaluator.  Unknown future
    # integrity codes fail closed instead of being silently reclassified as an
    # advisory scientific finding.
    blockers = {str(code) for code in integrity.get("non_overridable_blockers", []) if str(code)}
    exclusions = integrity.get("excluded") or {}
    for reason, count in exclusions.items():
        if int(count or 0) <= 0:
            continue
        if reason in _NON_OVERRIDABLE_INTEGRITY_CODES:
            blockers.add(str(reason))
    contamination = integrity.get("treatment_contamination") or {}
    if contamination.get("status") == "TREATMENT_CONTAMINATION_DETECTED":
        blockers.add("TREATMENT_CONTAMINATION_DETECTED")
    if int(integrity.get("integrity_violation_count") or 0) > 0 and not blockers:
        blockers.add("DATA_INTEGRITY")
    return sorted(blockers)


def _iso(value: datetime | str | None) -> str:
    if isinstance(value, datetime):
        encoded = value.replace(microsecond=0).isoformat()
        return encoded.replace("+00:00", "Z") if encoded.endswith("+00:00") else encoded + "Z"
    return str(value or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"))


def canonical_treatment(*, provider: str, model: str, model_fingerprint: str | None,
                        prompt_version: str, schema_version: str, policy_version: str,
                        evidence_mode: str = "full", odds_mode: str = "include",
                        thinking_mode: Any = True, feature_snapshot_version: str,
                        market_policy_version: str = "python_market_policy_v1",
                        material_extensions: Mapping[str, Any] | None = None,
                        created_at: datetime | str | None = None) -> dict[str, Any]:
    """Return canonical treatment identity.

    ``created_at`` is provenance rather than a material setting, so retries of
    an identical treatment retain one treatment_id.  Every other field below is
    material and therefore changes the id.
    """
    if evidence_mode not in {"full", "context_only", "grounded_context_v2"}:
        raise ValueError("INVALID_EVIDENCE_MODE")
    if odds_mode not in {"include", "blinded"}:
        raise ValueError("INVALID_ODDS_MODE")
    material = {
        "provider": str(provider), "model": str(model),
        "model_fingerprint": str(model_fingerprint or "unknown"),
        "prompt_version": str(prompt_version), "schema_version": str(schema_version),
        "policy_version": str(policy_version), "evidence_mode": evidence_mode,
        "odds_mode": odds_mode, "thinking_mode": thinking_mode,
        "feature_snapshot_version": str(feature_snapshot_version),
        "market_policy_version": str(market_policy_version),
    }
    if material_extensions:
        # Runtime/deployment policy fields can be material without widening the
        # stable Case-5 base schema every time a bounded policy is introduced.
        # Existing treatments omit this key and therefore retain their IDs.
        material["material_extensions"] = json.loads(json.dumps(
            material_extensions, sort_keys=True, default=str,
        ))
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str)
    return {
        "treatment_id": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
        **material,
        "created_at": _iso(created_at),
    }


def treatment_material_identity(identity: Mapping[str, Any]) -> dict[str, Any]:
    """Canonical material identity, suitable for drift comparison."""
    keys = (
        "provider", "model", "model_fingerprint", "prompt_version", "schema_version",
        "policy_version", "evidence_mode", "odds_mode", "thinking_mode",
        "feature_snapshot_version", "market_policy_version",
    )
    missing = [key for key in keys if identity.get(key) in (None, "")]
    if missing:
        raise ValueError(f"INCOMPLETE_TREATMENT_IDENTITY:{','.join(missing)}")
    material = {key: identity[key] for key in keys}
    if identity.get("material_extensions"):
        material["material_extensions"] = identity["material_extensions"]
    return material


def treatment_has_drift(approved_identity: Mapping[str, Any], observed_identity: Mapping[str, Any]) -> bool:
    return treatment_material_identity(approved_identity) != treatment_material_identity(observed_identity)


def deterministic_canary_assignment(cohort_key: str | int, percent: float, *, salt: str,
                                    assignment_version: str = "case5_canary_v1") -> dict[str, Any]:
    if not 0 <= float(percent) <= 100:
        raise ValueError("INVALID_CANARY_PERCENT")
    token = f"{assignment_version}:{salt}:{cohort_key}".encode("utf-8")
    bucket = int.from_bytes(hashlib.sha256(token).digest()[:8], "big") % 1_000_000
    return {
        "assigned": bucket < round(float(percent) * 10_000), "bucket": bucket,
        "assignment_version": assignment_version, "assignment_salt": salt,
    }


def policy_effect(*, state: str, kill_switch_active: bool, treatment_id: str,
                  approved_treatment_id: str | None) -> dict[str, Any]:
    """Fail closed: all unapproved/killed states return the Python-only arm."""
    if kill_switch_active:
        return {"policy_effect": "PYTHON_ONLY", "reason": "KILL_SWITCH_ACTIVE", "treatment_id": treatment_id}
    if approved_treatment_id != treatment_id:
        return {"policy_effect": "PYTHON_ONLY", "reason": "TREATMENT_REVALIDATION_REQUIRED", "treatment_id": treatment_id}
    if state not in {"CANARY", "FULL"}:
        return {"policy_effect": "PYTHON_ONLY", "reason": f"STATE_{state}", "treatment_id": treatment_id}
    return {"policy_effect": "TREATMENT_ALLOWED", "reason": None, "treatment_id": treatment_id}


def _as_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def eligibility_reason(row: Mapping[str, Any], treatment_id: str) -> str | None:
    """One central point-in-time eligibility contract for every report."""
    identity = row.get("treatment_identity") or {}
    if identity.get("treatment_id") != treatment_id:
        return "TREATMENT_IDENTITY_MISMATCH"
    generated_at, kickoff_at = _as_dt(row.get("generated_at")), _as_dt(row.get("kickoff_at"))
    if generated_at is None or kickoff_at is None or generated_at >= kickoff_at:
        return "PREDICTION_NOT_PRE_EVENT"
    if row.get("snapshot_point_in_time_valid") is not True:
        return "INVALID_POINT_IN_TIME_SNAPSHOT"
    if row.get("lookahead_violation") is True:
        return "LOOKAHEAD_VIOLATION"
    if row.get("evaluation_eligible") is not True:
        return "EVALUATION_INELIGIBLE"
    if row.get("outcome") not in OUTCOMES:
        return "UNSETTLED_OUTCOME"
    return None


def _mean(values: Iterable[float]) -> float | None:
    values = list(values)
    return round(sum(values) / len(values), 8) if values else None


def _bucket(value: float | None, width: float = 0.05) -> str:
    if value is None or not math.isfinite(value):
        return "unknown"
    start = math.floor(value / width) * width
    return f"{start:.2f}-{start + width:.2f}"


def _probabilities(row: Mapping[str, Any], key: str = "python_probabilities") -> dict[str, float] | None:
    source = row.get(key) or {}
    aliases = {"Home": "home", "Draw": "draw", "Away": "away"}
    try:
        values = {outcome: float(source.get(outcome, source.get(aliases[outcome]))) for outcome in OUTCOMES}
    except (TypeError, ValueError):
        return None
    if any(value < 0 or value > 1 for value in values.values()) or abs(sum(values.values()) - 1.0) > 0.002:
        return None
    return values


def multiclass_metrics(rows: Sequence[Mapping[str, Any]], *, probability_key: str = "python_probabilities",
                       bucket_width: float = 0.05) -> dict[str, Any]:
    scored: list[tuple[dict[str, float], str]] = []
    for row in rows:
        probabilities = _probabilities(row, probability_key)
        if probabilities and row.get("outcome") in OUTCOMES:
            scored.append((probabilities, str(row["outcome"])))
    if not scored:
        return {"n": 0, "brier": None, "log_loss": None, "hit_rate": None,
                "ece": None, "reliability": [], "calibration_by_probability_bucket": []}
    brier = _mean(sum((p[outcome] - float(outcome == actual)) ** 2 for outcome in OUTCOMES) / 3
                  for p, actual in scored)
    log_loss = _mean(-math.log(max(EPSILON, p[actual])) for p, actual in scored)
    hit_rate = _mean(float(max(p, key=p.get) == actual) for p, actual in scored)
    bins: dict[tuple[str, str], list[tuple[float, int]]] = defaultdict(list)
    for probabilities, actual in scored:
        for outcome, probability in probabilities.items():
            bins[(outcome, _bucket(probability, bucket_width))].append((probability, int(actual == outcome)))
    reliability, ece = [], 0.0
    total = len(scored) * len(OUTCOMES)
    for (outcome, label), values in sorted(bins.items()):
        predicted, observed = _mean(x[0] for x in values), _mean(x[1] for x in values)
        gap = abs((predicted or 0) - (observed or 0))
        ece += len(values) / total * gap
        reliability.append({"outcome": outcome, "probability_bucket": label, "n": len(values),
                            "mean_probability": predicted, "actual_rate": observed,
                            "calibration_gap": round((observed or 0) - (predicted or 0), 8)})
    return {"n": len(scored), "brier": brier, "log_loss": log_loss, "hit_rate": hit_rate,
            "ece": round(ece, 8), "reliability": reliability,
            "calibration_by_probability_bucket": reliability}


def _wilson_interval(successes: int, n: int, z: float = 1.96) -> tuple[float | None, float | None]:
    if n <= 0:
        return None, None
    p = successes / n
    denominator = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    radius = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / denominator
    return round(max(0, center - radius), 8), round(min(1, center + radius), 8)


def conditional_signal_analysis(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """LLM raw signal conditional on Python outcome probability; no causal claim."""
    groups: dict[tuple[str, str, str], list[tuple[float, int]]] = defaultdict(list)
    for row in rows:
        p = _probabilities(row)
        outcome = row.get("outcome")
        if not p or outcome not in OUTCOMES:
            continue
        # The signal is assessed against each 1X2 outcome, preserving the actual
        # probability conditioning instead of treating heuristic confidence as p.
        signal = str(row.get("llm_signal") or "unavailable")
        for target in OUTCOMES:
            groups[(target, _bucket(p[target]), signal)].append((p[target], int(outcome == target)))
    result = []
    for (target, probability_bucket, signal), values in sorted(groups.items()):
        n = len(values); actual_count = sum(v[1] for v in values)
        actual = actual_count / n
        expectation = sum(v[0] for v in values) / n
        low, high = _wilson_interval(actual_count, n)
        result.append({"outcome": target, "python_probability_bucket": probability_bucket,
                       "llm_signal": signal, "n": n,
                       "mean_python_probability": round(expectation, 8),
                       "actual_outcome_rate": round(actual, 8),
                       "delta_actual_rate_vs_baseline_expectation": round(actual - expectation, 8),
                       "uncertainty_interval_actual_rate": {"method": "Wilson 95%", "lower": low, "upper": high},
                       "claim": "conditional descriptive uplift; not a significance or causal claim"})
    return result


def bootstrap_interval(values: Sequence[float], *, seed: int = 20260811, iterations: int = 2000,
                       block_keys: Sequence[str | int] | None = None) -> dict[str, Any]:
    """Deterministic percentile bootstrap of a mean, optionally resampling blocks."""
    if not values:
        return {"estimate": None, "lower_ci": None, "upper_ci": None, "sample_count": 0,
                "method": "block_bootstrap_percentile_95" if block_keys else "iid_bootstrap_percentile_95"}
    if block_keys is not None and len(block_keys) != len(values):
        raise ValueError("BOOTSTRAP_BLOCK_KEY_LENGTH_MISMATCH")
    blocks: list[list[float]]
    if block_keys is None:
        blocks = [[value] for value in values]
    else:
        by_block: dict[str | int, list[float]] = defaultdict(list)
        for key, value in zip(block_keys, values): by_block[key].append(value)
        blocks = list(by_block.values())
    rng = random.Random(seed)
    estimates = []
    for _ in range(iterations):
        sample = [block for block in (rng.choice(blocks) for _ in range(len(blocks)))]
        flattened = [value for block in sample for value in block]
        estimates.append(sum(flattened) / len(flattened))
    estimates.sort()
    lower = estimates[max(0, int(0.025 * iterations) - 1)]
    upper = estimates[min(iterations - 1, int(0.975 * iterations) - 1)]
    return {"estimate": _mean(values), "lower_ci": round(lower, 8), "upper_ci": round(upper, 8),
            "sample_count": len(values), "resampled_blocks": len(blocks), "seed": seed,
            "iterations": iterations,
            "method": "block_bootstrap_percentile_95" if block_keys else "iid_bootstrap_percentile_95"}


def economic_metrics(rows: Sequence[Mapping[str, Any]], *, seed: int = 20260811) -> dict[str, Any]:
    settled = [row for row in rows if isinstance(row.get("realized_net_return"), (int, float))]
    returns = [float(row["realized_net_return"]) for row in settled]
    counts = Counter(str(row.get("settlement") or "unknown") for row in settled)
    odds = [float(row["quoted_odds"]) for row in settled if isinstance(row.get("quoted_odds"), (int, float))]
    ev = [float(row["canonical_ev"]) for row in settled if isinstance(row.get("canonical_ev"), (int, float))]
    edge = [float(row["price_edge"]) for row in settled if isinstance(row.get("price_edge"), (int, float))]
    stakes = [float(row.get("stake", 1.0)) for row in settled]
    turnover = sum(stakes)
    clv_odds = [float(row["clv_closing_odds"]) for row in settled if isinstance(row.get("clv_closing_odds"), (int, float))]
    clv_line = [float(row["clv_closing_line"]) for row in settled if isinstance(row.get("clv_closing_line"), (int, float))]
    blocks = [str(row.get("dependency_block") or row.get("match_id") or i) for i, row in enumerate(settled)]
    uncertainty = bootstrap_interval(returns, seed=seed, block_keys=blocks)
    return {
        "n_bets": len(settled), "turnover": round(turnover, 8), "net_return": round(sum(returns), 8),
        "realized_net_return_per_unit_stake": _mean(returns), "roi": round(sum(returns) / turnover, 8) if turnover else None,
        "settlement_counts": {outcome: counts.get(outcome, 0) for outcome in ("win", "half_win", "push", "half_loss", "loss")},
        "average_quoted_odds": _mean(odds), "average_canonical_ev_at_decision": _mean(ev),
        "average_price_edge": _mean(edge), "roi_uncertainty": uncertainty,
        "clv": {"closing_odds": _mean(clv_odds), "closing_line": _mean(clv_line),
                "status": "AVAILABLE" if clv_odds or clv_line else "UNAVAILABLE_NOT_FABRICATED"},
    }


def operational_metrics(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if not n:
        return {"n": 0, "binding": "no runtime records for exact treatment"}
    def rate(key: str) -> float:
        return round(sum(bool(row.get(key)) for row in rows) / n, 8)
    latencies = sorted(float(row["latency_ms"]) for row in rows if isinstance(row.get("latency_ms"), (int, float)))
    attempts = [float(row["provider_attempts"]) for row in rows if isinstance(row.get("provider_attempts"), (int, float))]
    def percentile(p: float) -> float | None:
        if not latencies: return None
        return round(latencies[min(len(latencies) - 1, max(0, math.ceil(len(latencies) * p) - 1))], 3)
    token_cost = [float(row["token_cost"]) for row in rows if isinstance(row.get("token_cost"), (int, float))]
    return {"n": n, "schema_failure_rate": rate("schema_failure"), "evidence_invalid_rate": rate("evidence_invalid"),
            "lookahead_violation_rate": rate("lookahead_violation"), "provider_failure_rate": rate("provider_failure"),
            "deferred_rate": rate("deferred"), "budget_exhaustion_rate": rate("budget_exhausted"),
            "p50_latency_ms": percentile(.50), "p95_latency_ms": percentile(.95),
            "average_provider_attempts": _mean(attempts), "average_token_cost": _mean(token_cost)}


@dataclass(frozen=True)
class WalkForwardFold:
    fold: int
    train_indices: tuple[int, ...]
    validation_indices: tuple[int, ...]
    test_indices: tuple[int, ...]
    train_end: datetime
    validation_end: datetime
    test_end: datetime


def walk_forward_splits(rows: Sequence[Mapping[str, Any]], *, min_train: int = 100,
                        validation_size: int = 30, test_size: int = 30,
                        max_folds: int | None = None) -> list[WalkForwardFold]:
    """Expanding-window time split.  Every training timestamp precedes test."""
    ordered = sorted(enumerate(rows), key=lambda item: _as_dt(item[1].get("kickoff_at")) or datetime.min)
    dated = [(idx, row, _as_dt(row.get("kickoff_at"))) for idx, row in ordered]
    if any(date is None for _, _, date in dated):
        raise ValueError("WALK_FORWARD_REQUIRES_KICKOFF_AT")
    seen_matches: set[Any] = set()
    for _idx, row, _date in dated:
        match_id = row.get("match_id")
        if match_id is not None:
            if match_id in seen_matches:
                raise ValueError("WALK_FORWARD_DUPLICATE_MATCH_OBSERVATION")
            seen_matches.add(match_id)

    def _boundary(start: int, requested: int) -> int:
        """Do not split two observations with the same event timestamp."""
        end = min(len(dated), start + requested)
        while end < len(dated) and end > start and dated[end - 1][2] == dated[end][2]:
            end += 1
        return end

    folds, cursor, number = [], _boundary(0, min_train), 1
    while cursor < len(dated):
        validation_end = _boundary(cursor, validation_size)
        test_end = _boundary(validation_end, test_size)
        if validation_end <= cursor or test_end <= validation_end:
            break
        train, validation, test = dated[:cursor], dated[cursor:validation_end], dated[validation_end:test_end]
        if not train or not validation or not test:
            break
        fold = WalkForwardFold(number, tuple(x[0] for x in train), tuple(x[0] for x in validation), tuple(x[0] for x in test),
                               train[-1][2], validation[-1][2], test[-1][2])
        if not (fold.train_end < validation[0][2] and validation[-1][2] < test[0][2] <= fold.test_end):
            raise AssertionError("WALK_FORWARD_FUTURE_DATA_IN_TRAINING")
        folds.append(fold); cursor = test_end; number += 1
        if max_folds and len(folds) >= max_folds: break
    return folds


def _meta_features(row: Mapping[str, Any]) -> list[float] | None:
    probabilities = _probabilities(row)
    if not probabilities:
        return None
    signal = str(row.get("llm_signal") or "unavailable")
    # Intercept + frozen Python probabilities + categorical raw LLM signal.
    return [1.0, probabilities["Home"], probabilities["Draw"], probabilities["Away"],
            float(signal == "agree"), float(signal == "disagree"), float(signal == "unavailable")]


def _fit_multinomial_logistic(features: Sequence[list[float]], targets: Sequence[str], *,
                              epochs: int = 80, learning_rate: float = 0.08, l2: float = 0.01) -> list[list[float]]:
    """Small deterministic multinomial logistic fit for the research harness."""
    if not features or len(features) != len(targets):
        raise ValueError("META_MODEL_REQUIRES_TRAINING_ROWS")
    width = len(features[0]); weights = [[0.0] * width for _ in OUTCOMES]
    for _ in range(epochs):
        gradient = [[0.0] * width for _ in OUTCOMES]
        for values, target in zip(features, targets):
            scores = [sum(weight * value for weight, value in zip(row, values)) for row in weights]
            high = max(scores); exps = [math.exp(score - high) for score in scores]; denom = sum(exps)
            for class_index, outcome in enumerate(OUTCOMES):
                error = exps[class_index] / denom - float(target == outcome)
                for index, value in enumerate(values): gradient[class_index][index] += error * value
        for class_index in range(len(OUTCOMES)):
            for index in range(width):
                # Do not regularize the intercept.
                penalty = 0.0 if index == 0 else l2 * weights[class_index][index]
                weights[class_index][index] -= learning_rate * (gradient[class_index][index] / len(features) + penalty)
    return weights


def _predict_multinomial_logistic(weights: Sequence[Sequence[float]], values: Sequence[float]) -> dict[str, float]:
    scores = [sum(weight * value for weight, value in zip(row, values)) for row in weights]
    high = max(scores); exps = [math.exp(score - high) for score in scores]; denom = sum(exps)
    return {outcome: exps[index] / denom for index, outcome in enumerate(OUTCOMES)}


def walk_forward_meta_model(rows: Sequence[Mapping[str, Any]], *, min_train: int = 100,
                            validation_size: int = 30, test_size: int = 30, max_folds: int = 5) -> dict[str, Any]:
    """Research-only expanding-window experiment.

    The baseline is the frozen Python distribution.  The extended model is a
    small L2-regularized multinomial logistic regression over Python
    probabilities and raw signal indicators.  It is deterministic,
    interpretable, and fitted only on each fold's training period.
    """
    folds = walk_forward_splits(rows, min_train=min_train, validation_size=validation_size, test_size=test_size,
                                max_folds=max_folds)
    output = []
    for fold in folds:
        train = [rows[i] for i in fold.train_indices]
        test = [rows[i] for i in fold.test_indices]
        # Validation is held out for future hyperparameter/calibration choices;
        # it is never pooled into fitting.  No scaler is needed for bounded
        # probability/indicator features; a future scaler must fit train only.
        train_features, train_targets = [], []
        for row in train:
            values = _meta_features(row)
            if values and row.get("outcome") in OUTCOMES:
                train_features.append(values); train_targets.append(str(row["outcome"]))
        if not train_features:
            continue
        weights = _fit_multinomial_logistic(train_features, train_targets)
        baseline_rows, extended_rows = [], []
        for row in test:
            p = _probabilities(row)
            values = _meta_features(row)
            if not p or not values: continue
            extended = _predict_multinomial_logistic(weights, values)
            baseline_rows.append({**row, "model_probabilities": p})
            extended_rows.append({**row, "model_probabilities": extended})
        output.append({"fold": fold.fold, "train_n": len(train), "validation_n": len(fold.validation_indices),
                       "test_n": len(test), "train_end": _iso(fold.train_end), "validation_end": _iso(fold.validation_end),
                       "test_end": _iso(fold.test_end), "future_data_in_training": False,
                       "baseline": multiclass_metrics(baseline_rows, probability_key="model_probabilities"),
                       "extended_research_only": multiclass_metrics(extended_rows, probability_key="model_probabilities")})
    return {"research_only": True, "model": "L2-regularized multinomial logistic regression: Python probabilities + evidence-grounded LLM signal indicators",
            "not_for_production": True, "folds": output,
            "note": "validation remains isolated; all fitting and any future scaler/calibrator must use only training data"}


def _segment(rows: Sequence[Mapping[str, Any]], field: str, minimum: int) -> dict[str, Any]:
    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows: groups[str(row.get(field) or "unknown")].append(row)
    return {key: {"n": len(values), "claimable": len(values) >= minimum,
                  "predictive": multiclass_metrics(values), "economic": economic_metrics(values)}
            for key, values in sorted(groups.items())}


def case2_candidate_analysis(rows: Sequence[Mapping[str, Any]], *, treatment_id: str) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, str, str, str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        if (row.get("treatment_identity") or {}).get("treatment_id") != treatment_id: continue
        key = (str(row.get("market") or "unknown"), str(row.get("settlement_class") or "unknown"),
               _bucket(row.get("canonical_ev"), .025), _bucket(row.get("price_edge"), .025),
               str(row.get("line_group") or row.get("line") or "unknown"),
               str(row.get("llm_assessment") or "neutral"))
        groups[key].append(row)
    return [{"market": key[0], "settlement_class": key[1], "python_ev_bucket": key[2],
             "price_edge_bucket": key[3], "exact_or_compatible_line_group": key[4],
             "llm_assessment": key[5], "economic": economic_metrics(values)}
            for key, values in sorted(groups.items())]


def build_evaluation_report(*, treatment: Mapping[str, Any], prediction_rows: Sequence[Mapping[str, Any]],
                            economic_rows: Sequence[Mapping[str, Any]] = (),
                            runtime_rows: Sequence[Mapping[str, Any]] = (),
                            thresholds: EvaluationThresholds = EvaluationThresholds(),
                            metric_role: str = "promotion_metric", pre_registration_id: str = "deepseek_case5_v1",
                            primary_segments: Mapping[str, Sequence[str]] | None = None,
                            bootstrap_seed: int = 20260811) -> dict[str, Any]:
    if metric_role not in METRIC_ROLES: raise ValueError("INVALID_METRIC_ROLE")
    identity = dict(treatment)
    treatment_id = str(identity.get("treatment_id") or "")
    treatment_material_identity(identity)
    eligible, exclusions = [], Counter()
    non_overridable_blockers: set[str] = set()
    integrity_flags = {
        "evidence_snapshot_mismatch": "EVIDENCE_SNAPSHOT_MISMATCH",
        "candidate_mismatch": "CANDIDATE_MISMATCH",
        "economic_integrity_violation": "ECONOMIC_INTEGRITY_VIOLATION",
        "shadow_purity_violation": "SHADOW_PURITY_VIOLATION",
        "invalid_probability_normalization": "INVALID_PROBABILITY_NORMALIZATION",
        "settlement_inconsistency": "SETTLEMENT_INCONSISTENCY",
        "compliance_rejection": "COMPLIANCE_SCOPE_NOT_APPROVED",
        "execution_boundary_violation": "EXECUTION_BOUNDARY_VIOLATION",
        "kill_switch_active": "KILL_SWITCH_ACTIVE",
        "treatment_drift": "TREATMENT_REVALIDATION_REQUIRED",
        "corrupted_evaluation_data": "CORRUPTED_EVALUATION_DATA",
    }
    for row in prediction_rows:
        for flag, code in integrity_flags.items():
            if row.get(flag) is True:
                non_overridable_blockers.add(code)
        reason = eligibility_reason(row, treatment_id)
        if reason: exclusions[reason] += 1
        else:
            if _probabilities(row) is None:
                non_overridable_blockers.add("INVALID_PROBABILITY_NORMALIZATION")
                exclusions["INVALID_PROBABILITY_NORMALIZATION"] += 1
            else:
                eligible.append(row)
    # Repeated prediction snapshots for one event are not independent settled
    # observations.  Retain the earliest pre-event prediction and expose every
    # later one as an integrity exclusion before walk-forward splitting.
    by_match: dict[Any, Mapping[str, Any]] = {}
    for row in eligible:
        match_id = row.get("match_id")
        if match_id is None:
            continue
        incumbent = by_match.get(match_id)
        if incumbent is None or (_as_dt(row.get("generated_at")) or datetime.max) < (_as_dt(incumbent.get("generated_at")) or datetime.max):
            if incumbent is not None:
                exclusions["DUPLICATE_MATCH_OBSERVATION"] += 1
            by_match[match_id] = row
        else:
            exclusions["DUPLICATE_MATCH_OBSERVATION"] += 1
    eligible = [row for row in eligible if row.get("match_id") is None] + list(by_match.values())
    predictive = multiclass_metrics(eligible)
    wf = walk_forward_meta_model(eligible, min_train=min(100, max(1, len(eligible) // 3)), validation_size=max(1, min(30, max(1, len(eligible) // 6))), test_size=max(1, min(30, max(1, len(eligible) // 6)))) if len(eligible) >= 3 else {"research_only": True, "folds": []}
    # Economic rows must be same exact treatment and independently PIT eligible.
    economic_eligible = [row for row in economic_rows if (row.get("treatment_identity") or {}).get("treatment_id") == treatment_id
                         and not row.get("lookahead_violation") and row.get("evaluation_eligible") is True]
    valid_settlements = {"win", "half_win", "push", "half_loss", "loss"}
    for row in economic_rows:
        for flag, code in integrity_flags.items():
            if row.get(flag) is True:
                non_overridable_blockers.add(code)
        if (row.get("treatment_identity") or {}).get("treatment_id") not in {None, treatment_id}:
            non_overridable_blockers.add("TREATMENT_IDENTITY_MISMATCH")
        if isinstance(row.get("realized_net_return"), (int, float)) and row.get("settlement") not in valid_settlements:
            non_overridable_blockers.add("SETTLEMENT_INCONSISTENCY")
    economic = economic_metrics(economic_eligible, seed=bootstrap_seed)
    operational = operational_metrics([row for row in runtime_rows if (row.get("treatment_identity") or {}).get("treatment_id") == treatment_id])
    # A treatment id must map to one material runtime identity.  The frozen
    # assignment identity is the cohort key, but a differing observed runtime
    # model/prompt/schema must be visible and blocks pooled interpretation.
    material_fields = ("provider", "model", "model_fingerprint", "prompt_version", "schema_version",
                       "policy_version", "evidence_mode", "odds_mode", "thinking_mode",
                       "feature_snapshot_version", "market_policy_version")
    contamination: dict[str, list[str]] = {}
    for field in material_fields:
        values = sorted({str((row.get("observed_treatment_identity") or {}).get(field))
                         for row in prediction_rows
                         if (row.get("observed_treatment_identity") or {}).get(field) not in (None, "", "unknown")})
        if len(values) > 1:
            contamination[field] = values
    if contamination:
        exclusions["TREATMENT_CONTAMINATION_DETECTED"] += sum(len(values) - 1 for values in contamination.values())
        non_overridable_blockers.add("TREATMENT_CONTAMINATION_DETECTED")
    integrity = {"rows_seen": len(prediction_rows), "eligible_rows": len(eligible), "excluded": dict(exclusions),
                 "integrity_violation_count": sum(count for reason, count in exclusions.items() if reason not in {"UNSETTLED_OUTCOME", "EVALUATION_INELIGIBLE"}),
                 "lookahead_violation_count": exclusions.get("LOOKAHEAD_VIOLATION", 0),
                 "non_overridable_blockers": sorted(non_overridable_blockers),
                 "treatment_contamination": {"status": "TREATMENT_CONTAMINATION_DETECTED" if contamination else "VALID", "fields": contamination}}
    evidence_regimes: Counter[str] = Counter()
    for row in prediction_rows:
        signal = str(row.get("llm_signal") or "unavailable")
        if signal == "neutral":
            key = "neutral"
        elif signal == "unavailable":
            key = "unavailable"
        else:
            key = str(row.get("evidence_regime") or "unavailable")
        evidence_regimes[key] += 1
    return {
        "report_version": "deepseek_case5_v1", "treatment": identity, "default_state": "SHADOW",
        "research_only": True, "no_automatic_profit_claim": True,
        "wording": f"Observed out-of-sample performance for treatment {treatment_id} over the eligible cohort is reported below; it is not a causal or profit claim.",
        "multiple_testing": {"metric_role": metric_role, "pre_registration_id": pre_registration_id,
                             "promotion_metrics_fixed_before_analysis": metric_role == "promotion_metric",
                             "exploratory_segments_cannot_drive_promotion": True,
                             "pre_registered_primary_segments": {
                                 str(group): sorted(str(value) for value in values)
                                 for group, values in (primary_segments or {}).items()
                             }},
        "integrity": integrity, "predictive": predictive,
        "conditional_incremental_value": conditional_signal_analysis(eligible),
        "economic": economic, "operational": operational,
        "walk_forward": wf,
        "segmentation": {"overall": {"n": len(eligible), "predictive": predictive, "economic": economic},
                         "league_or_competition": _segment(eligible, "league", thresholds.min_settled_per_primary_segment),
                         "domestic_vs_international": _segment(eligible, "competition_scope", thresholds.min_settled_per_primary_segment),
                         "season": _segment(eligible, "season", thresholds.min_settled_per_primary_segment)},
        "evidence_regime_segmentation": {
            key: {"n": int(evidence_regimes.get(key, 0)), "exploratory": True}
            for key in ("corroborative_only", "novel_context_present", "neutral", "unavailable")
        },
        "case2_exact_candidate_analysis": case2_candidate_analysis(economic_eligible, treatment_id=treatment_id),
        "context_comparison_key": {"baseline": "Python", "treatment": {"evidence_mode": identity["evidence_mode"], "odds_mode": identity["odds_mode"]},
                                   "available_comparators": ["LLM full evidence", "LLM context_only", "LLM odds_blinded"],
                                   "rule": "compare only separately identified evidence-grounded treatments; never pool identities",
                                   "raw_turn1": "LEGACY_UNGROUNDED_TURN1: excluded from evidence-mode and promotion comparisons"},
        "thresholds": asdict(thresholds),
    }


def promotion_gate(report: Mapping[str, Any], *, baseline_predictive: Mapping[str, Any] | None = None,
                   baseline_economic: Mapping[str, Any] | None = None,
                   thresholds: EvaluationThresholds = EvaluationThresholds(),
                   governance: Case5GovernanceConfig | None = None) -> dict[str, Any]:
    """Return a scientific conclusion and a separate governance recommendation.

    ``decision`` remains a backwards-compatible alias for the scientific
    status.  It never means that a deployment transition occurred.  In
    advisory mode a structured operator action may accept scientific risk,
    but it can never bypass the separately reported integrity blockers.
    """
    governance = governance or Case5GovernanceConfig.from_env()
    integrity, predictive, economic, operational = report["integrity"], report["predictive"], report["economic"], report["operational"]
    failures, insufficient, warnings = [], [], []
    seen = max(1, integrity["rows_seen"])
    if integrity["integrity_violation_count"] / seen > thresholds.max_integrity_violation_rate: failures.append("DATA_INTEGRITY")
    if integrity["lookahead_violation_count"] / seen > thresholds.max_lookahead_violation_rate: failures.append("LOOKAHEAD_VIOLATION")
    if predictive["n"] < thresholds.min_settled_overall: insufficient.append("INSUFFICIENT_SAMPLE")
    segment_shortfalls: list[dict[str, Any]] = []
    pre_registered_segments = (report.get("multiple_testing") or {}).get("pre_registered_primary_segments") or {}
    segmentation = report.get("segmentation") or {}
    for group, names in pre_registered_segments.items():
        group_values = segmentation.get(group) or {}
        for name in names:
            observed_n = int((group_values.get(str(name)) or {}).get("n") or 0)
            if observed_n < thresholds.min_settled_per_primary_segment:
                segment_shortfalls.append({"group": str(group), "segment": str(name), "n": observed_n,
                                           "recommended_minimum": thresholds.min_settled_per_primary_segment})
    if segment_shortfalls:
        insufficient.append("INSUFFICIENT_PRIMARY_SEGMENT_SAMPLE")
    folds = report.get("walk_forward", {}).get("folds", [])
    if len(folds) < thresholds.min_walk_forward_folds: insufficient.append("INSUFFICIENT_WALK_FORWARD_FOLDS")
    if baseline_predictive and predictive.get("log_loss") is not None:
        for metric, limit, label in (("log_loss", thresholds.max_log_loss_degradation, "LOG_LOSS_NON_INFERIORITY"),
                                     ("brier", thresholds.max_brier_degradation, "BRIER_NON_INFERIORITY"),
                                     ("ece", thresholds.max_ece_degradation, "CALIBRATION_NON_INFERIORITY")):
            if baseline_predictive.get(metric) is not None and predictive.get(metric) - baseline_predictive[metric] > limit:
                failures.append(label)
    if baseline_economic and economic.get("roi") is not None and baseline_economic.get("roi") is not None:
        if economic["roi"] - baseline_economic["roi"] < -thresholds.max_economic_roi_degradation:
            failures.append("ECONOMIC_NON_INFERIORITY")
    if economic.get("roi_uncertainty", {}).get("sample_count", 0) < thresholds.min_settled_overall:
        insufficient.append("INSUFFICIENT_ECONOMIC_SAMPLE")
    for field, limit, label in (("provider_failure_rate", thresholds.max_provider_failure_rate, "PROVIDER_RELIABILITY"),
                                ("schema_failure_rate", thresholds.max_schema_failure_rate, "SCHEMA_RELIABILITY"),
                                ("evidence_invalid_rate", thresholds.max_evidence_invalid_rate, "EVIDENCE_RELIABILITY")):
        value = operational.get(field)
        if value is not None and value > limit: warnings.append(label)
    if operational.get("p95_latency_ms") and operational["p95_latency_ms"] > thresholds.max_p95_latency_ms: warnings.append("LATENCY_RELIABILITY")
    # A small cohort cannot establish either superiority or non-inferiority.
    # Preserve the observed degradation as advisory evidence, but do not call
    # it a powered scientific failure until the configured evidence floor is
    # available. Integrity violations are handled independently below.
    inconclusive_non_inferiority: list[str] = []
    predictive_underpowered = bool({"INSUFFICIENT_SAMPLE", "INSUFFICIENT_WALK_FORWARD_FOLDS"} & set(insufficient))
    economic_underpowered = "INSUFFICIENT_ECONOMIC_SAMPLE" in insufficient
    for value in list(failures):
        if ((value == "ECONOMIC_NON_INFERIORITY" and economic_underpowered)
                or (value != "ECONOMIC_NON_INFERIORITY" and value.endswith("NON_INFERIORITY")
                    and predictive_underpowered)):
            inconclusive_non_inferiority.append(value)
            failures.remove(value)
    if failures: decision = "FAIL"
    elif insufficient: decision = "INSUFFICIENT_EVIDENCE"
    elif warnings: decision = "MANUAL_REVIEW_REQUIRED"
    else: decision = "PASS"

    hard_blockers = _non_overridable_blockers(report)
    # The legacy DATA_INTEGRITY/LOOKAHEAD scientific failures are now also
    # explicit non-overridable governance blockers.  Performance failures stay
    # honest scientific FAILs, but remain reviewable for a deliberately small
    # operator canary when advisory governance is selected.
    if "DATA_INTEGRITY" in failures and not hard_blockers:
        hard_blockers.append("DATA_INTEGRITY")
    if "LOOKAHEAD_VIOLATION" in failures and "LOOKAHEAD_VIOLATION" not in hard_blockers:
        hard_blockers.append("LOOKAHEAD_VIOLATION")
    hard_blockers = sorted(set(hard_blockers))
    if hard_blockers:
        failures = sorted(set(failures + hard_blockers))
        decision = "FAIL"
    advisory_findings = sorted(set(insufficient + warnings + [
        value for value in failures if value not in set(hard_blockers)
    ] + [f"{value}_INCONCLUSIVE" for value in inconclusive_non_inferiority]))
    clv = economic.get("clv") or {}
    if clv.get("status") in {"UNAVAILABLE", "UNAVAILABLE_NOT_FABRICATED"}:
        advisory_findings = sorted(set(advisory_findings + ["CLV_UNAVAILABLE"]))
    if any(value.endswith("NON_INFERIORITY") for value in failures):
        non_inferiority_status = "MATERIALLY_DEGRADED"
    elif insufficient or inconclusive_non_inferiority:
        non_inferiority_status = "INCONCLUSIVE"
    else:
        non_inferiority_status = "WITHIN_CONFIGURED_MARGINS"

    override_allowed = bool(
        governance.sample_gate_mode == "advisory"
        and not hard_blockers
        and decision != "PASS"
    )
    if hard_blockers or governance.sample_gate_mode == "hard":
        governance_status = "OVERRIDE_BLOCKED"
    elif override_allowed:
        governance_status = "OVERRIDE_ALLOWED"
    else:
        governance_status = "NORMAL_REVIEW_REQUIRED"

    return {"decision": decision, "scientific_evaluation_status": decision,
            "promotion_decision": "NO_CHANGE", "governance_status": governance_status,
            "scientific_report_hash": scientific_report_hash(report),
            "operator_override_allowed": override_allowed,
            "non_overridable_blockers": hard_blockers,
            "advisory_findings": advisory_findings,
            "failures": sorted(set(failures)), "insufficient_evidence": sorted(set(insufficient)),
            "manual_review_flags": sorted(set(warnings)), "automatic_promotion": False,
            "next_action": "A human must explicitly record a state transition; this gate never activates CANARY or FULL.",
            "threshold_config_version": thresholds.config_version,
            "governance_policy_version": governance.policy_version,
            "sample_gate_mode": governance.sample_gate_mode,
            "recommended_scientific_thresholds": {
                "min_settled_overall": thresholds.min_settled_overall,
                "min_settled_per_primary_segment": thresholds.min_settled_per_primary_segment,
                "min_walk_forward_folds": thresholds.min_walk_forward_folds,
            },
            "primary_segment_shortfalls": segment_shortfalls,
            "early_canary": {"percent": governance.early_canary_percent,
                              "assignment_version": governance.canary_assignment_version,
                              "assignment_salt": governance.canary_assignment_salt},
            "non_inferiority_status": non_inferiority_status,
            "non_inferiority": {"log_loss": thresholds.max_log_loss_degradation, "brier": thresholds.max_brier_degradation,
                                  "ece": thresholds.max_ece_degradation, "economic_roi": thresholds.max_economic_roi_degradation}}
