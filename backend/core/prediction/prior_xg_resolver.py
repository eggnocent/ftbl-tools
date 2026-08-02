"""PIT-safe, non-goal xG/xGA baseline resolution.

Provider-native xG stays on ``TeamStats``.  Missing native values are
materialized in ``TeamXgEstimate`` so consumers can distinguish an estimate
from a provider value and can apply an explicit confidence haircut.  Neither
the estimator nor its fallback reads goals, goals conceded, results, or clean
sheets.
"""
from __future__ import annotations

from dataclasses import dataclass
from statistics import median
from typing import Iterable

import numpy as np
from sqlalchemy.orm import Session

from backend.models.database import TeamStats, TeamXgEstimate
from backend.scraper.espn import season_date_bounds


MODEL_VERSION = "non_goal_ridge_v1"
CALIBRATED_SOURCE = "calibrated_non_goal_v1"
INTERCEPT_SOURCE = "league_intercept_non_goal_v1"
CALIBRATED_HAIRCUT = 0.08
INTERCEPT_HAIRCUT = 0.15

# Keep this contract deliberately auditable.  Do not add goal-derived fields
# (goals_for/goals_against/form/clean_sheets) without a new policy version.
FEATURE_KEYS: tuple[str, ...] = (
    "avg_shots",
    "avg_shots_on_target",
    "big_chances_created_pm",
    "avg_possession",
    "tackles_pm",
    "interceptions_pm",
    "clearances_pm",
    "ppda",
)


def _positive(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if np.isfinite(number) and number > 0 else None


def _season_start(value: str | None) -> int | None:
    value = str(value or "").strip()
    head = value.split("-", 1)[0]
    return int(head) if len(head) == 4 and head.isdigit() else None


def native_xg_rates(stats: TeamStats) -> tuple[dict[str, float] | None, str | None]:
    """Return a complete native pair and its source; never return goal proxy."""
    candidates = (
        ("native_generic", getattr(stats, "xg_per_match", None), getattr(stats, "xga_per_match", None)),
        ("native_sofascore", getattr(stats, "sc_xg_per_match", None), getattr(stats, "sc_xga_per_match", None)),
        ("native_whoscored", getattr(stats, "ws_xg_per_match", None), getattr(stats, "ws_xga_per_match", None)),
    )
    for source, xg, xga in candidates:
        xg_value, xga_value = _positive(xg), _positive(xga)
        if xg_value is not None and xga_value is not None:
            # Historical national-team imports used the generic columns as a
            # goals proxy.  Equality at four decimals is enough to reject that
            # known representation without touching genuinely native sources.
            gf, ga = _positive(getattr(stats, "avg_goals_for", None)), _positive(getattr(stats, "avg_goals_against", None))
            if source == "native_generic" and gf and ga and abs(xg_value - gf) < 0.0001 and abs(xga_value - ga) < 0.0001:
                continue
            return {
                "xg_per_match": xg_value,
                "xga_per_match": xga_value,
                "xg_home_pm": _positive(getattr(stats, "xg_home_pm", None)) or xg_value,
                "xga_home_pm": _positive(getattr(stats, "xga_home_pm", None)) or xga_value,
                "xg_away_pm": _positive(getattr(stats, "xg_away_pm", None)) or xg_value,
                "xga_away_pm": _positive(getattr(stats, "xga_away_pm", None)) or xga_value,
            }, source
    return None, None


def _feature_vector(row: TeamStats, medians: dict[str, float]) -> tuple[list[float], float]:
    values: list[float] = []
    available = 0
    for key in FEATURE_KEYS:
        value = _positive(getattr(row, key, None))
        if value is not None:
            available += 1
            values.append(value)
        else:
            values.append(medians[key])
    return values, available / len(FEATURE_KEYS)


@dataclass(frozen=True)
class _FittedModel:
    coefficients_xg: np.ndarray
    coefficients_xga: np.ndarray
    feature_medians: dict[str, float]
    feature_means: np.ndarray
    feature_scales: np.ndarray
    training_rows: int

    def predict(self, row: TeamStats) -> tuple[float, float, float]:
        values, coverage = _feature_vector(row, self.feature_medians)
        matrix = (np.asarray(values, dtype=float) - self.feature_means) / self.feature_scales
        design = np.concatenate(([1.0], matrix))
        # A broad, conservative domain guard prevents a sparse provider field
        # from producing an implausible lambda.
        xg = float(np.clip(design @ self.coefficients_xg, 0.35, 3.50))
        xga = float(np.clip(design @ self.coefficients_xga, 0.35, 3.50))
        return round(xg, 4), round(xga, 4), round(coverage, 4)


def _fit_model(rows: Iterable[TeamStats]) -> _FittedModel | None:
    labelled: list[tuple[TeamStats, dict[str, float]]] = []
    for row in rows:
        native, _ = native_xg_rates(row)
        if native:
            labelled.append((row, native))
    if len(labelled) < 25:
        return None

    medians: dict[str, float] = {}
    for key in FEATURE_KEYS:
        values = [_positive(getattr(row, key, None)) for row, _ in labelled]
        present = [value for value in values if value is not None]
        # A provider may omit one non-goal metric for an entire league-season
        # (PPDA is a common example).  Keep the model usable with the remaining
        # features; the all-missing column is constant after imputation and its
        # ridge coefficient resolves to zero.
        medians[key] = float(median(present)) if present else 0.0
    vectors = [_feature_vector(row, medians)[0] for row, _ in labelled]
    matrix = np.asarray(vectors, dtype=float)
    means = matrix.mean(axis=0)
    scales = matrix.std(axis=0)
    scales[scales < 1e-6] = 1.0
    standardized = (matrix - means) / scales
    design = np.column_stack((np.ones(len(labelled)), standardized))
    # Fixed small ridge term: deterministic and easy to reproduce without a
    # package-level ML dependency or target/outcome leakage.
    penalty = np.eye(design.shape[1]) * 2.0
    penalty[0, 0] = 0.0
    gram = design.T @ design + penalty
    y_xg = np.asarray([rates["xg_per_match"] for _, rates in labelled])
    y_xga = np.asarray([rates["xga_per_match"] for _, rates in labelled])
    try:
        coef_xg = np.linalg.solve(gram, design.T @ y_xg)
        coef_xga = np.linalg.solve(gram, design.T @ y_xga)
    except np.linalg.LinAlgError:
        return None
    return _FittedModel(coef_xg, coef_xga, medians, means, scales, len(labelled))


def _training_rows(db: Session, cutoff_season: str) -> list[TeamStats]:
    try:
        cutoff_at, _ = season_date_bounds(cutoff_season)
    except (TypeError, ValueError):
        return []
    rows = db.query(TeamStats).filter(TeamStats.matches_played > 0).all()
    eligible: list[TeamStats] = []
    for row in rows:
        try:
            _, season_end = season_date_bounds(str(row.season))
        except (TypeError, ValueError):
            continue
        # An entire source season must have ended before the target prediction
        # season begins.  This excludes e.g. 2025-26 European data when fitting
        # an estimate that first becomes available for a calendar 2026 league.
        if season_end < cutoff_at:
            eligible.append(row)
    return eligible


def _native_intercept(rows: Iterable[TeamStats], league: str) -> tuple[float, float, int] | None:
    pairs: list[tuple[float, float]] = []
    for row in rows:
        if row.league != league:
            continue
        native, _ = native_xg_rates(row)
        if native:
            pairs.append((native["xg_per_match"], native["xga_per_match"]))
    if not pairs:
        return None
    return (round(float(median([p[0] for p in pairs])), 4), round(float(median([p[1] for p in pairs])), 4), len(pairs))


def _next_prediction_season(season: str) -> str:
    value = str(season)
    if len(value) == 4 and value.isdigit():
        return str(int(value) + 1)
    parts = value.split("-")
    if len(parts) == 2 and all(part.isdigit() and len(part) == 4 for part in parts):
        return f"{int(parts[0]) + 1}-{int(parts[1]) + 1}"
    return value


def materialize_estimates(
    db: Session,
    *,
    leagues: set[str] | None = None,
    seasons: set[str] | None = None,
    model_version: str = MODEL_VERSION,
) -> dict[str, int]:
    """Create/update estimates for missing-native historical rows.

    An estimate for season ``S`` may train on seasons before the immediately
    following prediction season. Thus S is completed history by construction.
    """
    query = db.query(TeamStats).filter(TeamStats.matches_played > 0)
    if leagues:
        query = query.filter(TeamStats.league.in_(sorted(leagues)))
    if seasons:
        query = query.filter(TeamStats.season.in_(sorted(seasons)))
    targets = query.all()
    created = updated = native = intercepts = calibrated = 0
    by_cutoff: dict[str, tuple[list[TeamStats], _FittedModel | None]] = {}
    for row in targets:
        if native_xg_rates(row)[0]:
            native += 1
            continue
        if not row.season:
            continue
        cutoff = _next_prediction_season(row.season)
        if cutoff not in by_cutoff:
            training = _training_rows(db, cutoff)
            by_cutoff[cutoff] = (training, _fit_model(training))
        training, fitted = by_cutoff[cutoff]
        source = INTERCEPT_SOURCE
        haircut = INTERCEPT_HAIRCUT
        coverage = None
        training_count = 0
        league_intercept = _native_intercept(training, row.league)
        global_intercept = _native_intercept(training, "__all__")
        if global_intercept is None:
            # ``_native_intercept`` filters a league; calculate global without
            # importing goal-derived league averages.
            global_pairs = [native_xg_rates(item)[0] for item in training]
            global_pairs = [pair for pair in global_pairs if pair]
            if global_pairs:
                global_intercept = (
                    round(float(median([pair["xg_per_match"] for pair in global_pairs])), 4),
                    round(float(median([pair["xga_per_match"] for pair in global_pairs])), 4),
                    len(global_pairs),
                )
        if fitted is not None:
            xg, xga, coverage = fitted.predict(row)
            source = CALIBRATED_SOURCE
            haircut = CALIBRATED_HAIRCUT
            training_count = fitted.training_rows
        elif league_intercept or global_intercept:
            xg, xga, training_count = league_intercept or global_intercept  # type: ignore[misc]
        else:
            # No historical native labels exist. A neutral calibrated intercept
            # is explicit and auditable; it is not derived from scores.
            xg = xga = 1.35
            training_count = 0
        existing = db.query(TeamXgEstimate).filter(
            TeamXgEstimate.team_stats_id == row.id,
            TeamXgEstimate.model_version == model_version,
        ).one_or_none()
        payload = {
            "league": row.league,
            "season": row.season,
            "team_name": row.team_name,
            "sofascore_team_id": row.sofascore_team_id,
            "xg_per_match": xg,
            "xga_per_match": xga,
            "xg_home_pm": xg,
            "xga_home_pm": xga,
            "xg_away_pm": xg,
            "xga_away_pm": xga,
            "source": source,
            "confidence_haircut": haircut,
            "training_cutoff_season": cutoff,
            "training_rows": training_count,
            "feature_coverage": coverage,
            "provenance_json": {
                "policy": "non_goal_prior_xg_v1",
                "feature_keys": list(FEATURE_KEYS),
                "native_label_rows": training_count,
                "league_intercept_rows": league_intercept[2] if league_intercept else 0,
                "fallback": "global_native_intercept" if not league_intercept else "league_native_intercept",
            },
        }
        if existing is None:
            db.add(TeamXgEstimate(team_stats_id=row.id, model_version=model_version, **payload))
            created += 1
        else:
            for key, value in payload.items():
                setattr(existing, key, value)
            updated += 1
        if source == CALIBRATED_SOURCE:
            calibrated += 1
        else:
            intercepts += 1
    return {"targets": len(targets), "native": native, "created": created, "updated": updated,
            "calibrated": calibrated, "intercept": intercepts}


def resolve_prior_xg(
    db: Session,
    stats: TeamStats,
    *,
    model_version: str = MODEL_VERSION,
) -> tuple[dict[str, float] | None, dict[str, object]]:
    """Resolve native first, otherwise a materialized completed-season estimate."""
    native, native_source = native_xg_rates(stats)
    if native:
        return native, {"source": native_source, "estimated": False, "confidence_haircut": 0.0}
    estimate = db.query(TeamXgEstimate).filter(
        TeamXgEstimate.team_stats_id == stats.id,
        TeamXgEstimate.model_version == model_version,
    ).one_or_none()
    if not estimate:
        return None, {"source": "unavailable", "estimated": False, "confidence_haircut": 0.0}
    return {
        "xg_per_match": estimate.xg_per_match,
        "xga_per_match": estimate.xga_per_match,
        "xg_home_pm": estimate.xg_home_pm or estimate.xg_per_match,
        "xga_home_pm": estimate.xga_home_pm or estimate.xga_per_match,
        "xg_away_pm": estimate.xg_away_pm or estimate.xg_per_match,
        "xga_away_pm": estimate.xga_away_pm or estimate.xga_per_match,
    }, {
        "source": estimate.source,
        "estimated": True,
        "confidence_haircut": estimate.confidence_haircut,
        "model_version": estimate.model_version,
        "training_cutoff_season": estimate.training_cutoff_season,
        "training_rows": estimate.training_rows,
        "feature_coverage": estimate.feature_coverage,
    }


__all__ = [
    "CALIBRATED_HAIRCUT", "CALIBRATED_SOURCE", "FEATURE_KEYS", "INTERCEPT_HAIRCUT",
    "INTERCEPT_SOURCE", "MODEL_VERSION", "materialize_estimates", "native_xg_rates", "resolve_prior_xg",
]
