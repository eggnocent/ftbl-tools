"""Point-in-time evaluation helpers for team-stat source arbitration.

The module has two intentionally separate responsibilities:

* persist one immutable, complete five-mode snapshot group; and
* evaluate already-frozen rows without calling prediction or provider code.

Settled outcomes remain outside the snapshot table and are supplied either on
plain records or by joining ``Match`` rows in :func:`load_records_from_db`.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence


ARBITRATION_MODES = (
    "legacy_current",
    "whoscored_only",
    "sofascore_only",
    "resolved_hybrid",
    "naive_both",
)
BASELINE_MODE = "legacy_current"
PROMOTION_CANDIDATE_MODE = "resolved_hybrid"
DIAGNOSTIC_ONLY_MODES = frozenset({"naive_both"})
DEFAULT_VALIDITY_LABEL = "FORWARD_VALID_SOURCE_ARBITRATION"
DEFAULT_REQUIRED_TIERS = ("A", "B", "C")
DEFAULT_BOOTSTRAP_SEED = 20260729
DEFAULT_BOOTSTRAP_SAMPLES = 2000
_EPSILON = 1e-12


class InvalidEvaluationGroup(ValueError):
    """Raised before persistence when a paired group violates its contract."""


class ImmutableSnapshotConflict(RuntimeError):
    """Raised when an existing evaluation group differs from a retry payload."""


@dataclass(frozen=True)
class EvaluationModePayload:
    """Frozen values for one source-arbitration mode."""

    canonical_input: Mapping[str, Any]
    source_provenance: Mapping[str, Any]
    probabilities: Mapping[str, Any]
    lambda_home: float | None = None
    lambda_away: float | None = None
    tier: str | None = None
    validity_label: str = DEFAULT_VALIDITY_LABEL
    excluded_from_metrics: bool = False
    exclusion_reason: str | None = None
    invariant_violations: Sequence[Any] = ()


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return _datetime_key(value)
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if hasattr(value, "__dict__"):
        return {
            key: item
            for key, item in vars(value).items()
            if not key.startswith("_")
        }
    return str(value)


def _json_copy(value: Any) -> Any:
    """Return a detached, deterministic, JSON-compatible value."""
    return json.loads(
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
            default=_json_default,
        )
    )


def _json_fingerprint(value: Any) -> str:
    encoded = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=_json_default,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _datetime_key(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _as_utc(value: datetime) -> datetime:
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def _finite_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _mapping_value(value: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in value:
            return value[key]
    return default


def _coerce_payload(value: EvaluationModePayload | Mapping[str, Any]) -> EvaluationModePayload:
    if isinstance(value, EvaluationModePayload):
        payload = value
    elif isinstance(value, Mapping):
        canonical_input = _mapping_value(
            value, "canonical_input", "canonical_input_json", "frozen_input"
        )
        source_provenance = _mapping_value(
            value, "source_provenance", "source_provenance_json", "provenance"
        )
        probabilities = _mapping_value(
            value, "probabilities", "probabilities_json"
        )
        if not isinstance(canonical_input, Mapping):
            raise InvalidEvaluationGroup("canonical_input must be a mapping")
        if not isinstance(source_provenance, Mapping):
            raise InvalidEvaluationGroup("source_provenance must be a mapping")
        if not isinstance(probabilities, Mapping):
            raise InvalidEvaluationGroup("probabilities must be a mapping")
        payload = EvaluationModePayload(
            canonical_input=canonical_input,
            source_provenance=source_provenance,
            probabilities=probabilities,
            lambda_home=_finite_float(value.get("lambda_home")),
            lambda_away=_finite_float(value.get("lambda_away")),
            tier=value.get("tier"),
            validity_label=(
                str(value.get("validity_label"))
                if value.get("validity_label")
                else DEFAULT_VALIDITY_LABEL
            ),
            excluded_from_metrics=bool(value.get("excluded_from_metrics", False)),
            exclusion_reason=value.get("exclusion_reason"),
            invariant_violations=tuple(
                value.get("invariant_violations")
                or value.get("invariant_violations_json")
                or ()
            ),
        )
    else:
        raise InvalidEvaluationGroup("mode payload must be a mapping")

    if not isinstance(payload.canonical_input, Mapping):
        raise InvalidEvaluationGroup("canonical_input must be a mapping")
    if not isinstance(payload.source_provenance, Mapping):
        raise InvalidEvaluationGroup("source_provenance must be a mapping")
    if not isinstance(payload.probabilities, Mapping):
        raise InvalidEvaluationGroup("probabilities must be a mapping")
    if payload.excluded_from_metrics and not payload.exclusion_reason:
        raise InvalidEvaluationGroup(
            "excluded snapshots must include a non-empty exclusion_reason"
        )
    if not payload.validity_label.strip():
        raise InvalidEvaluationGroup("validity_label must be non-empty")
    return payload


def _payload_semantics(
    *,
    evaluation_group_id: str,
    match_id: int,
    mode: str,
    policy_version: str,
    snapshot_at: datetime,
    kickoff_at: datetime | None,
    payload: EvaluationModePayload,
) -> dict[str, Any]:
    return {
        "evaluation_group_id": evaluation_group_id,
        "match_id": int(match_id),
        "mode": mode,
        "policy_version": policy_version,
        "tier": payload.tier,
        "snapshot_at": snapshot_at,
        "kickoff_at": kickoff_at,
        "canonical_input_json": _json_copy(payload.canonical_input),
        "source_provenance_json": _json_copy(payload.source_provenance),
        "lambda_home": payload.lambda_home,
        "lambda_away": payload.lambda_away,
        "probabilities_json": _json_copy(payload.probabilities),
        "validity_label": payload.validity_label,
        "excluded_from_metrics": payload.excluded_from_metrics,
        "exclusion_reason": payload.exclusion_reason,
        "invariant_violations_json": _json_copy(payload.invariant_violations),
    }


def _row_semantics(row: Any) -> dict[str, Any]:
    return {
        "evaluation_group_id": str(row.evaluation_group_id),
        "match_id": int(row.match_id),
        "mode": str(row.mode),
        "policy_version": str(row.policy_version),
        "tier": row.tier,
        "snapshot_at": row.snapshot_at,
        "kickoff_at": row.kickoff_at,
        "canonical_input_json": _json_copy(row.canonical_input_json),
        "source_provenance_json": _json_copy(row.source_provenance_json),
        "lambda_home": _finite_float(row.lambda_home),
        "lambda_away": _finite_float(row.lambda_away),
        "probabilities_json": _json_copy(row.probabilities_json),
        "validity_label": str(row.validity_label),
        "excluded_from_metrics": bool(row.excluded_from_metrics),
        "exclusion_reason": row.exclusion_reason,
        "invariant_violations_json": _json_copy(
            row.invariant_violations_json or []
        ),
    }


def persist_paired_snapshots(
    db: Any,
    *,
    evaluation_group_id: str,
    match_id: int,
    policy_version: str,
    snapshot_at: datetime,
    kickoff_at: datetime | None,
    mode_payloads: Mapping[str, EvaluationModePayload | Mapping[str, Any]],
    required_modes: Sequence[str] = ARBITRATION_MODES,
) -> list[Any]:
    """Stage one complete immutable evaluation group in the caller transaction.

    The function validates every mode before adding any row and calls ``flush``
    but never commits. An identical retry is idempotent. A partial or different
    retry raises :class:`ImmutableSnapshotConflict`; rows are never updated.
    """
    from backend.models.database import SourceArbitrationEvalSnapshot

    group_id = str(evaluation_group_id).strip()
    version = str(policy_version).strip()
    if not group_id:
        raise InvalidEvaluationGroup("evaluation_group_id must be non-empty")
    if not version:
        raise InvalidEvaluationGroup("policy_version must be non-empty")
    try:
        normalized_match_id = int(match_id)
    except (TypeError, ValueError) as exc:
        raise InvalidEvaluationGroup("match_id must be a positive integer") from exc
    if normalized_match_id <= 0:
        raise InvalidEvaluationGroup("match_id must be a positive integer")
    if not isinstance(snapshot_at, datetime):
        raise InvalidEvaluationGroup("snapshot_at must be a datetime")
    if kickoff_at is not None and not isinstance(kickoff_at, datetime):
        raise InvalidEvaluationGroup("kickoff_at must be a datetime or None")
    if kickoff_at is not None and _as_utc(snapshot_at) > _as_utc(kickoff_at):
        raise InvalidEvaluationGroup("snapshot_at must not be after kickoff_at")

    expected_modes = tuple(required_modes)
    if len(expected_modes) != len(set(expected_modes)):
        raise InvalidEvaluationGroup("required_modes contains duplicates")
    supplied_modes = set(mode_payloads)
    missing = set(expected_modes) - supplied_modes
    extra = supplied_modes - set(expected_modes)
    if missing or extra:
        raise InvalidEvaluationGroup(
            f"mode set mismatch: missing={sorted(missing)} extra={sorted(extra)}"
        )

    coerced = {
        mode: _coerce_payload(mode_payloads[mode])
        for mode in expected_modes
    }
    tiers = {payload.tier for payload in coerced.values() if payload.tier}
    if len(tiers) > 1:
        raise InvalidEvaluationGroup(
            f"all paired modes must use one tier, got {sorted(tiers)}"
        )
    desired = {
        mode: _payload_semantics(
            evaluation_group_id=group_id,
            match_id=normalized_match_id,
            mode=mode,
            policy_version=version,
            snapshot_at=snapshot_at,
            kickoff_at=kickoff_at,
            payload=payload,
        )
        for mode, payload in coerced.items()
    }

    existing = (
        db.query(SourceArbitrationEvalSnapshot)
        .filter(
            SourceArbitrationEvalSnapshot.evaluation_group_id == group_id
        )
        .all()
    )
    if existing:
        existing_by_mode = {row.mode: row for row in existing}
        if set(existing_by_mode) != set(expected_modes):
            raise ImmutableSnapshotConflict(
                f"evaluation group {group_id!r} already exists but is incomplete"
            )
        for mode in expected_modes:
            if _json_fingerprint(_row_semantics(existing_by_mode[mode])) != (
                _json_fingerprint(desired[mode])
            ):
                raise ImmutableSnapshotConflict(
                    f"evaluation group {group_id!r} mode {mode!r} differs "
                    "from the immutable stored snapshot"
                )
        return [existing_by_mode[mode] for mode in expected_modes]

    rows = [
        SourceArbitrationEvalSnapshot(**desired[mode])
        for mode in expected_modes
    ]
    db.add_all(rows)
    db.flush()
    return rows


def _record_value(record: Any, *names: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return _mapping_value(record, *names, default=default)
    for name in names:
        if hasattr(record, name):
            return getattr(record, name)
    return default


def _json_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
    return dict(value) if isinstance(value, Mapping) else {}


def _probability(
    value: Any,
    *,
    percentage: bool = False,
) -> float | None:
    number = _finite_float(value)
    if number is None or number < 0.0 or number > 100.0:
        return None
    if percentage or number > 1.0:
        number /= 100.0
    return number


def _first_probability(*values: Any) -> float | None:
    for value in values:
        probability = _probability(value)
        if probability is not None:
            return probability
    return None


def normalize_probabilities(value: Any) -> dict[str, float | None]:
    """Normalize flat and nested probability-engine output shapes."""
    raw = _json_mapping(value)
    ensemble_one_x_two = _json_mapping(raw.get("p1x2"))
    one_x_two = _json_mapping(
        raw.get("1x2")
        or raw.get("one_x_two")
        or raw.get("match_result")
    )
    markets = _json_mapping(raw.get("markets"))
    totals = _json_mapping(
        raw.get("totals")
        or raw.get("over_under")
        or markets.get("totals")
        or markets.get("over_under")
    )
    ensemble_btts = _json_mapping(raw.get("p_btts"))
    # The score-engine value is intentionally preserved separately from the
    # final BTTS market probability.  Prefer the latter when it was frozen by
    # the production selector; old rows fall back to the ensemble value.
    production_btts = _json_mapping(raw.get("p_btts_production"))
    btts = _json_mapping(raw.get("btts") or markets.get("btts"))

    home = _first_probability(
        raw.get("home_win"), raw.get("home"), one_x_two.get("home_win"),
        one_x_two.get("home"), one_x_two.get("1"),
        _probability(ensemble_one_x_two.get("home"), percentage=True),
    )
    draw = _first_probability(
        raw.get("draw"), one_x_two.get("draw"), one_x_two.get("x"),
        _probability(ensemble_one_x_two.get("draw"), percentage=True),
    )
    away = _first_probability(
        raw.get("away_win"), raw.get("away"), one_x_two.get("away_win"),
        one_x_two.get("away"), one_x_two.get("2"),
        _probability(ensemble_one_x_two.get("away"), percentage=True),
    )
    under = _first_probability(
        raw.get("under_2_5"), raw.get("under25"), totals.get("under_2_5"),
        totals.get("under25"),
    )
    over = _first_probability(
        raw.get("over_2_5"), raw.get("over25"), totals.get("over_2_5"),
        totals.get("over25"),
    )
    if over is None:
        over = _probability(
            _json_mapping(raw.get("ou_table")).get("2.5"),
            percentage=True,
        )
    if under is None and over is not None:
        under = 1.0 - over

    btts_yes = _first_probability(
        raw.get("btts_yes"), btts.get("yes"), btts.get("btts_yes"),
        _probability(production_btts.get("yes"), percentage=True),
        _probability(ensemble_btts.get("yes"), percentage=True),
    )
    btts_no = _first_probability(
        raw.get("btts_no"), btts.get("no"), btts.get("btts_no"),
        _probability(production_btts.get("no"), percentage=True),
        _probability(ensemble_btts.get("no"), percentage=True),
    )
    if btts_yes is None and btts_no is not None:
        btts_yes = 1.0 - btts_no

    return {
        "home_win": home,
        "draw": draw,
        "away_win": away,
        "under_2_5": under,
        "btts_yes": btts_yes,
    }


def _scores(record: Any) -> tuple[int | None, int | None]:
    outcome = _json_mapping(_record_value(record, "outcome", "result", default={}))
    status = _record_value(
        record,
        "outcome_status",
        "match_status",
        "status",
        default=outcome.get("status"),
    )
    if status is not None and str(status).strip().casefold() not in {
        "finished",
        "completed",
        "final",
        "ft",
    }:
        return None, None
    home = _record_value(
        record,
        "outcome_home_goals",
        "home_score",
        "home_goals",
        default=outcome.get("home_score", outcome.get("home_goals")),
    )
    away = _record_value(
        record,
        "outcome_away_goals",
        "away_score",
        "away_goals",
        default=outcome.get("away_score", outcome.get("away_goals")),
    )
    try:
        parsed_home = int(home) if home is not None else None
        parsed_away = int(away) if away is not None else None
    except (TypeError, ValueError):
        return None, None
    if (
        (parsed_home is not None and parsed_home < 0)
        or (parsed_away is not None and parsed_away < 0)
    ):
        return None, None
    return parsed_home, parsed_away


def _outcome_key(home_score: int, away_score: int) -> str:
    if home_score > away_score:
        return "home_win"
    if home_score < away_score:
        return "away_win"
    return "draw"


def _clip_probability(value: float) -> float:
    return max(_EPSILON, min(1.0 - _EPSILON, value))


def _record_metric_values(record: Any) -> dict[str, float | str | None]:
    probabilities = normalize_probabilities(
        _record_value(record, "probabilities_json", "probabilities", default={})
    )
    home_score, away_score = _scores(record)
    if home_score is None or away_score is None:
        return {
            "log_loss_1x2": None,
            "brier_1x2": None,
            "log_loss_under_2_5": None,
            "brier_under_2_5": None,
            "log_loss_btts": None,
            "brier_btts": None,
            "goals_abs_error": None,
            "goals_sq_error": None,
            "top_probability": None,
            "top_correct": None,
            "under_probability": None,
            "actual_under": None,
            "btts_probability": None,
            "actual_btts": None,
            "outcome": None,
        }

    outcome = _outcome_key(home_score, away_score)
    one_x_two = {
        key: probabilities[key]
        for key in ("home_win", "draw", "away_win")
    }
    ll_1x2 = None
    brier_1x2 = None
    top_probability = None
    top_correct = None
    if all(value is not None for value in one_x_two.values()):
        actual_probability = _clip_probability(float(one_x_two[outcome]))
        ll_1x2 = -math.log(actual_probability)
        brier_1x2 = sum(
            (float(probability) - (1.0 if key == outcome else 0.0)) ** 2
            for key, probability in one_x_two.items()
        ) / 3.0
        top_key = max(one_x_two, key=lambda key: float(one_x_two[key]))
        top_probability = float(one_x_two[top_key])
        top_correct = 1.0 if top_key == outcome else 0.0

    total_goals = home_score + away_score
    actual_under = 1.0 if total_goals < 2.5 else 0.0
    under_probability = probabilities["under_2_5"]
    ll_under = None
    brier_under = None
    if under_probability is not None:
        probability_of_actual = (
            under_probability if actual_under else 1.0 - under_probability
        )
        ll_under = -math.log(_clip_probability(probability_of_actual))
        brier_under = (under_probability - actual_under) ** 2

    actual_btts = 1.0 if home_score > 0 and away_score > 0 else 0.0
    btts_probability = probabilities["btts_yes"]
    ll_btts = None
    brier_btts = None
    if btts_probability is not None:
        probability_of_actual = (
            btts_probability if actual_btts else 1.0 - btts_probability
        )
        ll_btts = -math.log(_clip_probability(probability_of_actual))
        brier_btts = (btts_probability - actual_btts) ** 2

    lambda_home = _finite_float(_record_value(record, "lambda_home"))
    lambda_away = _finite_float(_record_value(record, "lambda_away"))
    goals_abs_error = None
    goals_sq_error = None
    if lambda_home is not None and lambda_away is not None:
        goals_error = lambda_home + lambda_away - total_goals
        goals_abs_error = abs(goals_error)
        goals_sq_error = goals_error ** 2

    return {
        "log_loss_1x2": ll_1x2,
        "brier_1x2": brier_1x2,
        "log_loss_under_2_5": ll_under,
        "brier_under_2_5": brier_under,
        "log_loss_btts": ll_btts,
        "brier_btts": brier_btts,
        "goals_abs_error": goals_abs_error,
        "goals_sq_error": goals_sq_error,
        "top_probability": top_probability,
        "top_correct": top_correct,
        "under_probability": under_probability,
        "actual_under": actual_under,
        "btts_probability": btts_probability,
        "actual_btts": actual_btts,
        "outcome": outcome,
    }


def _mean(values: Iterable[float | None]) -> float | None:
    numbers = [float(value) for value in values if value is not None]
    return sum(numbers) / len(numbers) if numbers else None


def _rounded(value: float | None, digits: int = 6) -> float | None:
    return round(value, digits) if value is not None else None


def calibration_error(
    probabilities: Sequence[float],
    outcomes: Sequence[float],
    *,
    n_bins: int = 10,
) -> dict[str, Any]:
    """Return deterministic ECE/MCE with equal-width probability bins."""
    if len(probabilities) != len(outcomes):
        raise ValueError("probabilities and outcomes must have equal length")
    if n_bins <= 0:
        raise ValueError("n_bins must be positive")

    bins: dict[int, list[tuple[float, float]]] = defaultdict(list)
    for probability, outcome in zip(probabilities, outcomes):
        p = _probability(probability)
        actual = _finite_float(outcome)
        if p is None or actual is None or actual not in (0.0, 1.0):
            continue
        index = min(int(p * n_bins), n_bins - 1)
        bins[index].append((p, actual))

    total = sum(len(items) for items in bins.values())
    if total == 0:
        return {"n": 0, "ece": None, "mce": None, "bins": []}

    ece = 0.0
    mce = 0.0
    report_bins = []
    for index in sorted(bins):
        items = bins[index]
        avg_probability = sum(item[0] for item in items) / len(items)
        actual_rate = sum(item[1] for item in items) / len(items)
        gap = abs(actual_rate - avg_probability)
        ece += (len(items) / total) * gap
        mce = max(mce, gap)
        report_bins.append(
            {
                "bin": index,
                "lower": index / n_bins,
                "upper": (index + 1) / n_bins,
                "n": len(items),
                "mean_probability": _rounded(avg_probability),
                "actual_rate": _rounded(actual_rate),
                "absolute_gap": _rounded(gap),
            }
        )
    return {
        "n": total,
        "ece": _rounded(ece),
        "mce": _rounded(mce),
        "bins": report_bins,
    }


def _invariant_violations(record: Any) -> list[Any]:
    value = _record_value(
        record,
        "invariant_violations_json",
        "invariant_violations",
        default=None,
    )
    if value is None:
        provenance = _json_mapping(
            _record_value(
                record,
                "source_provenance_json",
                "source_provenance",
                "provenance",
                default={},
            )
        )
        value = provenance.get("policy_violations") or provenance.get("violations")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return [value] if value.strip() else []
    if isinstance(value, Mapping):
        return [key for key, enabled in value.items() if enabled]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return list(value)
    return [value] if value else []


def _record_tier(record: Any) -> str:
    tier = _record_value(record, "tier")
    if tier is None:
        canonical_input = _json_mapping(
            _record_value(
                record,
                "canonical_input_json",
                "canonical_input",
                default={},
            )
        )
        tier = canonical_input.get("tier")
    return str(tier).upper() if tier else "UNKNOWN"


def _source_influenced(record: Any) -> bool:
    direct = _record_value(record, "source_influenced", default=None)
    if direct is not None:
        return bool(direct)
    provenance = _json_mapping(
        _record_value(
            record,
            "source_provenance_json",
            "source_provenance",
            "provenance",
            default={},
        )
    )
    if "source_influenced" in provenance:
        return bool(provenance["source_influenced"])
    family_sources = provenance.get("family_sources")
    if isinstance(family_sources, Mapping) and family_sources:
        return any(
            str(source).lower() not in {"legacy", "legacy_current", "none"}
            for source in family_sources.values()
        )
    canonical_input = _json_mapping(
        _record_value(
            record,
            "canonical_input_json",
            "canonical_input",
            default={},
        )
    )
    return bool(canonical_input.get("source_influenced", False))


def _record_evaluation_engine(record: Any) -> str:
    provenance = _json_mapping(
        _record_value(
            record,
            "source_provenance_json",
            "source_provenance",
            "provenance",
            default={},
        )
    )
    return str(provenance.get("evaluation_engine") or "UNSPECIFIED")


def _record_competition(record: Any) -> str:
    direct = _record_value(
        record, "competition", "competition_key", "league", default=None
    )
    if direct:
        return str(direct)
    canonical_input = _json_mapping(
        _record_value(
            record,
            "canonical_input_json",
            "canonical_input",
            default={},
        )
    )
    for key in ("competition", "competition_key", "league"):
        if canonical_input.get(key):
            return str(canonical_input[key])
    return "UNKNOWN"


def _selected_sources(record: Any) -> list[str]:
    provenance = _json_mapping(
        _record_value(
            record,
            "source_provenance_json",
            "source_provenance",
            "provenance",
            default={},
        )
    )
    sources = provenance.get("family_sources") or provenance.get("selected_sources")
    if isinstance(sources, Mapping):
        return [str(source) for source in sources.values() if source]
    if isinstance(sources, Sequence) and not isinstance(sources, (str, bytes)):
        return [str(source) for source in sources if source]
    return []


def _fallback_reasons(record: Any) -> list[str]:
    provenance = _json_mapping(
        _record_value(
            record,
            "source_provenance_json",
            "source_provenance",
            "provenance",
            default={},
        )
    )
    reasons: list[str] = []
    explicit = provenance.get("fallback_reasons")
    if isinstance(explicit, Mapping):
        reasons.extend(str(reason) for reason in explicit.values() if reason)
    elif isinstance(explicit, Sequence) and not isinstance(explicit, (str, bytes)):
        reasons.extend(str(reason) for reason in explicit if reason)
    selection_reasons = provenance.get("selection_reasons")
    if isinstance(selection_reasons, Mapping):
        reasons.extend(
            str(reason)
            for reason in selection_reasons.values()
            if reason and "FALLBACK" in str(reason).upper()
        )
    return reasons


def _disagreement_values(value: Any) -> list[float]:
    values: list[float] = []
    if isinstance(value, Mapping):
        for key, child in value.items():
            if str(key) == "disagreement":
                number = _finite_float(child)
                if number is not None and number >= 0.0:
                    values.append(number)
            else:
                values.extend(_disagreement_values(child))
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for child in value:
            values.extend(_disagreement_values(child))
    return values


def _operational_breakdown(records: Sequence[Any]) -> dict[str, Any]:
    source_counts: Counter[str] = Counter()
    fallback_counts: Counter[str] = Counter()
    disagreement_counts: Counter[str] = Counter()
    availability_counts: Counter[str] = Counter()
    records_with_source = 0
    for record in records:
        if bool(_record_value(record, "excluded_from_metrics", default=False)):
            availability_counts[
                str(_record_value(record, "exclusion_reason") or "UNSPECIFIED")
            ] += 1
        else:
            availability_counts["AVAILABLE"] += 1
        sources = _selected_sources(record)
        if sources:
            records_with_source += 1
            source_counts.update(sources)
        fallback_counts.update(_fallback_reasons(record))
        provenance = _json_mapping(
            _record_value(
                record,
                "source_provenance_json",
                "source_provenance",
                "provenance",
                default={},
            )
        )
        disagreements = _disagreement_values(provenance)
        if not disagreements:
            disagreement_counts["unavailable"] += 1
        for disagreement in disagreements:
            if disagreement <= 0.10:
                disagreement_counts["0.00-0.10"] += 1
            elif disagreement <= 0.25:
                disagreement_counts["0.10-0.25"] += 1
            else:
                disagreement_counts[">0.25"] += 1
    return {
        "source_coverage": {
            "records": len(records),
            "records_with_selected_source": records_with_source,
            "record_coverage_rate": _rounded(
                records_with_source / len(records) if records else None
            ),
            "selected_source_counts": dict(sorted(source_counts.items())),
        },
        "fallback_reasons": dict(sorted(fallback_counts.items())),
        "mode_availability": dict(sorted(availability_counts.items())),
        "disagreement_buckets": dict(sorted(disagreement_counts.items())),
    }


def compute_mode_metrics(records: Sequence[Any]) -> dict[str, Any]:
    """Compute primary scoring and calibration metrics for one mode."""
    eligible = [
        record
        for record in records
        if not bool(_record_value(record, "excluded_from_metrics", default=False))
    ]
    values = [_record_metric_values(record) for record in eligible]
    settled = [
        (record, metric)
        for record, metric in zip(eligible, values)
        if metric["outcome"] is not None
    ]

    top_probabilities = [
        float(metric["top_probability"])
        for _, metric in settled
        if metric["top_probability"] is not None
    ]
    top_outcomes = [
        float(metric["top_correct"])
        for _, metric in settled
        if metric["top_probability"] is not None
    ]
    under_probabilities = [
        float(metric["under_probability"])
        for _, metric in settled
        if metric["under_probability"] is not None
    ]
    under_outcomes = [
        float(metric["actual_under"])
        for _, metric in settled
        if metric["under_probability"] is not None
    ]
    btts_probabilities = [
        float(metric["btts_probability"])
        for _, metric in settled
        if metric["btts_probability"] is not None
    ]
    btts_outcomes = [
        float(metric["actual_btts"])
        for _, metric in settled
        if metric["btts_probability"] is not None
    ]

    tier_counts = Counter(_record_tier(record) for record, _ in settled)
    influenced_by_tier = Counter(
        _record_tier(record)
        for record, _ in settled
        if _source_influenced(record)
    )
    exclusion_reasons = Counter(
        str(_record_value(record, "exclusion_reason") or "UNSPECIFIED")
        for record in records
        if bool(_record_value(record, "excluded_from_metrics", default=False))
    )

    goals_mse = _mean(metric["goals_sq_error"] for _, metric in settled)
    log_loss_1x2 = _rounded(
        _mean(metric["log_loss_1x2"] for _, metric in settled)
    )
    log_loss_under = _rounded(
        _mean(metric["log_loss_under_2_5"] for _, metric in settled)
    )
    log_loss_btts = _rounded(
        _mean(metric["log_loss_btts"] for _, metric in settled)
    )
    goals_mae = _rounded(
        _mean(metric["goals_abs_error"] for _, metric in settled)
    )
    goals_rmse = _rounded(
        math.sqrt(goals_mse) if goals_mse is not None else None
    )
    calibration_1x2 = calibration_error(top_probabilities, top_outcomes)
    calibration_under = calibration_error(under_probabilities, under_outcomes)
    calibration_btts = calibration_error(btts_probabilities, btts_outcomes)
    return {
        "n_input": len(records),
        "n_eligible": len(eligible),
        "n_settled": len(settled),
        "n_excluded": len(records) - len(eligible),
        "n_source_influenced": sum(influenced_by_tier.values()),
        "source_influenced_by_tier": dict(sorted(influenced_by_tier.items())),
        "settled_by_tier": dict(sorted(tier_counts.items())),
        "policy_violation_count": sum(
            len(_invariant_violations(record)) for record in records
        ),
        "exclusion_reasons": dict(sorted(exclusion_reasons.items())),
        "log_loss_1x2": log_loss_1x2,
        "logloss_1x2": log_loss_1x2,
        "brier_1x2": _rounded(
            _mean(metric["brier_1x2"] for _, metric in settled)
        ),
        "log_loss_under_2_5": log_loss_under,
        "logloss_under_2_5": log_loss_under,
        "brier_under_2_5": _rounded(
            _mean(metric["brier_under_2_5"] for _, metric in settled)
        ),
        "log_loss_btts": log_loss_btts,
        "logloss_btts": log_loss_btts,
        "brier_btts": _rounded(
            _mean(metric["brier_btts"] for _, metric in settled)
        ),
        "goals_mae": goals_mae,
        "goals_rmse": goals_rmse,
        "total_goals_mae": goals_mae,
        "total_goals_rmse": goals_rmse,
        "calibration_1x2": calibration_1x2,
        "ece_1x2": calibration_1x2["ece"],
        "mce_1x2": calibration_1x2["mce"],
        "calibration_under_2_5": calibration_under,
        "ece_under_2_5": calibration_under["ece"],
        "mce_under_2_5": calibration_under["mce"],
        "calibration_btts": calibration_btts,
        "ece_btts": calibration_btts["ece"],
        "mce_btts": calibration_btts["mce"],
    }


def _quantile(sorted_values: Sequence[float], probability: float) -> float:
    if not sorted_values:
        raise ValueError("cannot compute a quantile of an empty sequence")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    position = (len(sorted_values) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(sorted_values[lower])
    weight = position - lower
    return (
        float(sorted_values[lower]) * (1.0 - weight)
        + float(sorted_values[upper]) * weight
    )


def deterministic_bootstrap_ci(
    values: Sequence[float],
    *,
    confidence: float = 0.95,
    samples: int = DEFAULT_BOOTSTRAP_SAMPLES,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
) -> dict[str, float | int | None]:
    """Percentile bootstrap CI for the mean using a fixed local RNG."""
    numbers = [
        float(value)
        for value in values
        if _finite_float(value) is not None
    ]
    if not numbers:
        return {"n": 0, "mean": None, "lower": None, "upper": None}
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be between 0 and 1")
    if samples <= 0:
        raise ValueError("samples must be positive")

    rng = random.Random(seed)
    size = len(numbers)
    boot_means = []
    for _ in range(samples):
        boot_means.append(
            sum(numbers[rng.randrange(size)] for _ in range(size)) / size
        )
    boot_means.sort()
    alpha = (1.0 - confidence) / 2.0
    return {
        "n": size,
        "mean": _rounded(sum(numbers) / size),
        "lower": _rounded(_quantile(boot_means, alpha)),
        "upper": _rounded(_quantile(boot_means, 1.0 - alpha)),
    }


def _pair_key(record: Any) -> tuple[str, int, str]:
    group_id = _record_value(
        record, "evaluation_group_id", "evaluation_group", default=None
    )
    match_id = int(_record_value(record, "match_id"))
    policy_version = str(_record_value(record, "policy_version", default=""))
    return str(group_id or match_id), match_id, policy_version


def _comparison_key(record: Any) -> tuple[int, str]:
    return (
        int(_record_value(record, "match_id")),
        str(_record_value(record, "policy_version", default="")),
    )


def _record_snapshot_at(record: Any) -> datetime:
    value = _record_value(
        record,
        "snapshot_at",
        "decision_at",
        "created_at",
        default=None,
    )
    if isinstance(value, datetime):
        # Records can come from SQLAlchemy (naive UTC) or JSON/API payloads
        # (aware UTC).  Normalize both before comparing rerun timestamps.
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc).replace(tzinfo=None)
            return parsed
        except ValueError:
            pass
    return datetime.min


def _record_kickoff_at(record: Any) -> datetime | None:
    value = _record_value(record, "kickoff_at", "match_date", default=None)
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc).replace(tzinfo=None)
            return parsed
        except ValueError:
            return None
    return None


def _group_is_strictly_pre_kickoff(group_rows: Sequence[Any]) -> bool:
    if any(
        str(_record_value(row, "exclusion_reason") or "").upper()
        == "NOT_STRICTLY_PRE_KICKOFF"
        for row in group_rows
    ):
        return False
    snapshot_at = _record_snapshot_at(group_rows[0])
    kickoff_at = _record_kickoff_at(group_rows[0])
    # Older exported records may not carry timestamps. Preserve their existing
    # eligibility unless they were explicitly marked as post-kickoff.
    if snapshot_at == datetime.min or kickoff_at is None:
        return True
    return snapshot_at < kickoff_at


def _complete_pair_universe(
    records: Sequence[Any],
    *,
    modes: Sequence[str],
) -> tuple[list[Any], dict[str, Any]]:
    grouped: dict[tuple[str, int, str], dict[str, Any]] = defaultdict(dict)
    duplicate_rows = 0
    for record in records:
        mode = str(_record_value(record, "mode", default=""))
        key = _pair_key(record)
        if mode in grouped[key]:
            duplicate_rows += 1
            continue
        grouped[key][mode] = record

    required = set(modes)
    complete_groups: dict[tuple[str, int, str], list[Any]] = {}
    missing_mode_groups = 0
    for key, rows_by_mode in grouped.items():
        if set(rows_by_mode) != required:
            missing_mode_groups += 1
            continue
        complete_groups[key] = [rows_by_mode[mode] for mode in modes]

    # Repeated clicks/reruns must not inflate n or bootstrap confidence. Keep
    # the latest immutable *strictly pre-kickoff* forecast group. A later debug
    # or post-kickoff group must not erase usable forward evidence.
    selected_by_match: dict[tuple[int, str], list[Any]] = {}
    for group_rows in complete_groups.values():
        match_key = _comparison_key(group_rows[0])
        existing = selected_by_match.get(match_key)
        candidate_rank = (
            int(_group_is_strictly_pre_kickoff(group_rows)),
            _record_snapshot_at(group_rows[0]),
        )
        existing_rank = None
        if existing is not None:
            existing_rank = (
                int(_group_is_strictly_pre_kickoff(existing)),
                _record_snapshot_at(existing[0]),
            )
        if existing_rank is None or candidate_rank > existing_rank:
            selected_by_match[match_key] = group_rows

    selected_groups = list(selected_by_match.values())
    selected_records = [
        record for group_rows in selected_groups for record in group_rows
    ]
    excluded_groups = 0
    unsettled_groups = 0
    fully_paired_groups = 0
    exclusion_reasons: Counter[str] = Counter()
    pairwise_by_mode: Counter[str] = Counter()
    for group_rows in selected_groups:
        excluded = [
            row
            for row in group_rows
            if bool(_record_value(row, "excluded_from_metrics", default=False))
        ]
        if excluded:
            excluded_groups += 1
            for row in excluded:
                exclusion_reasons[
                    str(_record_value(row, "exclusion_reason") or "UNSPECIFIED")
                ] += 1
        unsettled = any(None in _scores(row) for row in group_rows)
        if unsettled:
            unsettled_groups += 1
        if not excluded and not unsettled:
            fully_paired_groups += 1

        rows_by_mode = {
            str(_record_value(row, "mode")): row for row in group_rows
        }
        baseline = rows_by_mode.get(BASELINE_MODE)
        for mode in modes:
            candidate = rows_by_mode.get(mode)
            if (
                baseline is not None
                and candidate is not None
                and not bool(
                    _record_value(
                        baseline,
                        "excluded_from_metrics",
                        default=False,
                    )
                )
                and not bool(
                    _record_value(
                        candidate,
                        "excluded_from_metrics",
                        default=False,
                    )
                )
                and None not in _scores(baseline)
                and None not in _scores(candidate)
            ):
                pairwise_by_mode[mode] += 1

    return selected_records, {
        "input_rows": len(records),
        "input_groups": len(grouped),
        "contract_complete_groups": len(complete_groups),
        "selected_match_groups": len(selected_groups),
        "selected_strict_pre_kickoff_groups": sum(
            _group_is_strictly_pre_kickoff(group_rows)
            for group_rows in selected_groups
        ),
        "duplicate_forecast_groups_suppressed": (
            len(complete_groups) - len(selected_groups)
        ),
        "complete_paired_groups": fully_paired_groups,
        "pairwise_groups_by_mode": dict(sorted(pairwise_by_mode.items())),
        "groups_missing_modes": missing_mode_groups,
        "groups_excluded": excluded_groups,
        "groups_unsettled": unsettled_groups,
        "duplicate_rows_ignored": duplicate_rows,
        "exclusion_reasons": dict(sorted(exclusion_reasons.items())),
    }


def _comparison(
    baseline_records: Sequence[Any],
    candidate_records: Sequence[Any],
    *,
    bootstrap_samples: int,
    bootstrap_seed: int,
) -> dict[str, Any]:
    baseline = {_comparison_key(record): record for record in baseline_records}
    candidate = {_comparison_key(record): record for record in candidate_records}
    keys = sorted(set(baseline) & set(candidate))

    log_loss_deltas = []
    brier_deltas = []
    tier_log_loss_deltas: dict[str, list[float]] = defaultdict(list)
    for key in keys:
        base_values = _record_metric_values(baseline[key])
        candidate_values = _record_metric_values(candidate[key])
        base_ll = base_values["log_loss_1x2"]
        candidate_ll = candidate_values["log_loss_1x2"]
        if base_ll is not None and candidate_ll is not None:
            delta = float(candidate_ll) - float(base_ll)
            log_loss_deltas.append(delta)
            tier_log_loss_deltas[_record_tier(candidate[key])].append(delta)
        base_brier = base_values["brier_1x2"]
        candidate_brier = candidate_values["brier_1x2"]
        if base_brier is not None and candidate_brier is not None:
            brier_deltas.append(float(candidate_brier) - float(base_brier))

    ci = deterministic_bootstrap_ci(
        log_loss_deltas,
        samples=bootstrap_samples,
        seed=bootstrap_seed,
    )
    tier_deltas = {
        tier: _rounded(_mean(values))
        for tier, values in sorted(tier_log_loss_deltas.items())
    }
    mean_delta_log_loss = _rounded(_mean(log_loss_deltas))
    mean_delta_brier = _rounded(_mean(brier_deltas))
    paired_win_rate = _rounded(
        (
            sum(delta < 0.0 for delta in log_loss_deltas)
            / len(log_loss_deltas)
        )
        if log_loss_deltas
        else None
    )
    return {
        "n_pairs": len(keys),
        "n_log_loss_pairs": len(log_loss_deltas),
        "n_brier_pairs": len(brier_deltas),
        "mean_delta_log_loss_1x2": mean_delta_log_loss,
        "mean_delta_logloss_1x2": mean_delta_log_loss,
        "mean_delta_brier_1x2": mean_delta_brier,
        "paired_win_rate": paired_win_rate,
        "candidate_better_pct": _rounded(
            paired_win_rate * 100.0 if paired_win_rate is not None else None
        ),
        "log_loss_bootstrap_ci_95": ci,
        "logloss_bootstrap_ci_95": ci,
        "mean_delta_log_loss_by_tier": tier_deltas,
    }


def _gate(
    passed: bool,
    *,
    actual: Any,
    required: Any,
) -> dict[str, Any]:
    return {"passed": bool(passed), "actual": actual, "required": required}


def evaluate_promotion_gates(
    *,
    n_paired: int,
    mean_delta_log_loss: float | None,
    mean_delta_brier: float | None,
    paired_win_rate: float | None,
    bootstrap_ci_upper: float | None,
    candidate_ece: float | None,
    baseline_ece: float | None,
    source_influenced_by_tier: Mapping[str, int],
    policy_violation_count: int,
    mean_delta_log_loss_by_tier: Mapping[str, float | None] | None = None,
    required_tiers: Sequence[str] = DEFAULT_REQUIRED_TIERS,
    policy_versions: Sequence[str] | None = None,
    evaluation_engines: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Apply offline evidence gates; a pass still requires manual approval."""
    normalized_influenced = {
        str(tier).upper(): int(count)
        for tier, count in source_influenced_by_tier.items()
    }
    missing_tier_counts = {
        str(tier).upper(): normalized_influenced.get(str(tier).upper(), 0)
        for tier in required_tiers
    }
    tier_deltas = {
        str(tier).upper(): _finite_float(delta)
        for tier, delta in (mean_delta_log_loss_by_tier or {}).items()
    }
    tier_regressions = {
        tier: delta
        for tier, delta in tier_deltas.items()
        if delta is not None and delta > 0.01
    }
    ece_delta = (
        candidate_ece - baseline_ece
        if candidate_ece is not None and baseline_ece is not None
        else None
    )
    calibration_passed = (
        candidate_ece is not None
        and (
            candidate_ece <= 0.05
            or (ece_delta is not None and ece_delta <= 0.01)
        )
    )
    normalized_policy_versions = (
        sorted({str(version) for version in policy_versions if str(version).strip()})
        if policy_versions is not None
        else None
    )
    normalized_evaluation_engines = (
        sorted({str(engine) for engine in evaluation_engines if str(engine).strip()})
        if evaluation_engines is not None
        else None
    )

    gates = {
        "single_policy_version": _gate(
            normalized_policy_versions is None
            or len(normalized_policy_versions) == 1,
            actual=normalized_policy_versions,
            required="exactly one policy version",
        ),
        "single_evaluation_engine": _gate(
            normalized_evaluation_engines is None
            or len(normalized_evaluation_engines) == 1,
            actual=normalized_evaluation_engines,
            required="exactly one evaluation engine",
        ),
        "minimum_paired_sample": _gate(
            n_paired >= 100, actual=n_paired, required=">=100"
        ),
        "minimum_source_influenced_per_tier": _gate(
            all(count >= 50 for count in missing_tier_counts.values()),
            actual=missing_tier_counts,
            required=">=50 for every required tier",
        ),
        "log_loss_improvement": _gate(
            mean_delta_log_loss is not None and mean_delta_log_loss <= -0.02,
            actual=mean_delta_log_loss,
            required="<=-0.02",
        ),
        "brier_improvement": _gate(
            mean_delta_brier is not None and mean_delta_brier <= -0.01,
            actual=mean_delta_brier,
            required="<=-0.01",
        ),
        "paired_win_rate": _gate(
            paired_win_rate is not None and paired_win_rate > 0.55,
            actual=paired_win_rate,
            required=">0.55",
        ),
        "bootstrap_ci_upper": _gate(
            bootstrap_ci_upper is not None and bootstrap_ci_upper <= 0.0,
            actual=bootstrap_ci_upper,
            required="<=0",
        ),
        "calibration": _gate(
            calibration_passed,
            actual={
                "candidate_ece": candidate_ece,
                "baseline_ece": baseline_ece,
                "delta_ece": ece_delta,
            },
            required="candidate ECE <=0.05 or ECE regression <=0.01",
        ),
        "no_tier_regression": _gate(
            not tier_regressions,
            actual=tier_regressions,
            required="no tier delta log loss >0.01",
        ),
        "zero_policy_violations": _gate(
            policy_violation_count == 0,
            actual=policy_violation_count,
            required="==0",
        ),
    }
    blockers = [name for name, detail in gates.items() if not detail["passed"]]
    eligible = not blockers
    return {
        "eligible_for_manual_approval": eligible,
        "automatic_promotion_allowed": False,
        "decision": "ELIGIBLE_FOR_MANUAL_APPROVAL" if eligible else "HOLD",
        "gates": gates,
        "blockers": blockers,
    }


def _metric_breakdown(
    records: Sequence[Any],
    *,
    key_fn: Callable[[Any], str],
) -> dict[str, dict[str, Any]]:
    keys = sorted({key_fn(record) for record in records})
    return {
        key: {
            mode: compute_mode_metrics(
                [
                    record
                    for record in records
                    if key_fn(record) == key
                    and _record_value(record, "mode") == mode
                ]
            )
            for mode in ARBITRATION_MODES
        }
        for key in keys
    }


def _pairwise_mode_records(
    records: Sequence[Any],
    mode: str,
) -> tuple[list[Any], list[Any]]:
    grouped: dict[tuple[int, str], dict[str, Any]] = defaultdict(dict)
    for record in records:
        grouped[_comparison_key(record)][
            str(_record_value(record, "mode", default=""))
        ] = record
    baseline_rows: list[Any] = []
    candidate_rows: list[Any] = []
    for rows in grouped.values():
        baseline = rows.get(BASELINE_MODE)
        candidate = rows.get(mode)
        if baseline is None or candidate is None:
            continue
        if bool(_record_value(baseline, "excluded_from_metrics", default=False)):
            continue
        if bool(_record_value(candidate, "excluded_from_metrics", default=False)):
            continue
        if None in _scores(baseline) or None in _scores(candidate):
            continue
        baseline_rows.append(baseline)
        candidate_rows.append(candidate)
    return baseline_rows, candidate_rows


_EXPECTED_AVAILABILITY_VIOLATION_PREFIXES = (
    "PAIR_COHERENCE_SOURCE_UNAVAILABLE:",
    "PAIR_COHERENCE_NO_CANDIDATE_FAMILIES",
)


def _hard_invariant_violations(record: Any) -> list[str]:
    return [
        violation
        for violation in _invariant_violations(record)
        if not any(
            violation.startswith(prefix)
            for prefix in _EXPECTED_AVAILABILITY_VIOLATION_PREFIXES
        )
    ]


def build_five_mode_report(
    records: Sequence[Any],
    *,
    bootstrap_samples: int = DEFAULT_BOOTSTRAP_SAMPLES,
    bootstrap_seed: int = DEFAULT_BOOTSTRAP_SEED,
    required_tiers: Sequence[str] = DEFAULT_REQUIRED_TIERS,
) -> dict[str, Any]:
    """Build the fixed five-mode paired ablation and promotion report."""
    paired_records, universe = _complete_pair_universe(
        records, modes=ARBITRATION_MODES
    )
    by_mode = {
        mode: [
            record
            for record in paired_records
            if _record_value(record, "mode") == mode
        ]
        for mode in ARBITRATION_MODES
    }
    metrics_by_mode = {
        mode: compute_mode_metrics(mode_records)
        for mode, mode_records in by_mode.items()
    }
    pairwise_rows = {
        mode: _pairwise_mode_records(paired_records, mode)
        for mode in ARBITRATION_MODES
    }
    comparisons = {
        mode: _comparison(
            pairwise_rows[mode][0],
            pairwise_rows[mode][1],
            bootstrap_samples=bootstrap_samples,
            bootstrap_seed=bootstrap_seed,
        )
        for mode in ARBITRATION_MODES
    }
    for mode, comparison in comparisons.items():
        comparison["promotable"] = mode not in DIAGNOSTIC_ONLY_MODES
        comparison["diagnostic_only"] = mode in DIAGNOSTIC_ONLY_MODES

    candidate_comparison = comparisons[PROMOTION_CANDIDATE_MODE]
    baseline_metrics = compute_mode_metrics(
        pairwise_rows[PROMOTION_CANDIDATE_MODE][0]
    )
    candidate_metrics = compute_mode_metrics(
        pairwise_rows[PROMOTION_CANDIDATE_MODE][1]
    )
    candidate_all_rows = [
        record
        for record in paired_records
        if _record_value(record, "mode") == PROMOTION_CANDIDATE_MODE
    ]
    policy_violation_count = sum(
        len(_hard_invariant_violations(record))
        for record in pairwise_rows[PROMOTION_CANDIDATE_MODE][1]
    )
    policy_versions = sorted(
        {
            str(_record_value(record, "policy_version"))
            for record in paired_records
            if _record_value(record, "policy_version")
        }
    )
    evaluation_engines = sorted(
        {_record_evaluation_engine(record) for record in paired_records}
    )
    promotion_gate = evaluate_promotion_gates(
        n_paired=candidate_comparison["n_log_loss_pairs"],
        mean_delta_log_loss=candidate_comparison["mean_delta_log_loss_1x2"],
        mean_delta_brier=candidate_comparison["mean_delta_brier_1x2"],
        paired_win_rate=candidate_comparison["paired_win_rate"],
        bootstrap_ci_upper=(
            candidate_comparison["log_loss_bootstrap_ci_95"]["upper"]
        ),
        candidate_ece=candidate_metrics["calibration_1x2"]["ece"],
        baseline_ece=baseline_metrics["calibration_1x2"]["ece"],
        source_influenced_by_tier=(
            candidate_metrics["source_influenced_by_tier"]
        ),
        policy_violation_count=policy_violation_count,
        mean_delta_log_loss_by_tier=(
            candidate_comparison["mean_delta_log_loss_by_tier"]
        ),
        required_tiers=required_tiers,
        policy_versions=policy_versions,
        evaluation_engines=evaluation_engines,
    )

    return {
        "report_contract_version": "source_arbitration_eval_v2",
        "policy_versions": policy_versions,
        "evaluation_engines": evaluation_engines,
        "modes": list(ARBITRATION_MODES),
        "baseline_mode": BASELINE_MODE,
        "promotion_candidate_mode": PROMOTION_CANDIDATE_MODE,
        "diagnostic_only_modes": sorted(DIAGNOSTIC_ONLY_MODES),
        "match_universe": universe,
        "metrics_by_mode": metrics_by_mode,
        "metrics_by_tier": _metric_breakdown(
            paired_records, key_fn=_record_tier
        ),
        "metrics_by_competition": _metric_breakdown(
            paired_records, key_fn=_record_competition
        ),
        "operational_breakdown": _operational_breakdown(
            candidate_all_rows
        ),
        "pairwise_sample_by_mode": {
            mode: {
                "baseline": len(pairwise_rows[mode][0]),
                "candidate": len(pairwise_rows[mode][1]),
            }
            for mode in ARBITRATION_MODES
        },
        "paired_comparisons_vs_legacy": comparisons,
        "delta_vs_legacy": comparisons,
        "promotion_gate": promotion_gate,
        "production_write": False,
    }


def _outcome_mapping(outcome: Any) -> dict[str, Any]:
    if outcome is None:
        return {}
    if isinstance(outcome, Mapping):
        return dict(outcome)
    return {
        "home_score": _record_value(outcome, "home_score"),
        "away_score": _record_value(outcome, "away_score"),
        "status": _record_value(outcome, "status"),
    }


def snapshot_to_record(snapshot: Any, outcome: Any = None) -> dict[str, Any]:
    """Convert one ORM snapshot plus a separate result into a pure record."""
    outcome_values = _outcome_mapping(outcome)
    return {
        "evaluation_group_id": snapshot.evaluation_group_id,
        "match_id": snapshot.match_id,
        "mode": snapshot.mode,
        "policy_version": snapshot.policy_version,
        "tier": snapshot.tier,
        "snapshot_at": snapshot.snapshot_at,
        "kickoff_at": snapshot.kickoff_at,
        "canonical_input_json": _json_copy(snapshot.canonical_input_json),
        "source_provenance_json": _json_copy(snapshot.source_provenance_json),
        "lambda_home": snapshot.lambda_home,
        "lambda_away": snapshot.lambda_away,
        "probabilities_json": _json_copy(snapshot.probabilities_json),
        "validity_label": snapshot.validity_label,
        "excluded_from_metrics": bool(snapshot.excluded_from_metrics),
        "exclusion_reason": snapshot.exclusion_reason,
        "invariant_violations_json": _json_copy(
            snapshot.invariant_violations_json or []
        ),
        "home_score": outcome_values.get(
            "home_score", outcome_values.get("home_goals")
        ),
        "away_score": outcome_values.get(
            "away_score", outcome_values.get("away_goals")
        ),
        "match_status": outcome_values.get("status"),
    }


def load_records_from_db(
    db: Any,
    *,
    evaluation_group_id: str | None = None,
    policy_version: str | None = None,
) -> list[dict[str, Any]]:
    """Read frozen snapshots and separately stored match outcomes."""
    from backend.models.database import Match, SourceArbitrationEvalSnapshot

    query = db.query(SourceArbitrationEvalSnapshot, Match).outerjoin(
        Match, SourceArbitrationEvalSnapshot.match_id == Match.id
    )
    if evaluation_group_id is not None:
        query = query.filter(
            SourceArbitrationEvalSnapshot.evaluation_group_id
            == evaluation_group_id
        )
    if policy_version is not None:
        query = query.filter(
            SourceArbitrationEvalSnapshot.policy_version == policy_version
        )
    query = query.order_by(
        SourceArbitrationEvalSnapshot.evaluation_group_id,
        SourceArbitrationEvalSnapshot.mode,
    )
    return [
        snapshot_to_record(snapshot, match)
        for snapshot, match in query.all()
    ]


# Backwards-friendly concise aliases for callers and ad-hoc notebooks.
persist_evaluation_group = persist_paired_snapshots
build_ablation_report = build_five_mode_report
