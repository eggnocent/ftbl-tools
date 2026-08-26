"""Fit/evaluate the research-only domestic-cup division-gap coefficient."""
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

from backend.core.prediction.domestic_cup_strength_shadow import (
    DEFAULT_ARTIFACT_PATH,
    STRENGTH_SHADOW_POLICY_VERSION,
)
from backend.core.domestic_cup_formats import (
    DOMESTIC_CUP_FORMAT_CHECKSUM,
    DOMESTIC_CUP_FORMAT_VERSION,
)
from backend.core.math.poisson import _compute_poisson_markets
from backend.models.database import (
    DomesticCupStrengthShadowResult,
    DomesticCupStrengthShadowSnapshot,
    Match,
    MatchCompetitionContext,
    SessionLocal,
)


MIN_MATCHES = 60
MIN_CROSS_DIVISION_MATCHES = 30
MIN_HOLDOUT_MATCHES = 15
_WIB = ZoneInfo("Asia/Jakarta")


def _now_wib_naive() -> datetime:
    return datetime.now(_WIB).replace(tzinfo=None)


def _safe_reasons(row: MatchCompetitionContext) -> set[str]:
    return {str(value) for value in (row.reason_codes_json or [])}


def historical_dataset(
    db: Session,
    *,
    competition: str | None = None,
    season: str | None = None,
    as_of: datetime | None = None,
) -> list[dict[str, Any]]:
    evaluation_cutoff = as_of or _now_wib_naive()
    query = (
        db.query(Match, MatchCompetitionContext)
        .join(MatchCompetitionContext, MatchCompetitionContext.match_id == Match.id)
        .filter(
            Match.status == "finished",
            Match.match_date.isnot(None),
            Match.match_date < evaluation_cutoff,
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            MatchCompetitionContext.home_parent_competition_key.isnot(None),
            MatchCompetitionContext.away_parent_competition_key.isnot(None),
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
        reasons = _safe_reasons(context)
        if any(
            "PARENT_EVIDENCE_STALE" in reason
            or "PARENT_COMPETITION_AMBIGUOUS" in reason
            or "PARENT_UNRESOLVED" in reason
            for reason in reasons
        ):
            continue
        home_level = int(context.home_pyramid_level)
        away_level = int(context.away_pyramid_level)
        rows.append({
            "match_id": int(match.id),
            "match_date": match.match_date,
            "competition_key": context.competition_key,
            "season_key": context.season_key,
            "home_score": int(match.home_score),
            "away_score": int(match.away_score),
            "home_level": home_level,
            "away_level": away_level,
            "division_gap": abs(home_level - away_level),
            "higher_division_side": (
                "HOME" if home_level < away_level
                else "AWAY" if away_level < home_level
                else "SAME"
            ),
            "format_family": getattr(context, "format_family", None) or "UNKNOWN",
            "tie_format": str(getattr(context, "tie_format", None) or "UNKNOWN"),
            "leg_number": getattr(context, "leg_number", None),
            "venue_mode": str(getattr(context, "venue_mode", None) or "UNKNOWN"),
            "evidence_mode": "RESEARCH_RECONSTRUCTED",
        })
    return rows


def chronological_split(
    rows: list[dict[str, Any]],
    *,
    train_fraction: float = 0.8,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not 0.5 <= train_fraction < 1.0:
        raise ValueError("train_fraction must be in [0.5, 1.0)")
    ordered = sorted(rows, key=lambda row: (row["match_date"], row["match_id"]))
    target_index = max(1, min(len(ordered) - 1, int(len(ordered) * train_fraction)))
    holdout_start = ordered[target_index]["match_date"]
    train = [row for row in ordered if row["match_date"] < holdout_start]
    holdout = [row for row in ordered if row["match_date"] >= holdout_start]
    if not train or not holdout:
        raise ValueError("chronological split cannot separate timestamp groups")
    return train, holdout


def _design(
    rows: Iterable[dict[str, Any]],
    competitions: list[str],
    *,
    include_gap: bool,
):
    import numpy as np

    competition_columns = competitions[1:]
    matrix: list[list[float]] = []
    goals: list[float] = []
    for row in rows:
        for is_home, score, signed_gap in (
            (1.0, row["home_score"], row["away_level"] - row["home_level"]),
            (0.0, row["away_score"], row["home_level"] - row["away_level"]),
        ):
            matrix.append([
                1.0,
                is_home,
                float(signed_gap) if include_gap else 0.0,
                *(1.0 if row["competition_key"] == name else 0.0
                  for name in competition_columns),
            ])
            goals.append(float(score))
    return np.asarray(matrix, dtype=float), np.asarray(goals, dtype=float)


def _fit_poisson(matrix, goals, *, ridge=None) -> tuple[Any, Any]:
    import numpy as np
    from scipy.optimize import minimize

    ridge = (
        np.asarray(ridge, dtype=float)
        if ridge is not None else
        np.asarray([0.0, 1e-6, 1e-6, *([1e-6] * (matrix.shape[1] - 3))])
    )
    if ridge.shape != (matrix.shape[1],):
        raise ValueError("ridge vector must match design width")

    def objective(coefficients):
        eta = np.clip(matrix @ coefficients, -10.0, 10.0)
        means = np.exp(eta)
        value = float(np.sum(means - goals * eta) + 0.5 * np.sum(ridge * coefficients ** 2))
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
    eta = np.clip(matrix @ fitted.x, -10.0, 10.0)
    means = np.exp(eta)
    fisher = matrix.T @ (matrix * means[:, None]) + np.diag(ridge)
    covariance = np.linalg.pinv(fisher)
    return fitted.x, covariance


def _profile_design(rows: Iterable[dict[str, Any]]):
    """Design for shrinkage profiles; format effects stay shadow-only."""
    import numpy as np

    matrix: list[list[float]] = []
    goals: list[float] = []
    for row in rows:
        neutral = 1.0 if row.get("venue_mode") == "NEUTRAL" else 0.0
        two_leg = 1.0 if row.get("tie_format") == "TWO_LEG" else 0.0
        second_leg = 1.0 if row.get("leg_number") == 2 else 0.0
        for is_home, score, signed_gap in (
            (1.0, row["home_score"], row["away_level"] - row["home_level"]),
            (0.0, row["away_score"], row["home_level"] - row["away_level"]),
        ):
            is_away = 1.0 - is_home
            matrix.append([
                1.0,
                is_home,
                float(signed_gap),
                neutral * is_home,
                neutral * is_away,
                two_leg * is_home,
                two_leg * is_away,
                second_leg * is_home,
                second_leg * is_away,
            ])
            goals.append(float(score))
    return np.asarray(matrix, dtype=float), np.asarray(goals, dtype=float)


def _profile_sample(
    train: list[dict[str, Any]],
    holdout: list[dict[str, Any]],
) -> dict[str, int]:
    combined = [*train, *holdout]
    return {
        "matches": len(combined),
        "training_matches": len(train),
        "cross_division_matches": sum(row["division_gap"] > 0 for row in combined),
        "holdout_matches": len(holdout),
    }


def _fit_profile(
    profile_key: str,
    train: list[dict[str, Any]],
    holdout: list[dict[str, Any]],
) -> dict[str, Any]:
    sample = _profile_sample(train, holdout)
    gates = {
        "matches": sample["matches"] >= MIN_MATCHES,
        "cross_division_matches": (
            sample["cross_division_matches"] >= MIN_CROSS_DIVISION_MATCHES
        ),
        "holdout_matches": sample["holdout_matches"] >= MIN_HOLDOUT_MATCHES,
    }
    if not all(gates.values()):
        return {
            "profile_key": profile_key,
            "status": "INSUFFICIENT_EVIDENCE",
            "eligible": False,
            "sample": sample,
            "gates": gates,
            "reason_codes": ["PROFILE_SAMPLE_GATE_FAILED"],
        }
    matrix, goals = _profile_design(train)
    # Competition/family coefficients shrink toward zero.  The global signed
    # gap remains the shared prior when a profile does not clear these gates.
    ridge = [0.0, 1e-3, 0.1, 0.5, 0.5, 0.5, 0.5, 0.75, 0.75]
    try:
        coefficients, covariance = _fit_poisson(matrix, goals, ridge=ridge)
    except RuntimeError as exc:
        return {
            "profile_key": profile_key,
            "status": "FIT_FAILED",
            "eligible": False,
            "sample": sample,
            "gates": gates,
            "reason_codes": [f"PROFILE_FIT_FAILED:{type(exc).__name__}"],
        }
    beta = max(-0.75, min(0.75, float(coefficients[2])))
    beta_se = math.sqrt(max(float(covariance[2, 2]), 0.0))

    def effect(home_index: int, away_index: int) -> dict[str, float]:
        return {
            "home": round(max(-0.25, min(0.25, float(coefficients[home_index]))), 9),
            "away": round(max(-0.25, min(0.25, float(coefficients[away_index]))), 9),
        }

    return {
        "profile_key": profile_key,
        "status": "SHADOW",
        "eligible": True,
        "beta_per_level": round(beta, 9),
        "beta_ci95": [
            round(beta - 1.96 * beta_se, 9),
            round(beta + 1.96 * beta_se, 9),
        ],
        "effects": {
            "neutral": effect(3, 4),
            "two_leg": effect(5, 6),
            "second_leg": effect(7, 8),
        },
        "sample": sample,
        "gates": gates,
        "production_allowed": False,
    }


def _hierarchical_profiles(
    train: list[dict[str, Any]],
    holdout: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, int]]:
    competitions = sorted({row["competition_key"] for row in (*train, *holdout)})
    families = sorted({
        str(row.get("format_family"))
        for row in (*train, *holdout)
        if row.get("format_family") not in (None, "", "UNKNOWN")
    })

    def grouped(field: str, key: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [row for row in rows if str(row.get(field)) == key]

    competition_profiles = {
        key: _fit_profile(
            f"COMPETITION:{key}",
            grouped("competition_key", key, train),
            grouped("competition_key", key, holdout),
        )
        for key in competitions
    }
    family_profiles = {
        key: _fit_profile(
            f"FORMAT_FAMILY:{key}",
            grouped("format_family", key, train),
            grouped("format_family", key, holdout),
        )
        for key in families
    }
    rejected = {
        "competition_profiles": sum(
            not profile.get("eligible") for profile in competition_profiles.values()
        ),
        "format_family_profiles": sum(
            not profile.get("eligible") for profile in family_profiles.values()
        ),
    }
    return {
        "competitions": competition_profiles,
        "format_families": family_profiles,
    }, rejected


def _probabilities(home_lambda: float, away_lambda: float) -> dict[str, float]:
    raw = _compute_poisson_markets(home_lambda, away_lambda)["p1x2"]
    values = {key: float(value) / 100.0 for key, value in raw.items()}
    total = sum(values.values())
    return {key: value / total for key, value in values.items()}


def _metrics(
    rows: list[dict[str, Any]],
    coefficients,
    competitions: list[str],
) -> dict[str, float]:
    import numpy as np

    matrix, _ = _design(rows, competitions, include_gap=True)
    means = np.exp(np.clip(matrix @ coefficients, -10.0, 10.0))
    nll: list[float] = []
    mae: list[float] = []
    brier: list[float] = []
    log_loss: list[float] = []
    for index, row in enumerate(rows):
        home_lambda, away_lambda = means[index * 2:index * 2 + 2]
        nll.append(float(
            home_lambda - row["home_score"] * math.log(home_lambda)
            + math.lgamma(row["home_score"] + 1)
            + away_lambda - row["away_score"] * math.log(away_lambda)
            + math.lgamma(row["away_score"] + 1)
        ))
        mae.append((
            abs(float(home_lambda) - row["home_score"])
            + abs(float(away_lambda) - row["away_score"])
        ) / 2.0)
        actual = (
            "home" if row["home_score"] > row["away_score"]
            else "away" if row["away_score"] > row["home_score"]
            else "draw"
        )
        probabilities = _probabilities(float(home_lambda), float(away_lambda))
        brier.append(sum(
            (probability - (1.0 if key == actual else 0.0)) ** 2
            for key, probability in probabilities.items()
        ))
        log_loss.append(-math.log(max(probabilities[actual], 1e-12)))
    return {
        "matches": len(rows),
        "poisson_nll": round(float(np.mean(nll)), 6),
        "goal_mae": round(float(np.mean(mae)), 6),
        "brier_1x2": round(float(np.mean(brier)), 6),
        "log_loss_1x2": round(float(np.mean(log_loss)), 6),
    }


def _breakdowns(
    rows: list[dict[str, Any]],
    baseline_coefficients,
    candidate_coefficients,
    competitions: list[str],
) -> dict[str, Any]:
    output: dict[str, Any] = {}
    groupers = {
        "competition": lambda row: row["competition_key"],
        "division_gap": lambda row: str(row["division_gap"]),
        "higher_division_side": lambda row: row["higher_division_side"],
    }
    for label, grouper in groupers.items():
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            grouped[str(grouper(row))].append(row)
        output[label] = {
            key: {
                "baseline": _metrics(items, baseline_coefficients, competitions),
                "candidate": _metrics(items, candidate_coefficients, competitions),
            }
            for key, items in sorted(grouped.items())
        }
    return output


def evaluate_historical(
    db: Session,
    *,
    competition: str | None = None,
    season: str | None = None,
    train_fraction: float = 0.8,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    evaluation_cutoff = as_of or _now_wib_naive()
    rows = historical_dataset(
        db, competition=competition, season=season, as_of=evaluation_cutoff)
    cross_count = sum(row["division_gap"] > 0 for row in rows)
    if len(rows) < MIN_MATCHES or cross_count < MIN_CROSS_DIVISION_MATCHES:
        return {
            "status": "INSUFFICIENT_EVIDENCE",
            "reason_codes": ["HISTORICAL_SAMPLE_GATE_FAILED"],
            "matches": len(rows),
            "cross_division_matches": cross_count,
            "evaluation_as_of": evaluation_cutoff.isoformat(),
            "minimums": {
                "matches": MIN_MATCHES,
                "cross_division_matches": MIN_CROSS_DIVISION_MATCHES,
                "holdout_matches": MIN_HOLDOUT_MATCHES,
            },
        }
    train, holdout = chronological_split(rows, train_fraction=train_fraction)
    if len(holdout) < MIN_HOLDOUT_MATCHES:
        return {
            "status": "INSUFFICIENT_EVIDENCE",
            "reason_codes": ["HOLDOUT_SAMPLE_GATE_FAILED"],
            "matches": len(rows), "holdout_matches": len(holdout),
            "evaluation_as_of": evaluation_cutoff.isoformat(),
        }
    competitions = sorted({row["competition_key"] for row in train})
    baseline_matrix, train_goals = _design(train, competitions, include_gap=False)
    candidate_matrix, _ = _design(train, competitions, include_gap=True)
    baseline_coefficients, _ = _fit_poisson(baseline_matrix, train_goals)
    candidate_coefficients, covariance = _fit_poisson(candidate_matrix, train_goals)
    beta = float(candidate_coefficients[2])
    standard_error = math.sqrt(max(float(covariance[2, 2]), 0.0))
    beta_ci = [beta - 1.96 * standard_error, beta + 1.96 * standard_error]
    baseline_metrics = _metrics(holdout, baseline_coefficients, competitions)
    candidate_metrics = _metrics(holdout, candidate_coefficients, competitions)
    identity_material = json.dumps({
        "ids": [row["match_id"] for row in train],
        "beta": round(beta, 12),
        "cutoff": train[-1]["match_date"].isoformat(),
    }, sort_keys=True).encode()
    coefficient_version = "domestic_cup_gap_" + hashlib.sha256(
        identity_material).hexdigest()[:12]
    hierarchical, rejected = _hierarchical_profiles(train, holdout)
    global_profile = _fit_profile("GLOBAL", train, holdout)
    if not global_profile.get("eligible"):
        raise RuntimeError("global domestic-cup profile unexpectedly failed evidence gates")
    # Keep the proven pooled coefficient as the global authority; the expanded
    # design contributes only gated venue/tie effects in this artifact version.
    global_profile["beta_per_level"] = round(beta, 9)
    artifact = {
        "policy_version": STRENGTH_SHADOW_POLICY_VERSION,
        "coefficient_version": coefficient_version,
        "profile_schema_version": 1,
        "status": "SHADOW",
        "beta_per_level": round(beta, 9),
        "beta_ci95": [round(value, 9) for value in beta_ci],
        "standard_error": round(standard_error, 9),
        "training_method": "penalized_poisson_hierarchical_profile_v1",
        "evidence_mode": "RESEARCH_RECONSTRUCTED",
        "production_allowed": False,
        "fallback_order": ["COMPETITION", "FORMAT_FAMILY", "GLOBAL", "CONTROL"],
        "profile_gates": {
            "minimum_matches": MIN_MATCHES,
            "minimum_cross_division_matches": MIN_CROSS_DIVISION_MATCHES,
            "minimum_holdout_matches": MIN_HOLDOUT_MATCHES,
        },
        "format_rule_version": DOMESTIC_CUP_FORMAT_VERSION,
        "format_rule_checksum": DOMESTIC_CUP_FORMAT_CHECKSUM,
        "profiles": {
            **hierarchical,
            "global": global_profile,
        },
        "rejected_profile_counts": rejected,
        "dataset": {
            "training_matches": len(train),
            "holdout_matches": len(holdout),
            "cross_division_matches": cross_count,
            "training_through": train[-1]["match_date"].isoformat(),
            "holdout_from": holdout[0]["match_date"].isoformat(),
            "holdout_through": holdout[-1]["match_date"].isoformat(),
            "competitions": competitions,
            "evaluation_as_of": evaluation_cutoff.isoformat(),
        },
    }
    return {
        "status": "RESEARCH_ONLY",
        "leakage_guard": {
            "split": "chronological",
            "max_training_at": train[-1]["match_date"].isoformat(),
            "min_holdout_at": holdout[0]["match_date"].isoformat(),
            "valid": train[-1]["match_date"] < holdout[0]["match_date"],
        },
        "artifact": artifact,
        "holdout": {
            "baseline": baseline_metrics,
            "candidate": candidate_metrics,
            "delta": {
                key: round(candidate_metrics[key] - baseline_metrics[key], 6)
                for key in ("poisson_nll", "goal_mae", "brier_1x2", "log_loss_1x2")
            },
        },
        "breakdowns": _breakdowns(
            holdout, baseline_coefficients, candidate_coefficients, competitions),
    }


def evaluate_forward(db: Session) -> dict[str, Any]:
    rows = (
        db.query(DomesticCupStrengthShadowSnapshot, DomesticCupStrengthShadowResult)
        .join(
            DomesticCupStrengthShadowResult,
            DomesticCupStrengthShadowResult.snapshot_id
            == DomesticCupStrengthShadowSnapshot.id,
        )
        .filter(DomesticCupStrengthShadowSnapshot.eligible.is_(True))
        .all()
    )
    if not rows:
        return {"status": "INSUFFICIENT_EVIDENCE", "settled_snapshots": 0}
    fields = (
        "poisson_nll", "brier", "goal_mae",
    )
    baseline = {
        field: round(sum(float(getattr(result, f"baseline_{field}")) for _, result in rows) / len(rows), 6)
        for field in fields
    }
    candidate = {
        field: round(sum(float(getattr(result, f"candidate_{field}")) for _, result in rows) / len(rows), 6)
        for field in fields
    }
    return {
        "status": "FORWARD_EVIDENCE",
        "settled_snapshots": len(rows),
        "baseline": baseline,
        "candidate": candidate,
        "delta": {
            field: round(candidate[field] - baseline[field], 6) for field in fields
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("historical", "forward"), default="historical")
    parser.add_argument("--competition", default=None)
    parser.add_argument("--season", default=None)
    parser.add_argument("--train-fraction", type=float, default=0.8)
    parser.add_argument(
        "--as-of", default=None,
        help="WIB-naive ISO cutoff; defaults to current WIB time",
    )
    parser.add_argument(
        "--write-artifact", nargs="?", const=str(DEFAULT_ARTIFACT_PATH), default=None,
        help="Explicitly write a RESEARCH_ONLY coefficient artifact",
    )
    args = parser.parse_args(argv)
    db = SessionLocal()
    try:
        as_of = datetime.fromisoformat(args.as_of) if args.as_of else None
        report = (
            evaluate_historical(
                db, competition=args.competition, season=args.season,
                train_fraction=args.train_fraction, as_of=as_of,
            )
            if args.mode == "historical" else evaluate_forward(db)
        )
    finally:
        db.close()
    if args.write_artifact:
        artifact = report.get("artifact")
        if not artifact:
            raise SystemExit("artifact not written: evidence gates did not pass")
        target = Path(args.write_artifact).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        report["artifact_written"] = str(target)
    print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
