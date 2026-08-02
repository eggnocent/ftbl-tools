"""Read-only paired replay for non-goal prior-season xG estimates.

The two arms share the same finished match, current-season pre-kickoff inputs,
seasonal blending schedule, and Poisson calculation.  They differ only in the
prior-season xG resolution:

* ``legacy_goal_proxy`` recreates the former missing-xG fallback;
* ``prior_xg_resolver`` uses native xG or the materialized non-goal estimate.

Usage:
    PYTHONPATH=. venv/bin/python -m backend.tools.replay_prior_xg_estimates \
        --sample-size 100 --output-json reports/prior_xg_replay_100.json
"""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from statistics import mean
from typing import Any, Iterable

import numpy as np

from backend.core.prediction.prior_xg_resolver import MODEL_VERSION, resolve_prior_xg
from backend.core.prediction.seasonal_stats_blend import LAMBDA_RATE_KEYS, blend_lambda_inputs, prior_season_key
from backend.models.database import Match, SessionLocal, TeamStats, TeamXgEstimate
from backend.scraper.espn import season_date_bounds
from backend.services.prediction_service import PredictionService
from backend.services.team_identity_service import resolve_team_stats_row


TOOL_VERSION = "prior_xg_paired_replay_v1"
MIN_PER_LEAGUE = 5
BOOTSTRAP_SAMPLES = 1_000
BOOTSTRAP_SEED = 20260802
MAX_GOALS = 10


def _number(value: Any) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _season_is_prior(prior_season: str, target_season: str, kickoff_at: datetime | None = None) -> bool:
    """Verify prior season ended before both target season and actual kickoff."""
    try:
        _, prior_end = season_date_bounds(prior_season)
        target_start, _ = season_date_bounds(target_season)
    except (TypeError, ValueError):
        return False
    return prior_end < target_start and (kickoff_at is None or prior_end < kickoff_at)


def _match_prior_stats(
    db: Any,
    match: Match,
    team_name: str,
    canonical_team_id: int | None,
) -> TeamStats | None:
    prior = prior_season_key(match.season)
    if not prior:
        return None
    row = resolve_team_stats_row(
        db, team_name, match.league,
        canonical_team_id=canonical_team_id,
        preferred_season=prior,
        excluded_seasons=("PIT", "NT_PIT"),
    )
    if row and row.season == prior:
        return row
    # Historical provider roster ingestion is exact on this triple.  It is a
    # safe fallback when a canonical mapping is absent/stale; no fuzzy name or
    # cross-league lookup is permitted in replay.
    return (
        db.query(TeamStats)
        .filter(
            TeamStats.team_name == team_name,
            TeamStats.league == match.league,
            TeamStats.season == prior,
            TeamStats.matches_played > 0,
        )
        .order_by(TeamStats.id)
        .first()
    )


def _estimate_by_row_id(db: Any) -> set[int]:
    return {
        item[0]
        for item in db.query(TeamXgEstimate.team_stats_id)
        .filter(TeamXgEstimate.model_version == MODEL_VERSION)
        .all()
    }


def _candidate_match_ids(db: Any) -> tuple[list[Match], Counter[str]]:
    """Return ended matches where at least one exact prior-team row has estimate."""
    estimate_ids = _estimate_by_row_id(db)
    if not estimate_ids:
        return [], Counter()
    matches = (
        db.query(Match)
        .filter(
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            Match.match_date.isnot(None),
            Match.season.isnot(None),
        )
        .order_by(Match.match_date, Match.id)
        .all()
    )
    # One bulk map avoids an N×2 identity query during cohort selection.  Replay
    # itself still uses the canonical resolver and re-validates the chosen rows.
    keys = {
        (row.league, row.season, row.team_name): row.id
        for row in db.query(TeamStats)
        .filter(TeamStats.matches_played > 0)
        .all()
    }
    selected: list[Match] = []
    by_league: Counter[str] = Counter()
    for match in matches:
        prior = prior_season_key(match.season)
        if not prior or not _season_is_prior(prior, match.season, match.match_date):
            continue
        home_id = keys.get((match.league, prior, match.home_team))
        away_id = keys.get((match.league, prior, match.away_team))
        # Both teams must have a same-league prior baseline.  A promoted team
        # would require a separate league-fallback experiment and cannot form a
        # clean team-vs-team paired comparison in this first cohort.
        if home_id is not None and away_id is not None and (home_id in estimate_ids or away_id in estimate_ids):
            selected.append(match)
            by_league[match.league] += 1
    return selected, by_league


def allocate_stratified_quota(capacity: dict[str, int], sample_size: int, minimum: int = MIN_PER_LEAGUE) -> dict[str, int]:
    """Deterministic min-per-league plus proportional largest-remainder quota."""
    active = {league: count for league, count in capacity.items() if count > 0}
    if sample_size <= 0 or not active:
        return {}
    total_available = sum(active.values())
    target = min(sample_size, total_available)
    quota = {league: min(minimum, count) for league, count in active.items()}
    if sum(quota.values()) > target:
        # Fewer slots than the minimum allocation: rotate stable league order.
        quota = {league: 0 for league in sorted(active)}
        for league in sorted(active)[:target]:
            quota[league] = 1
        return quota
    remaining = target - sum(quota.values())
    room = {league: active[league] - quota[league] for league in active}
    while remaining > 0 and any(value > 0 for value in room.values()):
        weight_total = sum(value for value in room.values() if value > 0)
        shares = {
            league: (remaining * value / weight_total if value > 0 else 0.0)
            for league, value in room.items()
        }
        grants = {league: min(room[league], int(math.floor(shares[league]))) for league in room}
        granted = sum(grants.values())
        if granted == 0:
            for league in sorted(room, key=lambda key: (-(shares[key] % 1), key)):
                if remaining == 0:
                    break
                if room[league] > 0:
                    grants[league] += 1
                    remaining -= 1
        else:
            remaining -= granted
        for league, grant in grants.items():
            quota[league] += grant
            room[league] -= grant
    return {league: count for league, count in quota.items() if count > 0}


def select_stratified_cohort(matches: list[Match], sample_size: int) -> tuple[list[Match], dict[str, int]]:
    grouped: dict[str, list[Match]] = defaultdict(list)
    for match in sorted(matches, key=lambda item: (item.match_date, item.id)):
        grouped[match.league].append(match)
    quota = allocate_stratified_quota({league: len(rows) for league, rows in grouped.items()}, sample_size)
    selected: list[Match] = []
    for league in sorted(quota):
        rows, take = grouped[league], quota[league]
        # Evenly spread selections through each league's calendar, avoiding a
        # recency-only cohort while remaining deterministic.
        indices = [min(len(rows) - 1, int(index * len(rows) / take)) for index in range(take)]
        selected.extend(rows[index] for index in indices)
    return sorted(selected, key=lambda item: (item.match_date, item.id)), quota


def _legacy_rates(stats: TeamStats) -> dict[str, float]:
    """Pre-resolver baseline shape; goal proxy is applied after blending."""
    values: dict[str, float] = {}
    for key in LAMBDA_RATE_KEYS:
        value = getattr(stats, key, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            values[key] = float(value)
    if _number(values.get("xg_per_match")) is None:
        value = _number(getattr(stats, "sc_xg_per_match", None))
        if value is not None:
            values["xg_per_match"] = value
    if _number(values.get("xga_per_match")) is None:
        value = _number(getattr(stats, "sc_xga_per_match", None))
        if value is not None:
            values["xga_per_match"] = value
    return values


def _legacy_goal_proxy(values: dict[str, Any]) -> dict[str, Any]:
    result = dict(values)
    gf, ga = _number(result.get("avg_goals_for")), _number(result.get("avg_goals_against"))
    if _number(result.get("xg_per_match")) is None:
        result["xg_per_match"] = gf
    if _number(result.get("xga_per_match")) is None:
        result["xga_per_match"] = ga
    for venue in ("home", "away"):
        if _number(result.get(f"xg_{venue}_pm")) is None:
            result[f"xg_{venue}_pm"] = _number(result.get(f"gf_{venue}_pm")) or result.get("xg_per_match")
        if _number(result.get(f"xga_{venue}_pm")) is None:
            result[f"xga_{venue}_pm"] = _number(result.get(f"ga_{venue}_pm")) or result.get("xga_per_match")
    return result


def _candidate_rates(db: Any, stats: TeamStats) -> tuple[dict[str, float], dict[str, Any]]:
    rates = _legacy_rates(stats)
    resolved, provenance = resolve_prior_xg(db, stats)
    if resolved:
        rates.update(resolved)
    return rates, provenance


def _league_legacy_baseline(db: Any, league: str, season: str) -> dict[str, float] | None:
    rows = db.query(TeamStats).filter(
        TeamStats.league == league, TeamStats.season == season, TeamStats.matches_played > 0,
    ).all()
    per_team = [_legacy_rates(row) for row in rows]
    result: dict[str, float] = {}
    for key in LAMBDA_RATE_KEYS:
        values = [_number(item.get(key)) for item in per_team]
        values = [value for value in values if value is not None]
        if values:
            result[key] = round(sum(values) / len(values), 4)
    return result or None


def _prior_for_arm(
    db: Any, match: Match, team_name: str, canonical_team_id: int | None, arm: str,
) -> tuple[dict[str, float] | None, dict[str, Any]]:
    prior = prior_season_key(match.season)
    row = _match_prior_stats(db, match, team_name, canonical_team_id)
    if row:
        if arm == "legacy_goal_proxy":
            return _legacy_rates(row), {"source": "team_prior_legacy", "estimated": False}
        rates, provenance = _candidate_rates(db, row)
        return rates, provenance
    if arm == "legacy_goal_proxy":
        return _league_legacy_baseline(db, match.league, prior), {"source": "league_prior_legacy", "estimated": False}
    return None, {"source": "unavailable", "estimated": False}


def _poisson_markets(lam_home: float, lam_away: float) -> dict[str, Any]:
    matrix: dict[tuple[int, int], float] = {}
    for home_goals in range(MAX_GOALS):
        home_p = math.exp(-lam_home) * lam_home ** home_goals / math.factorial(home_goals)
        for away_goals in range(MAX_GOALS):
            away_p = math.exp(-lam_away) * lam_away ** away_goals / math.factorial(away_goals)
            matrix[(home_goals, away_goals)] = home_p * away_p
    total = sum(matrix.values())
    matrix = {key: value / total for key, value in matrix.items()}
    hda = {
        "home": sum(value for (home, away), value in matrix.items() if home > away),
        "draw": sum(value for (home, away), value in matrix.items() if home == away),
        "away": sum(value for (home, away), value in matrix.items() if home < away),
    }
    return {
        "1x2": {key: round(value, 8) for key, value in hda.items()},
        "over_under": round(sum(value for (home, away), value in matrix.items() if home + away > 2.5), 8),
        "btts": round(sum(value for (home, away), value in matrix.items() if home > 0 and away > 0), 8),
    }


def _outcomes(match: Match) -> dict[str, Any]:
    home, away = int(match.home_score), int(match.away_score)
    return {
        "1x2": "home" if home > away else "away" if away > home else "draw",
        "over_under": int(home + away > 2),
        "btts": int(home > 0 and away > 0),
    }


def _replay_match(db: Any, service: PredictionService, match: Match) -> dict[str, Any] | None:
    prior = prior_season_key(match.season)
    if not prior or not _season_is_prior(prior, match.season, match.match_date):
        return None
    per_arm: dict[str, Any] = {}
    provenance: dict[str, dict[str, Any]] = {}
    for arm in ("legacy_goal_proxy", "prior_xg_resolver"):
        team_stats: list[dict[str, Any]] = []
        for team_name, canonical_id in ((match.home_team, match.home_canonical_team_id), (match.away_team, match.away_canonical_team_id)):
            completed, current = service._seasonal_observed_rates(match, team_name, match.season)
            baseline, meta = _prior_for_arm(db, match, team_name, canonical_id, arm)
            if baseline is None:
                return None
            stats = blend_lambda_inputs(
                current, baseline, completed_matches=completed,
                prior_source=str(meta.get("source")), prior_matches=None,
            )
            if arm == "legacy_goal_proxy":
                stats = _legacy_goal_proxy(stats)
            team_stats.append(stats)
            if arm == "prior_xg_resolver":
                provenance[team_name] = meta
        from backend.core.prediction.lambda_computer import compute_legacy_lambda
        lam_home, lam_away, trace = compute_legacy_lambda(team_stats[0], team_stats[1], match.league)
        per_arm[arm] = {
            "lambda_home": lam_home,
            "lambda_away": lam_away,
            "markets": _poisson_markets(lam_home, lam_away),
            "lambda_trace_warnings": trace.get("warnings", []),
        }
    if not any(bool(meta.get("estimated")) for meta in provenance.values()):
        return None
    return {
        "match_id": match.id,
        "match_date": match.match_date.isoformat(),
        "league": match.league,
        "season": match.season,
        "home_team": match.home_team,
        "away_team": match.away_team,
        "outcome": _outcomes(match),
        "provenance": provenance,
        "legacy_goal_proxy": per_arm["legacy_goal_proxy"],
        "prior_xg_resolver": per_arm["prior_xg_resolver"],
    }


def _binary_metrics(rows: list[dict[str, Any]], arm: str, market: str) -> dict[str, Any]:
    predictions = [row[arm]["markets"][market] for row in rows]
    actual = [row["outcome"][market] for row in rows]
    brier = mean((prediction - outcome) ** 2 for prediction, outcome in zip(predictions, actual))
    logloss = mean(-math.log(max(1e-8, prediction if outcome else 1 - prediction)) for prediction, outcome in zip(predictions, actual))
    accuracy = mean(int((prediction >= 0.5) == bool(outcome)) for prediction, outcome in zip(predictions, actual))
    return {
        "n": len(rows), "brier": round(brier, 6), "logloss": round(logloss, 6),
        "accuracy": round(accuracy, 6),
        "absolute_calibration_bias": round(abs(mean(predictions) - mean(actual)), 6),
    }


def _hda_metrics(rows: list[dict[str, Any]], arm: str) -> dict[str, Any]:
    classes = ("home", "draw", "away")
    briers: list[float] = []
    losses: list[float] = []
    correct: list[int] = []
    biases: list[float] = []
    for row in rows:
        probs = row[arm]["markets"]["1x2"]
        actual = row["outcome"]["1x2"]
        briers.append(sum((probs[key] - int(key == actual)) ** 2 for key in classes) / 3)
        losses.append(-math.log(max(1e-8, probs[actual])))
        correct.append(int(max(classes, key=lambda key: probs[key]) == actual))
    for key in classes:
        biases.append(abs(mean(row[arm]["markets"]["1x2"][key] for row in rows) - mean(int(row["outcome"]["1x2"] == key) for row in rows)))
    return {
        "n": len(rows), "brier": round(mean(briers), 6), "logloss": round(mean(losses), 6),
        "accuracy": round(mean(correct), 6), "absolute_calibration_bias": round(mean(biases), 6),
    }


def _per_row_loss(row: dict[str, Any], arm: str, market: str, metric: str) -> float:
    if market == "1x2":
        probs, actual = row[arm]["markets"][market], row["outcome"][market]
        if metric == "brier":
            return sum((probs[key] - int(key == actual)) ** 2 for key in ("home", "draw", "away")) / 3
        return -math.log(max(1e-8, probs[actual]))
    probability, actual = row[arm]["markets"][market], row["outcome"][market]
    if metric == "brier":
        return (probability - actual) ** 2
    return -math.log(max(1e-8, probability if actual else 1 - probability))


def _paired_delta_ci(rows: list[dict[str, Any]], market: str, metric: str) -> dict[str, Any]:
    deltas = np.asarray([
        _per_row_loss(row, "prior_xg_resolver", market, metric)
        - _per_row_loss(row, "legacy_goal_proxy", market, metric)
        for row in rows
    ])
    if not len(deltas):
        return {"estimate": None, "ci95_low": None, "ci95_high": None, "n": 0}
    rng = np.random.default_rng(BOOTSTRAP_SEED)
    sample_means = np.asarray([rng.choice(deltas, size=len(deltas), replace=True).mean() for _ in range(BOOTSTRAP_SAMPLES)])
    return {
        "estimate": round(float(deltas.mean()), 6),
        "ci95_low": round(float(np.quantile(sample_means, 0.025)), 6),
        "ci95_high": round(float(np.quantile(sample_means, 0.975)), 6),
        "n": int(len(deltas)),
    }


def evaluate_rows(rows: list[dict[str, Any]], *, requested_sample_size: int) -> dict[str, Any]:
    markets = ("1x2", "over_under", "btts")
    metrics: dict[str, Any] = {}
    deltas: dict[str, Any] = {}
    for market in markets:
        metric_fn = _hda_metrics if market == "1x2" else _binary_metrics
        metrics[market] = {
            "legacy_goal_proxy": metric_fn(rows, "legacy_goal_proxy") if market == "1x2" else metric_fn(rows, "legacy_goal_proxy", market),
            "prior_xg_resolver": metric_fn(rows, "prior_xg_resolver") if market == "1x2" else metric_fn(rows, "prior_xg_resolver", market),
        }
        deltas[market] = {metric: _paired_delta_ci(rows, market, metric) for metric in ("brier", "logloss")}
    failures: list[str] = []
    if len(rows) != requested_sample_size:
        failures.append("INCOMPLETE_PAIRED_SAMPLE")
    for market in markets:
        if deltas[market]["brier"]["estimate"] is None or deltas[market]["brier"]["estimate"] > 0.005:
            failures.append(f"BRIER_REGRESSION_{market.upper()}")
        if deltas[market]["logloss"]["estimate"] is None or deltas[market]["logloss"]["estimate"] > 0.010:
            failures.append(f"LOGLOSS_REGRESSION_{market.upper()}")
    return {
        "metrics": metrics,
        "paired_deltas": deltas,
        "gate": {
            "required_pairs": requested_sample_size,
            "actual_pairs": len(rows),
            "status": "PASS" if not failures else "REVIEW",
            "failed_gates": failures,
            "thresholds": {"max_brier_regression": 0.005, "max_logloss_regression": 0.010},
        },
    }


def _stratum_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Metrics only; promotion gates apply exclusively to the full cohort."""
    markets = ("1x2", "over_under", "btts")
    metrics: dict[str, Any] = {}
    deltas: dict[str, Any] = {}
    for market in markets:
        metric_fn = _hda_metrics if market == "1x2" else _binary_metrics
        metrics[market] = {
            "legacy_goal_proxy": metric_fn(rows, "legacy_goal_proxy") if market == "1x2" else metric_fn(rows, "legacy_goal_proxy", market),
            "prior_xg_resolver": metric_fn(rows, "prior_xg_resolver") if market == "1x2" else metric_fn(rows, "prior_xg_resolver", market),
        }
        deltas[market] = {metric: _paired_delta_ci(rows, market, metric) for metric in ("brier", "logloss")}
    return {"n": len(rows), "metrics": metrics, "paired_deltas": deltas}


def _source_stratum(row: dict[str, Any]) -> str:
    sources = sorted({
        str(meta.get("source"))
        for meta in (row.get("provenance") or {}).values()
        if meta.get("estimated")
    })
    return "+".join(sources) if sources else "native_only"


def run(db: Any, *, sample_size: int = 100) -> dict[str, Any]:
    candidates, capacity = _candidate_match_ids(db)
    cohort, quota = select_stratified_cohort(candidates, sample_size)
    service = PredictionService(db)
    rows: list[dict[str, Any]] = []
    skipped: Counter[str] = Counter()
    for match in cohort:
        try:
            row = _replay_match(db, service, match)
        except Exception as exc:  # diagnostic tool must preserve the whole cohort audit
            skipped[f"ERROR:{type(exc).__name__}"] += 1
            continue
        if row is None:
            skipped["REPLAY_INPUT_UNAVAILABLE"] += 1
            continue
        rows.append(row)
    by_league: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_league[row["league"]].append(row)
        by_source[_source_stratum(row)].append(row)
    report = {
        "tool": TOOL_VERSION,
        "mode": "historical_replay_read_only",
        "production_write": False,
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "cohort": {
            "requested_sample_size": sample_size,
            "candidate_matches": len(candidates),
            "candidate_capacity_by_league": dict(sorted(capacity.items())),
            "quota_by_league": quota,
            "selected_matches": len(cohort),
            "replayed_pairs": len(rows),
            "skipped": dict(sorted(skipped.items())),
        },
        **evaluate_rows(rows, requested_sample_size=sample_size),
        "strata": {
            "by_league": {key: _stratum_summary(value) for key, value in sorted(by_league.items())},
            "by_estimate_source": {key: _stratum_summary(value) for key, value in sorted(by_source.items())},
        },
        "rows": rows,
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample-size", type=int, default=100)
    parser.add_argument("--output-json", type=Path)
    args = parser.parse_args()
    if args.sample_size < 1:
        parser.error("--sample-size must be positive")
    db = SessionLocal()
    try:
        report = run(db, sample_size=args.sample_size)
    finally:
        db.close()
    payload = json.dumps(report, indent=2, sort_keys=True)
    print(payload)
    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(payload + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
