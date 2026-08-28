"""Leakage-safe historical reconstruction and fitting for UEFA phase policy.

This module is deliberately pure: provider fetching and filesystem writes live
in ``backend.tools.fit_uefa_phase_policy``.  Reconstructed rows can train or
validate an artifact, but the runtime resolver will never treat them as
forward point-in-time evidence for an individual prediction.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import random
from datetime import datetime, timezone
import hashlib
import json
import math
from typing import Any, Iterable, Mapping

from backend.core.prediction.uefa_phase_policy import (
    UEFA_PHASE_POLICY_VERSION,
    UEFA_PRIMARY_HOLDOUT_METRICS as PRIMARY_METRICS,
    artifact_checksum,
    phase_identity,
)


TRAINING_SEASON = "2024-2025"
HOLDOUT_SEASON = "2025-2026"
MIN_EXACT_TRAIN = 30
MIN_EXACT_HOLDOUT = 15
MIN_FAMILY_TRAIN = 30
MIN_FAMILY_HOLDOUT = 15
PRIOR_MATCHES = 30.0
# PRIMARY_METRICS is imported from uefa_phase_policy: the loader enforces the
# same pair it is fitted against.  Same statistic as the domestic-cup gate.
BOOTSTRAP_SAMPLES = 2000
BOOTSTRAP_SEED = 20260828

_SOURCE_FACTORS = {
    "UCL": {"home": 0.97, "away": 0.94},
    "UEL": {"home": 0.95, "away": 0.90},
    "UECL": {"home": 0.93, "away": 0.88},
}
_CONFIDENCE_CAPS = {
    "1x2": 0.55,
    "eu_handicap": 0.60,
    "over_under": 0.65,
    "btts": 0.65,
}
_ROUND_MAP = {
    "qualification round 1": ("QUALIFYING", "FIRST_QUALIFYING_ROUND"),
    "qualification round 2": ("QUALIFYING", "SECOND_QUALIFYING_ROUND"),
    "qualification round 3": ("QUALIFYING", "THIRD_QUALIFYING_ROUND"),
    "round of 16": ("KNOCKOUT_PHASE", "ROUND_OF_16"),
    "quarterfinals": ("KNOCKOUT_PHASE", "QUARTER_FINALS"),
    "quarter-finals": ("KNOCKOUT_PHASE", "QUARTER_FINALS"),
    "semifinals": ("KNOCKOUT_PHASE", "SEMI_FINALS"),
    "semi-finals": ("KNOCKOUT_PHASE", "SEMI_FINALS"),
    "final": ("KNOCKOUT_PHASE", "FINAL"),
}


def _event_time(event: Mapping[str, Any]) -> datetime | None:
    try:
        return datetime.fromtimestamp(
            int(event["startTimestamp"]), tz=timezone.utc,
        ).replace(tzinfo=None)
    except (KeyError, TypeError, ValueError, OSError):
        return None


def _score(event: Mapping[str, Any], side: str) -> int | None:
    value = dict(event.get(f"{side}Score") or {}).get("normaltime")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _stage_round(event: Mapping[str, Any]) -> tuple[str | None, str | None, str]:
    info = dict(event.get("roundInfo") or {})
    text = str(info.get("name") or info.get("slug") or "").strip().casefold()
    normalized = text.replace("-", " ")
    if normalized in _ROUND_MAP:
        stage, round_code = _ROUND_MAP[normalized]
        return stage, round_code, "PROVIDER_ROUND_NAME"
    if normalized in {"playoff round", "play off round"}:
        occurred = _event_time(event)
        # Sofa round=636 is reused for two semantically different rounds.  Date
        # is accepted only in this offline reconstruction; runtime stays
        # unresolved/generic without independent structured evidence.
        if occurred and occurred.month in {7, 8}:
            return "QUALIFYING", "QUALIFYING_PLAY_OFFS", "HISTORICAL_SEASON_CALENDAR"
        if occurred and occurred.month in {1, 2}:
            return "KNOCKOUT_PHASE", "KNOCKOUT_PHASE_PLAY_OFFS", "HISTORICAL_SEASON_CALENDAR"
        return None, None, "AMBIGUOUS_PLAY_OFF"
    round_number = info.get("round")
    try:
        round_number = int(round_number)
    except (TypeError, ValueError):
        round_number = None
    occurred = _event_time(event)
    if round_number and occurred and occurred.month in {9, 10, 11, 12, 1}:
        return "LEAGUE_PHASE", "LEAGUE_PHASE", "PROVIDER_MATCHDAY_AND_CALENDAR"
    return None, None, "UNRESOLVED"


def reconstruct_sofascore_rows(
    collections: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize cached Sofa events into regulation-only research rows."""
    output: list[dict[str, Any]] = []
    for collection in collections:
        competition = str(collection.get("competition_code") or "").upper()
        season = str(collection.get("season_key") or "")
        events = {
            str(event.get("id")): dict(event)
            for event in collection.get("events") or ()
            if isinstance(event, Mapping) and event.get("id") is not None
        }
        referenced = {
            str(event.get("previousLegEventId"))
            for event in events.values() if event.get("previousLegEventId") is not None
        }
        for event_id, event in sorted(
            events.items(), key=lambda item: (_event_time(item[1]) or datetime.max, item[0]),
        ):
            status = str(dict(event.get("status") or {}).get("type") or "").casefold()
            home_goals, away_goals = _score(event, "home"), _score(event, "away")
            if status != "finished" or home_goals is None or away_goals is None:
                continue
            stage, round_code, reconstruction_source = _stage_round(event)
            if stage is None or round_code is None:
                continue
            if round_code == "LEAGUE_PHASE":
                match_format, leg = "LEAGUE_SINGLE_MATCH", None
            elif round_code == "FINAL":
                match_format, leg = "SINGLE_LEG_FINAL", None
            else:
                match_format = "TWO_LEG"
                leg = 2 if event.get("previousLegEventId") is not None else (
                    1 if event_id in referenced else None
                )
            state: dict[str, Any] = {
                "competition_code": competition,
                "season_key": season,
                "stage_code": stage,
                "round_code": round_code,
                "match_format": match_format,
                "leg_number": leg,
            }
            previous_id = event.get("previousLegEventId")
            if leg == 2 and previous_id is not None:
                previous = events.get(str(previous_id))
                if previous:
                    previous_scores = {
                        str(dict(previous.get("homeTeam") or {}).get("id")): _score(previous, "home"),
                        str(dict(previous.get("awayTeam") or {}).get("id")): _score(previous, "away"),
                    }
                    current_home = str(dict(event.get("homeTeam") or {}).get("id"))
                    current_away = str(dict(event.get("awayTeam") or {}).get("id"))
                    state["aggregate_home_before"] = previous_scores.get(current_home)
                    state["aggregate_away_before"] = previous_scores.get(current_away)
            exact_key, family_key = phase_identity(state)
            if exact_key is None or family_key is None:
                continue
            occurred = _event_time(event)
            output.append({
                **state,
                "event_id": event_id,
                "occurred_at": occurred.isoformat() if occurred else None,
                "home_goals": home_goals,
                "away_goals": away_goals,
                "result_1x2": (
                    "home" if home_goals > away_goals
                    else "away" if away_goals > home_goals else "draw"
                ),
                "btts": home_goals > 0 and away_goals > 0,
                "over_2_5": home_goals + away_goals > 2,
                "phase_key": exact_key,
                "family_key": family_key,
                "evidence_mode": "RECONSTRUCTED",
                "prediction_eligible": False,
                "reconstruction_source": reconstruction_source,
            })
    return output


def _rate(rows: list[Mapping[str, Any]], key: str) -> float:
    return sum(bool(row[key]) for row in rows) / len(rows)


def _means(rows: list[Mapping[str, Any]]) -> dict[str, float]:
    return {
        "home": sum(float(row["home_goals"]) for row in rows) / len(rows),
        "away": sum(float(row["away_goals"]) for row in rows) / len(rows),
    }


def _outcome_prior(rows: list[Mapping[str, Any]]) -> dict[str, float]:
    counts = Counter(str(row["result_1x2"]) for row in rows)
    return {key: 100.0 * counts[key] / len(rows) for key in ("home", "draw", "away")}


def _logit(value: float) -> float:
    bounded = max(1e-6, min(1.0 - 1e-6, value))
    return math.log(bounded / (1.0 - bounded))


def _profile(
    rows: list[Mapping[str, Any]],
    baseline: Mapping[str, Any],
    *,
    eligible: bool,
    sample_source: str,
) -> dict[str, Any]:
    n = len(rows)
    weight = n / (n + PRIOR_MATCHES)
    raw_means = _means(rows)
    base_means = dict(baseline["goal_means"])
    shrunk_means = {
        side: weight * raw_means[side] + (1.0 - weight) * float(base_means[side])
        for side in ("home", "away")
    }
    raw_prior = _outcome_prior(rows)
    base_prior = dict(baseline["one_x_two_prior"])
    prior = {
        key: round(weight * raw_prior[key] + (1.0 - weight) * float(base_prior[key]), 4)
        for key in ("home", "draw", "away")
    }
    raw_btts, raw_o25 = _rate(rows, "btts"), _rate(rows, "over_2_5")
    base_btts, base_o25 = float(baseline["btts_rate"]), float(baseline["over_2_5_rate"])
    shrunk_btts = weight * raw_btts + (1.0 - weight) * base_btts
    shrunk_o25 = weight * raw_o25 + (1.0 - weight) * base_o25
    # venue_blend is NOT fitted here.  It would be a second encoding of the
    # very same home-away gap that ``lambda_factors`` already carries in full
    # (both are derived from ``shrunk_means``), and runtime applies the blend
    # *before* the factors -- so a fitted value compresses the gap twice.  The
    # holdout evaluation below never applied it either, which means a fitted
    # value would ship a transform that was never validated.  Neutrality is a
    # structural rule read from competition state at runtime, exactly as the
    # ALL:FINAL_NEUTRAL profile below already documents.
    return {
        "eligible": bool(eligible),
        "structural_only": False,
        "sample_source": sample_source,
        "train_matches": n,
        "shrinkage_prior_matches": PRIOR_MATCHES,
        "venue_blend": 0.0,
        "lambda_factors": {
            side: round(shrunk_means[side] / max(float(base_means[side]), 0.05), 4)
            for side in ("home", "away")
        },
        "one_x_two_prior": prior,
        "btts_logit_delta": round(_logit(shrunk_btts) - _logit(base_btts), 6),
        "btts_threshold": 50.0,
        "over_2_5_logit_delta": round(_logit(shrunk_o25) - _logit(base_o25), 6),
        "raw_rates": {
            "home_goals": round(raw_means["home"], 4),
            "away_goals": round(raw_means["away"], 4),
            "btts": round(raw_btts, 6),
            "over_2_5": round(raw_o25, 6),
        },
    }


def _baseline(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "goal_means": _means(rows),
        "one_x_two_prior": _outcome_prior(rows),
        "btts_rate": _rate(rows, "btts"),
        "over_2_5_rate": _rate(rows, "over_2_5"),
    }


def _probabilities(profile: Mapping[str, Any], baseline: Mapping[str, Any]) -> dict[str, Any]:
    prior = dict(profile.get("one_x_two_prior") or baseline["one_x_two_prior"])
    total = sum(float(value) for value in prior.values()) or 100.0
    p1x2 = {key: float(prior[key]) / total for key in ("home", "draw", "away")}
    btts = 1.0 / (1.0 + math.exp(-(
        _logit(float(baseline["btts_rate"])) + float(profile.get("btts_logit_delta") or 0.0)
    )))
    o25 = 1.0 / (1.0 + math.exp(-(
        _logit(float(baseline["over_2_5_rate"])) + float(profile.get("over_2_5_logit_delta") or 0.0)
    )))
    factors = dict(profile.get("lambda_factors") or {})
    means = {
        side: float(baseline["goal_means"][side]) * float(factors.get(side, 1.0))
        for side in ("home", "away")
    }
    return {"p1x2": p1x2, "btts": btts, "over_2_5": o25, "goal_means": means}


def _row_metrics(row: Mapping[str, Any], pred: Mapping[str, Any]) -> dict[str, float]:
    """Per-match metric values, so holdout deltas can be bootstrapped pairwise."""
    outcome = str(row["result_1x2"])
    poisson_nll = goal_mae = 0.0
    for side in ("home", "away"):
        lam = max(float(pred["goal_means"][side]), 1e-6)
        goals = int(row[f"{side}_goals"])
        poisson_nll += lam - goals * math.log(lam) + math.lgamma(goals + 1)
        goal_mae += abs(lam - goals)
    return {
        "log_loss_1x2": -math.log(max(float(pred["p1x2"][outcome]), 1e-12)),
        "brier_1x2": sum(
            (float(probability) - float(key == outcome)) ** 2
            for key, probability in pred["p1x2"].items()
        ),
        "brier_btts": (float(pred["btts"]) - float(row["btts"])) ** 2,
        "brier_over_2_5": (float(pred["over_2_5"]) - float(row["over_2_5"])) ** 2,
        "poisson_nll": poisson_nll / 2.0,
        "goal_mae": goal_mae / 2.0,
    }


def _paired_row_metrics(
    rows: list[Mapping[str, Any]], control, candidate,
) -> list[tuple[dict[str, float], dict[str, float]]]:
    return [
        (_row_metrics(row, control(row)), _row_metrics(row, candidate(row)))
        for row in rows
    ]


def _metrics(
    rows: list[Mapping[str, Any]],
    selector,
) -> dict[str, float]:
    totals = Counter()
    for row in rows:
        for key, value in _row_metrics(row, selector(row)).items():
            totals[key] += value
    denominator = max(len(rows), 1)
    return {key: round(value / denominator, 6) for key, value in totals.items()}


def _quantile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = fraction * (len(ordered) - 1)
    low = int(math.floor(position))
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def _bootstrap_delta_ci(
    pairs: list[tuple[Mapping[str, float], Mapping[str, float]]],
    metric: str,
    *,
    samples: int = BOOTSTRAP_SAMPLES,
    random_seed: int = BOOTSTRAP_SEED,
) -> tuple[float, float]:
    """Paired percentile bootstrap of the mean candidate-minus-control delta.

    Mirrors ``domestic_cup_policy_evaluator._bootstrap_ci`` deliberately: the
    two rollouts must not answer "did this help?" with different statistics.
    """
    if not pairs:
        return (0.0, 0.0)
    deltas = [candidate[metric] - control[metric] for control, candidate in pairs]
    rng = random.Random(f"{random_seed}:{metric}:{len(pairs)}")
    size = len(deltas)
    means: list[float] = []
    for _ in range(max(100, int(samples))):
        total = 0.0
        for _ in range(size):
            total += deltas[rng.randrange(size)]
        means.append(total / size)
    return (round(_quantile(means, 0.025), 6), round(_quantile(means, 0.975), 6))


def _dataset_fingerprint(rows: list[Mapping[str, Any]]) -> str:
    material = [{
        key: row.get(key) for key in (
            "competition_code", "season_key", "event_id", "occurred_at",
            "phase_key", "family_key", "home_goals", "away_goals",
        )
    } for row in sorted(rows, key=lambda value: (
        str(value.get("season_key")), str(value.get("competition_code")), str(value.get("event_id")),
    ))]
    return hashlib.sha256(
        json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def fit_uefa_phase_artifact(
    rows: Iterable[Mapping[str, Any]],
    *,
    training_season: str = TRAINING_SEASON,
    holdout_season: str = HOLDOUT_SEASON,
    bootstrap_samples: int = BOOTSTRAP_SAMPLES,
) -> dict[str, Any]:
    """Fit shrinkage profiles and evaluate a fixed later-season holdout."""
    all_rows = [dict(row) for row in rows]
    train = [row for row in all_rows if row.get("season_key") == training_season]
    holdout = [row for row in all_rows if row.get("season_key") == holdout_season]
    competitions = sorted({str(row.get("competition_code")) for row in train})
    if not train or not holdout or not competitions:
        raise ValueError("UEFA_PHASE_TRAIN_AND_HOLDOUT_REQUIRED")
    generic_baselines = {
        competition: _baseline([
            row for row in train if row.get("competition_code") == competition
        ]) for competition in competitions
    }
    global_baseline = _baseline(train)
    holdout_exact = Counter(
        f"{row['competition_code']}:{row['phase_key']}" for row in holdout
    )
    holdout_family_comp = Counter(
        f"{row['competition_code']}:{row['family_key']}" for row in holdout
    )
    holdout_family_all = Counter(str(row["family_key"]) for row in holdout)
    profiles: dict[str, Any] = {}
    exact_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in train:
        exact_groups[f"{row['competition_code']}:{row['phase_key']}"].append(row)
    for key, group in sorted(exact_groups.items()):
        competition = key.split(":", 1)[0]
        eligible = len(group) >= MIN_EXACT_TRAIN and holdout_exact[key] >= MIN_EXACT_HOLDOUT
        profile = _profile(
            group, generic_baselines[competition], eligible=eligible,
            sample_source="COMPETITION_EXACT_PHASE",
        )
        profile["holdout_matches"] = holdout_exact[key]
        profiles[key] = profile

    fallback_profiles: dict[str, Any] = {}
    comp_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    all_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in train:
        comp_groups[f"{row['competition_code']}:{row['family_key']}"].append(row)
        all_groups[str(row["family_key"])].append(row)
    for key, group in sorted(comp_groups.items()):
        competition = key.split(":", 1)[0]
        eligible = len(group) >= MIN_FAMILY_TRAIN and holdout_family_comp[key] >= MIN_FAMILY_HOLDOUT
        profile = _profile(
            group, generic_baselines[competition], eligible=eligible,
            sample_source="COMPETITION_PHASE_FAMILY",
        )
        profile["holdout_matches"] = holdout_family_comp[key]
        fallback_profiles[key] = profile
    for family, group in sorted(all_groups.items()):
        key = f"ALL:{family}"
        eligible = len(group) >= MIN_FAMILY_TRAIN and holdout_family_all[family] >= MIN_FAMILY_HOLDOUT
        profile = _profile(
            group, global_baseline, eligible=eligible,
            sample_source="POOLED_PHASE_FAMILY",
        )
        profile["holdout_matches"] = holdout_family_all[family]
        fallback_profiles[key] = profile

    # Neutrality and lack of an aggregate are structural rules, not effects to
    # estimate from three annual finals.  Coefficients remain neutral until a
    # sufficiently large corpus exists, while venue_blend is forced by runtime.
    fallback_profiles["ALL:FINAL_NEUTRAL"] = {
        "eligible": True,
        "structural_only": True,
        "sample_source": "UEFA_FORMAT_REGISTRY",
        "train_matches": sum(row["family_key"] == "FINAL_NEUTRAL" for row in train),
        "holdout_matches": sum(row["family_key"] == "FINAL_NEUTRAL" for row in holdout),
        "venue_blend": 1.0,
        "lambda_factors": {"home": 1.0, "away": 1.0},
        "btts_logit_delta": 0.0,
        "btts_threshold": 50.0,
        "over_2_5_logit_delta": 0.0,
    }

    generic_profiles = {
        competition: {
            "source_lambda_factors": _SOURCE_FACTORS[competition],
            "one_x_two_prior": {
                key: round(value, 4)
                for key, value in generic_baselines[competition]["one_x_two_prior"].items()
            },
            "confidence_caps": _CONFIDENCE_CAPS,
            "training_goal_means": {
                key: round(value, 6)
                for key, value in generic_baselines[competition]["goal_means"].items()
            },
            "training_btts_rate": round(generic_baselines[competition]["btts_rate"], 6),
            "training_over_2_5_rate": round(
                generic_baselines[competition]["over_2_5_rate"], 6,
            ),
        }
        for competition in competitions
    }

    def selected_profile(row: Mapping[str, Any]) -> dict[str, Any] | None:
        competition = str(row["competition_code"])
        keys = (
            f"{competition}:{row['phase_key']}",
            f"{competition}:{row['family_key']}",
            f"ALL:{row['family_key']}",
        )
        return next((
            source[key] for key, source in (
                (keys[0], profiles), (keys[1], fallback_profiles),
                (keys[2], fallback_profiles),
            ) if key in source and source[key].get("eligible")
        ), None)

    def candidate(row: Mapping[str, Any]) -> dict[str, Any]:
        competition = str(row["competition_code"])
        profile = selected_profile(row) or {}
        return _probabilities(profile, generic_baselines[competition])

    def control(row: Mapping[str, Any]) -> dict[str, Any]:
        competition = str(row["competition_code"])
        return _probabilities({}, generic_baselines[competition])

    control_metrics = _metrics(holdout, control)
    candidate_metrics = _metrics(holdout, candidate)
    deltas = {
        key: round(candidate_metrics[key] - control_metrics[key], 6)
        for key in control_metrics
    }
    # A point estimate cannot say whether a delta in the third decimal is a
    # real effect or resampling noise, so every gate below reads the interval.
    paired = _paired_row_metrics(holdout, control, candidate)
    ci95 = {
        key: _bootstrap_delta_ci(paired, key, samples=bootstrap_samples)
        for key in control_metrics
    }
    # Coverage is an availability property, not a numerical-difference test.
    # A valid structural profile (or a fitted profile whose coefficients happen
    # to be neutral) still covers the state even when its predictions equal the
    # generic control exactly.
    covered = sum(selected_profile(row) is not None for row in holdout)
    coverage = covered / len(holdout)
    leakage_guard = max(
        str(row.get("occurred_at") or "") for row in train
    ) < min(str(row.get("occurred_at") or "") for row in holdout)
    bounds_valid = all(
        0.5 <= float(value) <= 1.5
        for profile in [*profiles.values(), *fallback_profiles.values()]
        for value in dict(profile.get("lambda_factors") or {}).values()
    )
    # Gate names state what they test.  The former "*_non_degrading" keys
    # actually tested "degrades by less than a tolerance" and passed while four
    # of six holdout metrics degraded; the former
    # "at_least_two_holdout_metrics_improve" was satisfied by a 2.2e-05 move in
    # brier_1x2, which is noise at this sample size.
    gates = {
        "chronological_split": leakage_guard,
        "minimum_training_rows": len(train) >= 500,
        "minimum_holdout_rows": len(holdout) >= 500,
        "profile_coverage_at_least_90pct": coverage >= 0.90,
        "coefficient_bounds": bounds_valid,
        "holdout_1x2_logloss_within_tolerance": deltas["log_loss_1x2"] <= 0.02,
        "holdout_btts_brier_within_tolerance": deltas["brier_btts"] <= 0.01,
        "holdout_ou_brier_within_tolerance": deltas["brier_over_2_5"] <= 0.01,
        "holdout_poisson_nll_within_tolerance": deltas["poisson_nll"] <= 0.05,
        # Safety: no metric may be significantly worse than control.
        "no_holdout_metric_significantly_degrades": all(
            interval[0] <= 0.0 for interval in ci95.values()
        ),
        # Evidence: the primary pair must be significantly better, not merely
        # pointing the right way in a decimal place the sample cannot resolve.
        # Strictly below zero, unlike the domestic-cup evidence gate: there the
        # arms are separate settled predictions and an exactly-zero delta is not
        # reachable, while here a profile can be numerically identical to
        # control, which yields the degenerate interval (0.0, 0.0).  "No
        # difference at all" must not be read as "significantly better".
        "primary_holdout_metrics_improve_significantly": all(
            ci95[metric][1] < 0.0 for metric in PRIMARY_METRICS
        ),
    }
    production_allowed = all(gates.values())
    published_profiles = {
        key: value for key, value in profiles.items() if value.get("eligible")
    }
    published_fallbacks = {
        key: value for key, value in fallback_profiles.items() if value.get("eligible")
    }
    artifact: dict[str, Any] = {
        "policy_version": UEFA_PHASE_POLICY_VERSION,
        "artifact_version": "uefa_phase_coefficients_20260826_v1",
        "status": "READY" if production_allowed else "INSUFFICIENT_EVIDENCE",
        "dataset_fingerprint": _dataset_fingerprint(all_rows),
        "training_method": "empirical_bayes_phase_shrinkage_v1",
        "training_season": training_season,
        "holdout_season": holdout_season,
        "minimums": {
            "exact_train": MIN_EXACT_TRAIN,
            "exact_holdout": MIN_EXACT_HOLDOUT,
            "family_train": MIN_FAMILY_TRAIN,
            "family_holdout": MIN_FAMILY_HOLDOUT,
            "shrinkage_prior_matches": PRIOR_MATCHES,
        },
        "dataset": {
            "training_rows": len(train),
            "holdout_rows": len(holdout),
            "competitions": competitions,
            "evidence_mode": "RECONSTRUCTED_RESEARCH_ONLY",
        },
        "validation_gates": gates,
        "holdout": {
            # What this holdout actually compares.  Both arms are CONSTANTS:
            # control is the competition-level goal/outcome baseline, candidate
            # is the phase-level one.  Production instead multiplies the same
            # factors onto a PER-MATCH lambda that already carries xG, DC team
            # ratings and venue splits -- so passing here does not establish
            # that the phase factor improves production.  Worse, the research
            # rows carry no team identity, so a "phase effect" cannot be
            # separated from the phase simply containing different teams; that
            # component is already inside the production lambda and would be
            # applied twice.  The instrument that answers the production
            # question is the forward evidence cycle, which compares CONTROL
            # and PHASE on the same production lambda per match.
            "control_definition": "competition_level_constant",
            "candidate_definition": "phase_level_constant",
            "team_identity_available": False,
            "limitations": [
                "UEFA_PHASE_HOLDOUT_IS_CONSTANT_VS_CONSTANT",
                "UEFA_PHASE_HOLDOUT_HAS_NO_TEAM_IDENTITY",
                "UEFA_PHASE_HOLDOUT_IS_NOT_A_PRODUCTION_LAMBDA_COMPARISON",
            ],
            "ci95_candidate_minus_control": {
                key: list(value) for key, value in ci95.items()
            },
            "bootstrap_samples": max(100, int(bootstrap_samples)),
            "bootstrap_seed": BOOTSTRAP_SEED,
            "primary_metrics": list(PRIMARY_METRICS),
            "control": control_metrics,
            "candidate": candidate_metrics,
            "delta_candidate_minus_control": deltas,
            "profile_coverage": round(coverage, 6),
        },
        "rejected_profile_counts": {
            "exact": len(profiles) - len(published_profiles),
            "fallback": len(fallback_profiles) - len(published_fallbacks),
        },
        "generic_profiles": generic_profiles,
        "profiles": published_profiles,
        "fallback_profiles": published_fallbacks,
        "production_allowed": production_allowed,
        "reason_codes": [] if production_allowed else [
            key for key, passed in gates.items() if not passed
        ],
    }
    artifact["artifact_checksum"] = artifact_checksum(artifact)
    return artifact


__all__ = (
    "HOLDOUT_SEASON",
    "TRAINING_SEASON",
    "fit_uefa_phase_artifact",
    "reconstruct_sofascore_rows",
)
