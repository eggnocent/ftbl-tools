"""Fit and evaluate research-only domestic-cup match-state effects."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from backend.core.math.poisson import _compute_poisson_markets
from backend.core.prediction.domestic_cup_match_state_shadow import (
    DEFAULT_ARTIFACT_PATH,
    MATCH_STATE_SHADOW_POLICY_VERSION,
)
from backend.models.database import (
    DomesticCupMatchStateObservation,
    DomesticCupMatchStateShadowResult,
    DomesticCupMatchStateShadowSnapshot,
    Match,
    MatchCompetitionContext,
    SessionLocal,
)
from backend.services.domestic_cup_match_state import (
    resolve_domestic_cup_match_state,
)


MIN_VALID_MATCHES = 100
MIN_FACTOR_TRAIN = 30
MIN_FACTOR_HOLDOUT = 15
_WIB = ZoneInfo("Asia/Jakarta")


def _now_wib_naive() -> datetime:
    return datetime.now(_WIB).replace(tzinfo=None)


def chronological_split(
    rows: list[dict[str, Any]],
    *,
    train_fraction: float = 0.8,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not 0.5 <= train_fraction < 1.0:
        raise ValueError("train_fraction must be in [0.5, 1.0)")
    ordered = sorted(rows, key=lambda row: (row["match_date"], row["match_id"]))
    if len(ordered) < 2:
        raise ValueError("at least two observations are required")
    target = max(1, min(len(ordered) - 1, int(len(ordered) * train_fraction)))
    holdout_start = ordered[target]["match_date"]
    train = [row for row in ordered if row["match_date"] < holdout_start]
    holdout = [row for row in ordered if row["match_date"] >= holdout_start]
    if not train or not holdout:
        raise ValueError("chronological split cannot separate timestamp groups")
    return train, holdout


def historical_dataset(
    db: Session,
    *,
    competition: str | None = None,
    season: str | None = None,
    as_of: datetime | None = None,
) -> list[dict[str, Any]]:
    """Build only rows with explicit regulation-score evidence."""
    cutoff = as_of or _now_wib_naive()
    query = (
        db.query(Match, MatchCompetitionContext)
        .join(MatchCompetitionContext, MatchCompetitionContext.match_id == Match.id)
        .filter(
            Match.status == "finished",
            Match.match_date.isnot(None),
            Match.match_date < cutoff,
            MatchCompetitionContext.home_pyramid_level.isnot(None),
            MatchCompetitionContext.away_pyramid_level.isnot(None),
        )
    )
    if competition:
        query = query.filter(MatchCompetitionContext.competition_key == competition)
    if season:
        query = query.filter(MatchCompetitionContext.season_key == season)

    rows: list[dict[str, Any]] = []
    for match, context in query.order_by(Match.match_date, Match.id).all():
        result = db.query(DomesticCupMatchStateObservation).filter(
            DomesticCupMatchStateObservation.match_id == match.id,
            DomesticCupMatchStateObservation.regulation_home_score.isnot(None),
            DomesticCupMatchStateObservation.regulation_away_score.isnot(None),
            DomesticCupMatchStateObservation.result_period_status != "UNKNOWN",
            DomesticCupMatchStateObservation.observed_at <= cutoff,
        ).order_by(
            DomesticCupMatchStateObservation.observed_at.desc(),
            DomesticCupMatchStateObservation.id.desc(),
        ).first()
        if result is None:
            continue
        state = resolve_domestic_cup_match_state(
            db,
            match,
            context,
            as_of=match.match_date,
        )
        if state is None or state.tie_state in {
            "UNKNOWN", "TWO_LEG_SECOND_AGGREGATE_UNAVAILABLE",
        } or state.venue_mode == "UNKNOWN":
            continue
        home_level = int(context.home_pyramid_level)
        away_level = int(context.away_pyramid_level)
        rows.append({
            "match_id": int(match.id),
            "match_date": match.match_date,
            "competition_key": context.competition_key,
            "season_key": context.season_key,
            "home_score": int(result.regulation_home_score),
            "away_score": int(result.regulation_away_score),
            "home_level": home_level,
            "away_level": away_level,
            "division_gap": abs(home_level - away_level),
            "tie_state": state.tie_state,
            "venue_mode": state.venue_mode,
            "evidence_mode": state.evidence_mode,
            "result_period_status": result.result_period_status,
        })
    return rows


def _column_names(rows: Iterable[dict[str, Any]], *, include_state: bool) -> list[str]:
    materialized = list(rows)
    competitions = sorted({str(row["competition_key"]) for row in materialized})
    names = ["intercept", "home_indicator", "signed_division_gap"]
    names.extend(f"competition:{name}" for name in competitions[1:])
    if include_state:
        names.extend(["neutral:home", "neutral:away"])
        states = sorted({str(row["tie_state"]) for row in materialized} - {"SINGLE_LEG"})
        for state in states:
            names.extend((f"state:{state}:home", f"state:{state}:away"))
    return names


def _design(
    rows: Iterable[dict[str, Any]],
    column_names: list[str],
):
    import numpy as np

    matrix: list[list[float]] = []
    goals: list[float] = []
    for row in rows:
        for side, score, is_home, signed_gap in (
            ("home", row["home_score"], 1.0, row["away_level"] - row["home_level"]),
            ("away", row["away_score"], 0.0, row["home_level"] - row["away_level"]),
        ):
            values: dict[str, float] = {
                "intercept": 1.0,
                "home_indicator": is_home,
                "signed_division_gap": float(signed_gap),
                f"competition:{row['competition_key']}": 1.0,
            }
            if row["venue_mode"] == "NEUTRAL":
                values[f"neutral:{side}"] = 1.0
            if row["tie_state"] != "SINGLE_LEG":
                values[f"state:{row['tie_state']}:{side}"] = 1.0
            matrix.append([values.get(name, 0.0) for name in column_names])
            goals.append(float(score))
    return np.asarray(matrix, dtype=float), np.asarray(goals, dtype=float)


def _fit_poisson(matrix, goals):
    import numpy as np
    from scipy.optimize import minimize

    ridge = np.asarray([0.0, *([1e-6] * (matrix.shape[1] - 1))])

    def objective(coefficients):
        eta = np.clip(matrix @ coefficients, -10.0, 10.0)
        means = np.exp(eta)
        value = float(
            np.sum(means - goals * eta)
            + 0.5 * np.sum(ridge * coefficients ** 2)
        )
        gradient = matrix.T @ (means - goals) + ridge * coefficients
        return value, gradient

    initial = np.zeros(matrix.shape[1], dtype=float)
    initial[0] = math.log(max(float(goals.mean()), 0.1))
    fitted = minimize(
        lambda coefficients: objective(coefficients)[0],
        initial,
        jac=lambda coefficients: objective(coefficients)[1],
        method="BFGS",
    )
    if not fitted.success:
        raise RuntimeError(f"Poisson fit failed: {fitted.message}")
    return fitted.x


def _lambdas(rows, coefficients, columns) -> list[tuple[float, float]]:
    import numpy as np

    matrix, _ = _design(rows, columns)
    means = np.exp(np.clip(matrix @ coefficients, -10.0, 10.0))
    return [
        (float(means[index]), float(means[index + 1]))
        for index in range(0, len(means), 2)
    ]


def _normalized_1x2(markets: dict[str, Any]) -> dict[str, float]:
    values = {
        key: float(value) / 100.0
        for key, value in (markets.get("p1x2") or {}).items()
    }
    total = sum(values.values())
    return {key: value / total for key, value in values.items()}


def _metrics(
    rows: list[dict[str, Any]],
    lambdas: list[tuple[float, float]],
) -> dict[str, float]:
    import numpy as np

    poisson_nll: list[float] = []
    goal_mae: list[float] = []
    brier_1x2: list[float] = []
    log_loss_1x2: list[float] = []
    brier_btts: list[float] = []
    brier_over25: list[float] = []
    for row, (home_lambda, away_lambda) in zip(rows, lambdas, strict=True):
        home_score = int(row["home_score"])
        away_score = int(row["away_score"])
        poisson_nll.append(
            home_lambda - home_score * math.log(home_lambda) + math.lgamma(home_score + 1)
            + away_lambda - away_score * math.log(away_lambda) + math.lgamma(away_score + 1)
        )
        goal_mae.append((
            abs(home_lambda - home_score) + abs(away_lambda - away_score)
        ) / 2.0)
        markets = _compute_poisson_markets(home_lambda, away_lambda)
        probabilities = _normalized_1x2(markets)
        actual = (
            "home" if home_score > away_score
            else "away" if away_score > home_score
            else "draw"
        )
        brier_1x2.append(sum(
            (probability - (1.0 if key == actual else 0.0)) ** 2
            for key, probability in probabilities.items()
        ))
        log_loss_1x2.append(-math.log(max(probabilities[actual], 1e-12)))
        p_btts = float(markets["p_btts"]["yes"]) / 100.0
        p_over25 = float(markets["ou_table"]["2.5"]) / 100.0
        brier_btts.append((p_btts - float(home_score > 0 and away_score > 0)) ** 2)
        brier_over25.append((p_over25 - float(home_score + away_score > 2.5)) ** 2)
    return {
        "matches": len(rows),
        "poisson_nll": round(float(np.mean(poisson_nll)), 6),
        "goal_mae": round(float(np.mean(goal_mae)), 6),
        "brier_1x2": round(float(np.mean(brier_1x2)), 6),
        "log_loss_1x2": round(float(np.mean(log_loss_1x2)), 6),
        "brier_btts": round(float(np.mean(brier_btts)), 6),
        "brier_over25": round(float(np.mean(brier_over25)), 6),
    }


def _factor_gates(train, holdout) -> dict[str, dict[str, Any]]:
    factors: dict[str, dict[str, Any]] = {}
    values = {
        "tie_state": sorted({row["tie_state"] for row in [*train, *holdout]}),
        "venue_mode": sorted({row["venue_mode"] for row in [*train, *holdout]}),
    }
    for kind, factor_values in values.items():
        for value in factor_values:
            train_count = sum(row[kind] == value for row in train)
            holdout_count = sum(row[kind] == value for row in holdout)
            factors[f"{kind}:{value}"] = {
                "training_matches": train_count,
                "holdout_matches": holdout_count,
                "passed": (
                    train_count >= MIN_FACTOR_TRAIN
                    and holdout_count >= MIN_FACTOR_HOLDOUT
                ),
            }
    return factors


def evaluate_rows(
    rows: list[dict[str, Any]],
    *,
    train_fraction: float = 0.8,
    evaluation_as_of: datetime | None = None,
) -> dict[str, Any]:
    cutoff = evaluation_as_of or _now_wib_naive()
    if len(rows) < MIN_VALID_MATCHES:
        return {
            "status": "INSUFFICIENT_EVIDENCE",
            "reason_codes": ["MATCH_STATE_HISTORICAL_SAMPLE_GATE_FAILED"],
            "matches": len(rows),
            "minimums": {
                "overall_valid_matches": MIN_VALID_MATCHES,
                "training_matches_per_factor": MIN_FACTOR_TRAIN,
                "holdout_matches_per_factor": MIN_FACTOR_HOLDOUT,
            },
            "evaluation_as_of": cutoff.isoformat(),
        }
    train, holdout = chronological_split(rows, train_fraction=train_fraction)
    gates = _factor_gates(train, holdout)
    baseline_columns = _column_names(train, include_state=False)
    candidate_columns = _column_names(train, include_state=True)
    baseline_matrix, goals = _design(train, baseline_columns)
    candidate_matrix, _ = _design(train, candidate_columns)
    baseline_coefficients = _fit_poisson(baseline_matrix, goals)
    candidate_coefficients = _fit_poisson(candidate_matrix, goals)
    baseline_metrics = _metrics(
        holdout, _lambdas(holdout, baseline_coefficients, baseline_columns),
    )
    candidate_metrics = _metrics(
        holdout, _lambdas(holdout, candidate_coefficients, candidate_columns),
    )
    coefficient_map = dict(zip(candidate_columns, candidate_coefficients, strict=True))
    state_effects: dict[str, dict[str, float]] = {}
    venue_effects: dict[str, dict[str, float]] = {}
    for key, gate in gates.items():
        if not gate["passed"]:
            continue
        kind, value = key.split(":", 1)
        if kind == "tie_state":
            state_effects[value] = {
                "home": round(float(coefficient_map.get(f"state:{value}:home", 0.0)), 9),
                "away": round(float(coefficient_map.get(f"state:{value}:away", 0.0)), 9),
            }
        else:
            venue_effects[value] = {
                "home": round(float(coefficient_map.get(f"neutral:home", 0.0)), 9)
                if value == "NEUTRAL" else 0.0,
                "away": round(float(coefficient_map.get(f"neutral:away", 0.0)), 9)
                if value == "NEUTRAL" else 0.0,
            }
    factor_ready = bool(state_effects and venue_effects)
    identity = hashlib.sha256(json.dumps({
        "ids": [row["match_id"] for row in train],
        "coefficients": [round(float(value), 12) for value in candidate_coefficients],
        "through": train[-1]["match_date"].isoformat(),
    }, sort_keys=True).encode()).hexdigest()[:12]
    artifact = {
        "policy_version": MATCH_STATE_SHADOW_POLICY_VERSION,
        "coefficient_version": f"domestic_cup_match_state_{identity}",
        "status": "RESEARCH_ONLY" if factor_ready else "INSUFFICIENT_EVIDENCE",
        "production_allowed": False,
        "training_method": (
            "poisson_glm_competition_fe_home_signed_gap_neutral_state_interactions"
        ),
        "evidence_mode": "RECONSTRUCTED",
        "state_log_effects": state_effects,
        "neutral_log_effects": venue_effects,
        "factor_gates": gates,
        "minimums": {
            "overall_valid_matches": MIN_VALID_MATCHES,
            "training_matches_per_factor": MIN_FACTOR_TRAIN,
            "holdout_matches_per_factor": MIN_FACTOR_HOLDOUT,
        },
        "dataset": {
            "training_matches": len(train),
            "holdout_matches": len(holdout),
            "training_through": train[-1]["match_date"].isoformat(),
            "holdout_from": holdout[0]["match_date"].isoformat(),
            "holdout_through": holdout[-1]["match_date"].isoformat(),
            "evaluation_as_of": cutoff.isoformat(),
        },
    }
    metrics = ("poisson_nll", "goal_mae", "brier_1x2", "log_loss_1x2", "brier_btts", "brier_over25")
    return {
        "status": artifact["status"],
        "reason_codes": [] if factor_ready else ["MATCH_STATE_FACTOR_SAMPLE_GATE_FAILED"],
        "leakage_guard": {
            "split": "chronological_grouped_by_kickoff",
            "max_training_at": train[-1]["match_date"].isoformat(),
            "min_holdout_at": holdout[0]["match_date"].isoformat(),
            "valid": train[-1]["match_date"] < holdout[0]["match_date"],
        },
        "artifact": artifact,
        "holdout": {
            "control": baseline_metrics,
            "candidate": candidate_metrics,
            "delta": {
                key: round(candidate_metrics[key] - baseline_metrics[key], 6)
                for key in metrics
            },
        },
    }


def evaluate_historical(
    db: Session,
    *,
    competition: str | None = None,
    season: str | None = None,
    train_fraction: float = 0.8,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    cutoff = as_of or _now_wib_naive()
    return evaluate_rows(
        historical_dataset(
            db, competition=competition, season=season, as_of=cutoff,
        ),
        train_fraction=train_fraction,
        evaluation_as_of=cutoff,
    )


def _log_loss(result: str, payload: dict[str, Any]) -> float:
    key = {"HOME": "home", "DRAW": "draw", "AWAY": "away"}[result]
    raw = float((payload.get("p1x2") or {}).get(key, 0.0))
    probability = raw / 100.0 if raw > 1.0 else raw
    total = sum(
        (float(value) / 100.0 if float(value) > 1.0 else float(value))
        for value in (payload.get("p1x2") or {}).values()
    )
    probability = probability / total if total > 0 else 0.0
    return -math.log(max(probability, 1e-12))


def evaluate_forward(db: Session) -> dict[str, Any]:
    rows = (
        db.query(DomesticCupMatchStateShadowSnapshot, DomesticCupMatchStateShadowResult)
        .join(
            DomesticCupMatchStateShadowResult,
            DomesticCupMatchStateShadowResult.snapshot_id
            == DomesticCupMatchStateShadowSnapshot.id,
        )
        .filter(DomesticCupMatchStateShadowSnapshot.eligible.is_(True))
        .all()
    )
    if not rows:
        return {"status": "INSUFFICIENT_EVIDENCE", "settled_snapshots": 0}
    mappings = {
        "poisson_nll": "poisson_nll",
        "goal_mae": "goal_mae",
        "brier_1x2": "brier_1x2",
        "brier_btts": "brier_btts",
        "brier_over25": "brier_over25",
    }
    output: dict[str, dict[str, float]] = {"control": {}, "candidate": {}}
    for side in output:
        for public_name, column_name in mappings.items():
            output[side][public_name] = round(sum(
                float(getattr(result, f"{side}_{column_name}"))
                for _, result in rows
            ) / len(rows), 6)
        output[side]["log_loss_1x2"] = round(sum(
            _log_loss(
                result.result_1x2,
                dict(getattr(snapshot, f"{side}_probabilities_json") or {}),
            )
            for snapshot, result in rows
        ) / len(rows), 6)
    return {
        "status": "FORWARD_EVIDENCE",
        "settled_snapshots": len(rows),
        **output,
        "delta": {
            key: round(output["candidate"][key] - output["control"][key], 6)
            for key in output["control"]
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("historical", "forward"), default="historical")
    parser.add_argument("--competition", default=None)
    parser.add_argument("--season", default=None)
    parser.add_argument("--train-fraction", type=float, default=0.8)
    parser.add_argument("--as-of", default=None)
    parser.add_argument(
        "--write-artifact",
        nargs="?",
        const=str(DEFAULT_ARTIFACT_PATH),
        default=None,
        help="Explicitly write a gated RESEARCH_ONLY artifact; never promotes production",
    )
    args = parser.parse_args(argv)
    db = SessionLocal()
    try:
        cutoff = datetime.fromisoformat(args.as_of) if args.as_of else None
        report = (
            evaluate_historical(
                db,
                competition=args.competition,
                season=args.season,
                train_fraction=args.train_fraction,
                as_of=cutoff,
            )
            if args.mode == "historical" else evaluate_forward(db)
        )
    finally:
        db.close()
    if args.write_artifact:
        artifact = report.get("artifact")
        if not artifact or artifact.get("status") != "RESEARCH_ONLY":
            raise SystemExit("artifact not written: evidence gates did not pass")
        target = Path(args.write_artifact).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(artifact, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        report["artifact_written"] = str(target)
    print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
