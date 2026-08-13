"""Research-only PIT model selection for the 1X2 finishing adjustment.

The evaluator accepts only immutable observations that contain the lambda at
the exact pipeline stage immediately before Offensive Efficiency (OffEff).
It deliberately refuses to replay a historical row from mutable ``TeamStats``
or reverse-engineer that lambda from a final prediction.  This keeps policy
selection separate from production prediction execution and prevents a
convenient but leaky historical reconstruction.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import math
import random
from statistics import mean, median
from typing import Any, Iterable, Mapping, Sequence

from backend.core.math.ensemble import _compute_ensemble_markets
from backend.core.prediction.offensive_efficiency import (
    OFFEFF_LOWER_CLAMP,
    OFFEFF_UPPER_CLAMP,
    evaluate_offensive_efficiency,
)

POLICY_IDENTITY_VERSION = "offeff_pit_model_selection_v1"
K_GRID: tuple[int, ...] = (1, 2, 3, 5, 8, 10, 15, 20, 30)
VARIANT_DISABLED = "OFFEFF_DISABLED"
VARIANT_CURRENT = "OFFEFF_CURRENT"
VARIANT_SHRUNK_OVERALL = "OFFEFF_SHRUNK_OVERALL"
VARIANT_VENUE_ALIGNED = "OFFEFF_VENUE_ALIGNED"
VARIANT_VENUE_SHRUNK = "OFFEFF_VENUE_SHRUNK"
VARIANT_SHRUNK_OVERALL_PRE_LEAGUEEFF = "OFFEFF_SHRUNK_OVERALL_PRE_LEAGUEEFF"
ALL_VARIANTS = (
    VARIANT_DISABLED,
    VARIANT_CURRENT,
    VARIANT_SHRUNK_OVERALL,
    VARIANT_VENUE_ALIGNED,
    VARIANT_VENUE_SHRUNK,
    VARIANT_SHRUNK_OVERALL_PRE_LEAGUEEFF,
)


def _finite_positive(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0.0 else None


def _finite_nonnegative(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value >= 0.0 else None


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _outcome(home_goals: int, away_goals: int) -> str:
    if home_goals > away_goals:
        return "home"
    if home_goals < away_goals:
        return "away"
    return "draw"


@dataclass(frozen=True)
class OffEffPITObservation:
    """An immutable, settled row at the exact pre-OffEff pipeline stage."""

    match_id: int
    prediction_as_of: datetime
    kickoff: datetime
    league: str
    season: str | None
    home_team: str
    away_team: str
    pre_offeff_lambda_home: float
    pre_offeff_lambda_away: float
    home: Mapping[str, Any]
    away: Mapping[str, Any]
    home_goals: int
    away_goals: int
    is_cup: bool = False
    is_nt: bool = False
    match_league: str | None = None
    var_home: float | None = None
    var_away: float | None = None
    n_matches_for_variance: int | None = None
    metadata: Mapping[str, Any] | None = None

    @property
    def outcome(self) -> str:
        return _outcome(self.home_goals, self.away_goals)

    @property
    def current_sample_size(self) -> int:
        return min(int(self.home.get("matches_played") or 0), int(self.away.get("matches_played") or 0))


def _ratio(side: Mapping[str, Any], *, source: str) -> float | None:
    if source == "overall_post_leagueeff":
        goals = _finite_nonnegative(side.get("overall_goals_pm"))
        xg = _finite_positive(side.get("overall_xg_pm_post_leagueeff"))
    elif source == "overall_pre_leagueeff":
        goals = _finite_nonnegative(side.get("overall_goals_pm"))
        xg = _finite_positive(side.get("overall_xg_pm_pre_leagueeff"))
    elif source == "venue":
        goals = _finite_nonnegative(side.get("venue_goals_pm"))
        xg = _finite_positive(side.get("venue_xg_pm_post_leagueeff"))
    else:
        raise ValueError(f"unknown OffEff ratio source: {source}")
    if goals is None or xg is None:
        return None
    # Keep the live integrity floor identical to the production guard.
    guarded = evaluate_offensive_efficiency(goals, xg)
    return guarded.raw_factor


def _clipped_ratio(raw_ratio: float | None) -> float:
    if raw_ratio is None or not math.isfinite(raw_ratio) or raw_ratio <= 0.0:
        return 1.0
    return max(OFFEFF_LOWER_CLAMP, min(OFFEFF_UPPER_CLAMP, raw_ratio))


def _current_factor(raw_ratio: float | None) -> float:
    """The frozen production formula, including its hard neutral band."""
    if raw_ratio is None:
        return 1.0
    # Delegate boundary semantics to the canonical production helper.
    result = evaluate_offensive_efficiency(raw_ratio, 1.0)
    return result.factor if result.applied else 1.0


def _shrunk_factor(raw_ratio: float | None, n: int, k: int) -> float:
    """Continuous log-space shrinkage; ``k`` is fitted only on train folds."""
    if k <= 0:
        raise ValueError("k must be positive")
    clipped = _clipped_ratio(raw_ratio)
    weight = max(0, int(n)) / (max(0, int(n)) + k)
    factor = math.exp(weight * math.log(clipped))
    if not math.isfinite(factor) or factor <= 0.0:
        raise ValueError("invalid shrunk OffEff factor")
    return factor


def variant_factors(observation: OffEffPITObservation, variant: str, *, k: int | None = None) -> tuple[float, float]:
    """Return home/away factors without mutating the frozen observation."""
    # ``adj_lambda`` is the production boundary where legacy OffEff is not
    # applicable.  Keep that boundary in every candidate rather than letting a
    # research variant mutate an opponent-adjusted side accidentally.
    def _eligible(side: Mapping[str, Any]) -> bool:
        return not bool(side.get("adj_lambda_present"))

    if variant == VARIANT_DISABLED:
        return 1.0, 1.0
    if variant == VARIANT_CURRENT:
        return (
            _current_factor(_ratio(observation.home, source="overall_post_leagueeff")) if _eligible(observation.home) else 1.0,
            _current_factor(_ratio(observation.away, source="overall_post_leagueeff")) if _eligible(observation.away) else 1.0,
        )
    if variant == VARIANT_VENUE_ALIGNED:
        return (
            _current_factor(_ratio(observation.home, source="venue")) if _eligible(observation.home) else 1.0,
            _current_factor(_ratio(observation.away, source="venue")) if _eligible(observation.away) else 1.0,
        )
    if variant not in {
        VARIANT_SHRUNK_OVERALL,
        VARIANT_VENUE_SHRUNK,
        VARIANT_SHRUNK_OVERALL_PRE_LEAGUEEFF,
    }:
        raise ValueError(f"unsupported OffEff variant: {variant}")
    if k is None:
        raise ValueError(f"{variant} requires a train-fitted k")
    source = {
        VARIANT_SHRUNK_OVERALL: "overall_post_leagueeff",
        VARIANT_VENUE_SHRUNK: "venue",
        VARIANT_SHRUNK_OVERALL_PRE_LEAGUEEFF: "overall_pre_leagueeff",
    }[variant]
    return (
        _shrunk_factor(_ratio(observation.home, source=source), observation.home.get("matches_played") or 0, k) if _eligible(observation.home) else 1.0,
        _shrunk_factor(_ratio(observation.away, source=source), observation.away.get("matches_played") or 0, k) if _eligible(observation.away) else 1.0,
    )


def evaluate_variant(observation: OffEffPITObservation, variant: str, *, k: int | None = None) -> dict[str, Any]:
    """Apply exactly one candidate at the frozen pre-OffEff lambda stage."""
    h_factor, a_factor = variant_factors(observation, variant, k=k)
    lam_h = observation.pre_offeff_lambda_home * h_factor
    lam_a = observation.pre_offeff_lambda_away * a_factor
    if not all(math.isfinite(v) and v > 0 for v in (lam_h, lam_a)):
        raise ValueError("candidate produced an invalid lambda")
    markets = _compute_ensemble_markets(
        lam_h, lam_a,
        var_home=observation.var_home,
        var_away=observation.var_away,
        n_matches=observation.n_matches_for_variance,
        is_cup=observation.is_cup,
        is_nt=observation.is_nt,
        match_league=observation.match_league or observation.league,
    )
    probs = markets["p1x2_exact"]
    actual = observation.outcome
    return {
        "match_id": observation.match_id,
        "variant": variant,
        "k": k,
        "lambda_home": lam_h,
        "lambda_away": lam_a,
        "home_factor": h_factor,
        "away_factor": a_factor,
        "probs": probs,
        "actual": actual,
        "log_loss": -math.log(max(1e-12, probs[actual])),
        "brier": sum((probs[key] - float(key == actual)) ** 2 for key in ("home", "draw", "away")) / 3.0,
        "poisson_score_log_likelihood": (
            observation.home_goals * math.log(lam_h) - lam_h - math.lgamma(observation.home_goals + 1)
            + observation.away_goals * math.log(lam_a) - lam_a - math.lgamma(observation.away_goals + 1)
        ),
        "home_goals_error": lam_h - observation.home_goals,
        "away_goals_error": lam_a - observation.away_goals,
        "sample_size": observation.current_sample_size,
        "raw_efficiency_home": _ratio(observation.home, source="overall_post_leagueeff"),
        "raw_efficiency_away": _ratio(observation.away, source="overall_post_leagueeff"),
        "is_cup": observation.is_cup,
        "is_nt": observation.is_nt,
        "cross_league_fallback": bool((observation.metadata or {}).get("competition_fallback")),
    }


def _ece(rows: Sequence[dict[str, Any]], bins: int = 10) -> float | None:
    if not rows:
        return None
    buckets: dict[tuple[str, int], list[float]] = defaultdict(list)
    for row in rows:
        for outcome in ("home", "draw", "away"):
            p = row["probs"][outcome]
            bucket = min(int(p * bins), bins - 1)
            buckets[(outcome, bucket)].append(float(row["actual"] == outcome) - p)
    total = len(rows) * 3
    return sum(abs(sum(values) / len(values)) * len(values) / total for values in buckets.values())


def _reliability(rows: Sequence[dict[str, Any]], bins: int = 10) -> list[dict[str, Any]]:
    bucketed: dict[tuple[str, int], list[tuple[float, float]]] = defaultdict(list)
    for row in rows:
        for outcome in ("home", "draw", "away"):
            probability = row["probs"][outcome]
            bucketed[(outcome, min(int(probability * bins), bins - 1))].append(
                (probability, float(row["actual"] == outcome))
            )
    report = []
    for (outcome, bucket), values in sorted(bucketed.items()):
        report.append({
            "outcome": outcome,
            "bucket": f"{bucket / bins:.1f}-{(bucket + 1) / bins:.1f}",
            "n": len(values),
            "mean_probability": mean(item[0] for item in values),
            "actual_rate": mean(item[1] for item in values),
        })
    return report


def summarize_rows(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"n": 0, "log_loss": None, "brier": None, "ece": None}
    return {
        "n": len(rows),
        "log_loss": mean(row["log_loss"] for row in rows),
        "brier": mean(row["brier"] for row in rows),
        "ece": _ece(rows),
        "reliability": _reliability(rows),
        "poisson_score_log_likelihood": mean(row["poisson_score_log_likelihood"] for row in rows),
        "mean_predicted_lambda_home": mean(row["lambda_home"] for row in rows),
        "mean_actual_goals_home": mean(row["lambda_home"] - row["home_goals_error"] for row in rows),
        "mean_predicted_lambda_away": mean(row["lambda_away"] for row in rows),
        "mean_actual_goals_away": mean(row["lambda_away"] - row["away_goals_error"] for row in rows),
    }


def _sample_bin(n: int) -> str:
    if n <= 2:
        return "0-2"
    if n <= 5:
        return "3-5"
    if n <= 10:
        return "6-10"
    if n <= 20:
        return "11-20"
    return "21+"


def _efficiency_bin(value: float | None) -> str:
    if value is None:
        return "unavailable"
    if 0.95 <= value <= 1.05:
        return "neutral"
    if 0.85 <= value < 0.95 or 1.05 < value <= 1.15:
        return "mild"
    return "extreme"


def _segment_metrics(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    groups: dict[str, dict[str, list[dict[str, Any]]]] = {
        "sample_size": defaultdict(list),
        "efficiency_magnitude": defaultdict(list),
        "competition_context": defaultdict(list),
    }
    for row in rows:
        groups["sample_size"][_sample_bin(row["sample_size"])].append(row)
        magnitude = "extreme" if "extreme" in {
            _efficiency_bin(row["raw_efficiency_home"]), _efficiency_bin(row["raw_efficiency_away"])
        } else "mild" if "mild" in {
            _efficiency_bin(row["raw_efficiency_home"]), _efficiency_bin(row["raw_efficiency_away"])
        } else "neutral"
        groups["efficiency_magnitude"][magnitude].append(row)
        competition = (
            "national_team" if row["is_nt"] else "cross_league_fallback" if row["cross_league_fallback"]
            else "cup" if row["is_cup"] else "domestic_same_league"
        )
        groups["competition_context"][competition].append(row)
    return {
        group_name: {label: summarize_rows(group_rows) for label, group_rows in labels.items()}
        for group_name, labels in groups.items()
    }


def _clamp_audit(observations: Sequence[OffEffPITObservation]) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[float]] = defaultdict(list)
    for observation in observations:
        for side in (observation.home, observation.away):
            raw = _ratio(side, source="overall_post_leagueeff")
            if raw is not None:
                buckets[_sample_bin(int(side.get("matches_played") or 0))].append(raw)
    return {
        label: {
            "n": len(values),
            "median_raw_factor": median(values),
            "p90_raw_factor": sorted(values)[max(0, math.ceil(len(values) * .9) - 1)],
            "fraction_lower_clamp": sum(value <= OFFEFF_LOWER_CLAMP for value in values) / len(values),
            "fraction_upper_clamp": sum(value >= OFFEFF_UPPER_CLAMP for value in values) / len(values),
        }
        for label, values in buckets.items() if values
    }


def fit_k_training(observations: Sequence[OffEffPITObservation], variant: str, *, k_grid: Sequence[int] = K_GRID) -> int:
    """Select ``k`` from training observations only, using log loss then Brier."""
    if variant not in {VARIANT_SHRUNK_OVERALL, VARIANT_VENUE_SHRUNK, VARIANT_SHRUNK_OVERALL_PRE_LEAGUEEFF}:
        raise ValueError("k selection only applies to shrinkage variants")
    if not observations:
        raise ValueError("cannot fit k without training observations")
    candidates = []
    for k in k_grid:
        rows = [evaluate_variant(obs, variant, k=int(k)) for obs in observations]
        summary = summarize_rows(rows)
        candidates.append((summary["log_loss"], summary["brier"], int(k)))
    return min(candidates)[2]


def expanding_walk_forward_splits(observations: Sequence[OffEffPITObservation], folds: int) -> list[tuple[list[OffEffPITObservation], list[OffEffPITObservation]]]:
    """Expanding chronological splits; matches cannot cross a train/test boundary."""
    ordered = sorted(observations, key=lambda row: (row.prediction_as_of, row.match_id))
    if folds < 1 or len(ordered) < 3:
        return []
    # Reserve the first 1/(folds+1) for training and partition the remainder.
    initial = max(1, len(ordered) // (folds + 1))
    remaining = len(ordered) - initial
    test_size = max(1, remaining // folds)
    splits = []
    start = initial
    for _ in range(folds):
        end = min(len(ordered), start + test_size)
        if start == 0 or start >= end:
            break
        train, test = ordered[:start], ordered[start:end]
        if train[-1].kickoff >= test[0].prediction_as_of:
            # Prediction-as-of ordering alone is not enough if a delayed record
            # leaks a match outcome into train. Refuse that fold.
            start = end
            continue
        splits.append((train, test))
        start = end
    return splits


def _bootstrap_delta(rows_a: Sequence[dict[str, Any]], rows_b: Sequence[dict[str, Any]], metric: str, *, seed: int = 17, samples: int = 1000) -> dict[str, float] | None:
    if len(rows_a) != len(rows_b) or not rows_a:
        return None
    differences = [a[metric] - b[metric] for a, b in zip(rows_a, rows_b)]
    rng = random.Random(seed)
    draws = []
    for _ in range(samples):
        draws.append(mean(differences[rng.randrange(len(differences))] for _ in differences))
    draws.sort()
    low = draws[int(0.025 * (samples - 1))]
    high = draws[int(0.975 * (samples - 1))]
    return {"estimate": mean(differences), "lower_ci": low, "upper_ci": high, "n": len(differences)}


def evaluate_walk_forward(observations: Sequence[OffEffPITObservation], *, variants: Sequence[str] = ALL_VARIANTS, folds: int = 3, k_grid: Sequence[int] = K_GRID) -> dict[str, Any]:
    """Run research-only walk-forward selection; no production write or mutation."""
    splits = expanding_walk_forward_splits(observations, folds)
    if not splits:
        return {
            "status": "INSUFFICIENT_PIT_DATA",
            "reason": "MINIMUM_TEMPORAL_FOLDS_UNAVAILABLE",
            "observations": len(observations),
            "folds": [],
            "metrics": {},
            "segmentation": {},
            "early_season_clamp_audit": _clamp_audit(observations),
            "comparisons_vs_disabled": {},
            "policy_identity": {"offeff_policy_version": POLICY_IDENTITY_VERSION},
        }
    aggregate: dict[str, list[dict[str, Any]]] = defaultdict(list)
    selected_k: dict[str, list[int]] = defaultdict(list)
    fold_reports = []
    for fold_index, (train, test) in enumerate(splits, start=1):
        rows_by_variant: dict[str, list[dict[str, Any]]] = {}
        fold_k: dict[str, int | None] = {}
        for variant in variants:
            k = None
            if variant in {VARIANT_SHRUNK_OVERALL, VARIANT_VENUE_SHRUNK, VARIANT_SHRUNK_OVERALL_PRE_LEAGUEEFF}:
                k = fit_k_training(train, variant, k_grid=k_grid)
                selected_k[variant].append(k)
            fold_k[variant] = k
            rows = [evaluate_variant(obs, variant, k=k) for obs in test]
            rows_by_variant[variant] = rows
            aggregate[variant].extend(rows)
        fold_reports.append({
            "fold": fold_index,
            "train_n": len(train),
            "test_n": len(test),
            "train_end": train[-1].prediction_as_of.isoformat(),
            "test_start": test[0].prediction_as_of.isoformat(),
            "selected_k": fold_k,
            "metrics": {variant: summarize_rows(rows) for variant, rows in rows_by_variant.items()},
        })
    baseline = aggregate[VARIANT_DISABLED]
    summaries = {variant: summarize_rows(rows) for variant, rows in aggregate.items()}
    comparisons = {}
    for variant, rows in aggregate.items():
        if variant == VARIANT_DISABLED:
            continue
        comparisons[variant] = {
            "delta_log_loss_vs_disabled": _bootstrap_delta(rows, baseline, "log_loss"),
            "delta_brier_vs_disabled": _bootstrap_delta(rows, baseline, "brier"),
        }
    return {
        "status": "COMPLETE",
        "observations": len(observations),
        "folds": fold_reports,
        "selected_k_by_variant": {name: values for name, values in selected_k.items()},
        "metrics": summaries,
        "segmentation": {variant: _segment_metrics(rows) for variant, rows in aggregate.items()},
        "early_season_clamp_audit": _clamp_audit(observations),
        "comparisons_vs_disabled": comparisons,
        "policy_identity": {
            "offeff_policy_version": POLICY_IDENTITY_VERSION,
            "ratio_source": "variant_bound",
            "sample_weight_policy": "w=n/(n+k)",
            "k": "fold_train_selected",
            "lower_cap": OFFEFF_LOWER_CLAMP,
            "upper_cap": OFFEFF_UPPER_CLAMP,
            "neutral_band_policy": "variant_bound",
            "leagueeff_interaction": "variant_bound",
        },
        "used_for_final_prediction": False,
        "production_write": False,
    }


def observation_from_frozen_payload(payload: Mapping[str, Any]) -> OffEffPITObservation | tuple[None, str]:
    """Validate one persisted capture; never infer missing frozen quantities."""
    prediction_as_of = _parse_datetime(payload.get("prediction_as_of"))
    kickoff = _parse_datetime(payload.get("kickoff"))
    if prediction_as_of is None:
        return None, "PREDICTION_AS_OF_MISSING"
    if kickoff is None:
        return None, "KICKOFF_MISSING"
    if prediction_as_of >= kickoff:
        return None, "POST_KICKOFF_PREDICTION"
    required = ("pre_offeff_lambda_home", "pre_offeff_lambda_away", "home", "away", "home_goals", "away_goals")
    if any(payload.get(key) is None for key in required):
        return None, "FROZEN_PRE_OFFEFF_INPUT_MISSING"
    lam_h = _finite_positive(payload.get("pre_offeff_lambda_home"))
    lam_a = _finite_positive(payload.get("pre_offeff_lambda_away"))
    if lam_h is None or lam_a is None:
        return None, "FROZEN_PRE_OFFEFF_LAMBDA_INVALID"
    try:
        return OffEffPITObservation(
            match_id=int(payload["match_id"]), prediction_as_of=prediction_as_of, kickoff=kickoff,
            league=str(payload.get("league") or "unknown"), season=payload.get("season"),
            home_team=str(payload.get("home_team") or ""), away_team=str(payload.get("away_team") or ""),
            pre_offeff_lambda_home=lam_h, pre_offeff_lambda_away=lam_a,
            home=dict(payload["home"]), away=dict(payload["away"]),
            home_goals=int(payload["home_goals"]), away_goals=int(payload["away_goals"]),
            is_cup=bool(payload.get("is_cup")), is_nt=bool(payload.get("is_nt")),
            match_league=payload.get("match_league"), var_home=payload.get("var_home"),
            var_away=payload.get("var_away"), n_matches_for_variance=payload.get("n_matches_for_variance"),
            metadata=dict(payload.get("metadata") or {}),
        )
    except (TypeError, ValueError):
        return None, "FROZEN_PAYLOAD_INVALID"


__all__ = [
    "ALL_VARIANTS", "K_GRID", "OffEffPITObservation", "POLICY_IDENTITY_VERSION",
    "VARIANT_CURRENT", "VARIANT_DISABLED", "VARIANT_SHRUNK_OVERALL",
    "VARIANT_SHRUNK_OVERALL_PRE_LEAGUEEFF", "VARIANT_VENUE_ALIGNED", "VARIANT_VENUE_SHRUNK",
    "evaluate_variant", "evaluate_walk_forward", "expanding_walk_forward_splits",
    "fit_k_training", "observation_from_frozen_payload", "variant_factors",
]
