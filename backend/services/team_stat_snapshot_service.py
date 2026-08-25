"""Immutable team-stat snapshot persistence and point-in-time lookup helpers."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from backend.models.database import (
    SourceArbitrationEvalSnapshot,
    TeamProviderId,
    TeamStatSnapshot,
    TeamStatValue,
)
from backend.services.canonical_identity_resolver import equivalent_canonical_ids
from backend.services.team_identity_service import VERIFIED_STATUSES


class SnapshotConflictError(ValueError):
    """Raised when an immutable idempotency key is reused with different data."""


@dataclass(frozen=True)
class MetricValue:
    value: float
    unit: str | None = None
    provider_field: str | None = None
    sample_size: float | None = None
    transform_version: str | None = None
    validation_status: str = "VALID"


def _jsonable(value: Any) -> Any:
    if is_dataclass(value):
        return _jsonable(asdict(value))
    if isinstance(value, Mapping):
        return {
            str(key): _jsonable(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if hasattr(value, "to_dict"):
        return _jsonable(value.to_dict())
    raise TypeError(f"value is not JSON serializable: {type(value).__name__}")


def _canonical_json(value: Any) -> str:
    return json.dumps(
        _jsonable(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _require_text(name: str, value: str | None, *, allow_empty: bool = False) -> str:
    text = ("" if value is None else str(value)).strip()
    if not text and not allow_empty:
        raise ValueError(f"{name} must not be empty")
    return text


def _finite_number(name: str, value: Any, *, allow_none: bool = False) -> float | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric, not boolean")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def infer_metric_unit(metric_key: str) -> str:
    if metric_key.endswith("_pm"):
        return "per_match"
    if metric_key.endswith("_rate") or metric_key.endswith("_pct"):
        return "rate"
    if metric_key.endswith("_total"):
        return "total"
    return "value"


def _coerce_metric(metric_key: str, raw: Any) -> MetricValue | None:
    if raw is None:
        return None
    if isinstance(raw, MetricValue):
        item = raw
    elif isinstance(raw, Mapping):
        if raw.get("value") is None:
            return None
        item = MetricValue(
            value=raw["value"],
            unit=raw.get("unit"),
            provider_field=raw.get("provider_field"),
            sample_size=raw.get("sample_size", raw.get("metric_sample_size")),
            transform_version=raw.get("transform_version"),
            validation_status=raw.get("validation_status") or "VALID",
        )
    elif isinstance(raw, (int, float, Decimal)) and not isinstance(raw, bool):
        item = MetricValue(value=float(raw))
    else:
        raise ValueError(
            f"metric {metric_key!r} must be numeric, MetricValue, mapping, or None"
        )

    value = _finite_number(f"metrics[{metric_key}].value", item.value)
    sample_size = _finite_number(
        f"metrics[{metric_key}].sample_size",
        item.sample_size,
        allow_none=True,
    )
    if sample_size is not None and sample_size < 0:
        raise ValueError(f"metrics[{metric_key}].sample_size must be >= 0")
    unit = _require_text(
        f"metrics[{metric_key}].unit",
        item.unit or infer_metric_unit(metric_key),
    )
    if unit == "rate" and not 0 <= value <= 1:
        raise ValueError(f"rate metric {metric_key!r} must be in the range 0..1")
    return MetricValue(
        value=value,
        unit=unit,
        provider_field=str(item.provider_field) if item.provider_field else None,
        sample_size=sample_size,
        transform_version=(
            str(item.transform_version) if item.transform_version else None
        ),
        validation_status=_require_text(
            f"metrics[{metric_key}].validation_status",
            item.validation_status,
        ),
    )


def normalize_metrics(
    metrics: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> list[tuple[str, MetricValue]]:
    if isinstance(metrics, Mapping):
        pairs: Iterable[tuple[str, Any]] = metrics.items()
    else:
        normalized_pairs: list[tuple[str, Any]] = []
        for item in metrics:
            if not isinstance(item, Mapping):
                raise ValueError("metric sequence items must be mappings")
            metric_key = item.get("metric_key") or item.get("key")
            if not metric_key:
                raise ValueError("metric sequence item is missing metric_key")
            normalized_pairs.append((str(metric_key), item))
        pairs = normalized_pairs

    out: list[tuple[str, MetricValue]] = []
    seen: set[str] = set()
    for raw_key, raw_value in pairs:
        key = _require_text("metric_key", str(raw_key))
        if key in seen:
            raise ValueError(f"duplicate metric_key: {key}")
        seen.add(key)
        value = _coerce_metric(key, raw_value)
        if value is not None:
            out.append((key, value))
    return sorted(out, key=lambda pair: pair[0])


def _metric_content(metrics: list[tuple[str, MetricValue]]) -> list[dict[str, Any]]:
    return [
        {
            "metric_key": key,
            "value": item.value,
            "unit": item.unit,
            "provider_field": item.provider_field,
            "metric_sample_size": item.sample_size,
            "transform_version": item.transform_version,
            "validation_status": item.validation_status,
        }
        for key, item in metrics
    ]


def persist_snapshot(
    db: Session,
    *,
    ingestion_run_id: str,
    provider: str,
    source: str,
    canonical_team_id: int | None,
    provider_team_id: str | int | None,
    provider_team_name: str,
    competition_key: str,
    season_key: str,
    stage_key: str | int | None,
    scope: str,
    available_at: datetime,
    coverage_end_at: datetime | None,
    sample_size: float | int | None,
    metrics: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    raw_payload: Any,
    quality_status: str,
    adapter_version: str,
    schema_version: str,
    scraped_at: datetime | None = None,
    scrape_job_id: int | None = None,
    competition_name: str | None = None,
    is_national_team: bool = False,
    field_completeness: float | None = None,
    quality_score: float | None = None,
    transform_version: str | None = None,
    backfill_status: str | None = None,
    legacy_team_stats_id: int | None = None,
    payload_hash: str | None = None,
    snapshot_key: str | None = None,
    commit: bool = True,
) -> TeamStatSnapshot:
    """Append a snapshot, or return the existing row for an identical retry.

    ``coverage_end_at`` is intentionally nullable. A null value means coverage is
    unknown and PIT lookups with a kickoff cutoff will reject the snapshot.
    """

    ingestion_run_id = _require_text("ingestion_run_id", ingestion_run_id)
    provider = _require_text("provider", provider).lower()
    source = _require_text("source", source)
    provider_team_name = _require_text("provider_team_name", provider_team_name)
    competition_key = _require_text("competition_key", competition_key)
    season_key = _require_text("season_key", season_key)
    stage_key = _require_text(
        "stage_key",
        "" if stage_key is None else str(stage_key),
        allow_empty=True,
    )
    scope = _require_text("scope", scope).lower()
    quality_status = _require_text("quality_status", quality_status)
    adapter_version = _require_text("adapter_version", adapter_version)
    schema_version = _require_text("schema_version", schema_version)
    if not isinstance(available_at, datetime):
        raise ValueError("available_at must be a datetime")
    scraped_at = scraped_at or datetime.utcnow()
    if not isinstance(scraped_at, datetime):
        raise ValueError("scraped_at must be a datetime")
    if coverage_end_at is not None and not isinstance(coverage_end_at, datetime):
        raise ValueError("coverage_end_at must be a datetime or None")
    if coverage_end_at is not None and coverage_end_at > available_at:
        raise ValueError("coverage_end_at must not be later than available_at")
    if available_at > scraped_at:
        raise ValueError("available_at must not be later than scraped_at")

    normalized_sample = _finite_number("sample_size", sample_size, allow_none=True)
    if normalized_sample is not None and normalized_sample < 0:
        raise ValueError("sample_size must be >= 0")
    normalized_completeness = _finite_number(
        "field_completeness",
        field_completeness,
        allow_none=True,
    )
    normalized_quality = _finite_number(
        "quality_score",
        quality_score,
        allow_none=True,
    )
    for name, value in (
        ("field_completeness", normalized_completeness),
        ("quality_score", normalized_quality),
    ):
        if value is not None and not 0 <= value <= 1:
            raise ValueError(f"{name} must be in the range 0..1")

    normalized_metrics = normalize_metrics(metrics)
    normalized_payload = _jsonable(raw_payload)
    computed_payload_hash = _sha256(normalized_payload)
    if payload_hash is not None:
        payload_hash = _require_text("payload_hash", payload_hash).lower()
        if len(payload_hash) != 64:
            raise ValueError("payload_hash must be a 64-character SHA-256 hex digest")
        try:
            int(payload_hash, 16)
        except ValueError as exc:
            raise ValueError("payload_hash must be a SHA-256 hex digest") from exc
        if payload_hash != computed_payload_hash:
            raise ValueError("payload_hash does not match raw_payload")
    else:
        payload_hash = computed_payload_hash

    immutable_content = {
        "ingestion_run_id": ingestion_run_id,
        "provider": provider,
        "source": source,
        "canonical_team_id": canonical_team_id,
        "provider_team_id": (
            str(provider_team_id) if provider_team_id not in (None, "") else None
        ),
        "provider_team_name": provider_team_name,
        "competition_key": competition_key,
        "competition_name": competition_name,
        "season_key": season_key,
        "stage_key": stage_key,
        "scope": scope,
        "is_national_team": bool(is_national_team),
        "coverage_end_at": coverage_end_at,
        "sample_size": normalized_sample,
        "field_completeness": normalized_completeness,
        "quality_score": normalized_quality,
        "quality_status": quality_status,
        "payload_hash": payload_hash,
        "adapter_version": adapter_version,
        "schema_version": schema_version,
        "transform_version": transform_version,
        "backfill_status": backfill_status,
        "legacy_team_stats_id": legacy_team_stats_id,
        "metrics": _metric_content(normalized_metrics),
    }
    content_hash = _sha256(immutable_content)
    stable_team_identity = (
        f"provider:{immutable_content['provider_team_id']}"
        if immutable_content["provider_team_id"] is not None
        else f"canonical:{canonical_team_id}"
        if canonical_team_id is not None
        else f"name:{provider_team_name.casefold()}"
    )
    computed_snapshot_key = _sha256(
        {
            "ingestion_run_id": ingestion_run_id,
            "provider": provider,
            "source": source,
            "team_identity": stable_team_identity,
            "competition_key": competition_key,
            "season_key": season_key,
            "stage_key": stage_key,
            "scope": scope,
        }
    )
    snapshot_key = snapshot_key or computed_snapshot_key
    snapshot_key = _require_text("snapshot_key", snapshot_key).lower()
    if len(snapshot_key) != 64:
        raise ValueError("snapshot_key must be a 64-character SHA-256 hex digest")
    try:
        int(snapshot_key, 16)
    except ValueError as exc:
        raise ValueError("snapshot_key must be a SHA-256 hex digest") from exc

    existing = (
        db.query(TeamStatSnapshot)
        .filter(TeamStatSnapshot.snapshot_key == snapshot_key)
        .first()
    )
    if existing is not None:
        if existing.content_hash != content_hash:
            raise SnapshotConflictError(
                f"snapshot_key {snapshot_key} already exists with different content"
            )
        return existing

    snapshot = TeamStatSnapshot(
        snapshot_key=snapshot_key,
        content_hash=content_hash,
        metric_count=len(normalized_metrics),
        ingestion_run_id=ingestion_run_id,
        scrape_job_id=scrape_job_id,
        provider=provider,
        source=source,
        canonical_team_id=canonical_team_id,
        provider_team_id=immutable_content["provider_team_id"],
        provider_team_name=provider_team_name,
        competition_key=competition_key,
        competition_name=competition_name,
        season_key=season_key,
        stage_key=stage_key,
        scope=scope,
        is_national_team=bool(is_national_team),
        available_at=available_at,
        coverage_end_at=coverage_end_at,
        scraped_at=scraped_at,
        sample_size=normalized_sample,
        field_completeness=normalized_completeness,
        quality_score=normalized_quality,
        quality_status=quality_status,
        payload_hash=payload_hash,
        raw_json=normalized_payload,
        adapter_version=adapter_version,
        schema_version=schema_version,
        transform_version=transform_version,
        backfill_status=backfill_status,
        legacy_team_stats_id=legacy_team_stats_id,
    )
    snapshot.values = [
        TeamStatValue(
            metric_key=key,
            value=item.value,
            unit=item.unit,
            provider_field=item.provider_field,
            metric_sample_size=item.sample_size,
            transform_version=item.transform_version,
            validation_status=item.validation_status,
        )
        for key, item in normalized_metrics
    ]
    db.add(snapshot)
    try:
        if commit:
            db.commit()
        else:
            db.flush()
        db.refresh(snapshot)
        return snapshot
    except IntegrityError:
        # A shared batch transaction must remain all-or-nothing.  Let its
        # caller roll back the entire batch instead of silently discarding
        # earlier flushed rows while continuing with misleading counts.
        if not commit:
            raise
        db.rollback()
        concurrent = (
            db.query(TeamStatSnapshot)
            .filter(TeamStatSnapshot.snapshot_key == snapshot_key)
            .first()
        )
        if concurrent is not None and concurrent.content_hash == content_hash:
            return concurrent
        raise


def query_snapshots(
    db: Session,
    *,
    canonical_team_id: int | None = None,
    provider: str | None = None,
    providers: Iterable[str] | None = None,
    provider_team_id: str | int | None = None,
    provider_team_name: str | None = None,
    competition_key: str | None = None,
    season_key: str | None = None,
    stage_key: str | int | None = None,
    scope: str | None = None,
    decision_at: datetime | None = None,
    kickoff_at: datetime | None = None,
    quality_statuses: Iterable[str] | None = None,
    include_legacy: bool = True,
    limit: int | None = None,
) -> list[TeamStatSnapshot]:
    """Return exact-identity snapshots ordered newest first.

    Supplying ``kickoff_at`` enables the hard PIT coverage guard:
    ``coverage_end_at`` must be known and strictly earlier than kickoff.
    """

    query = db.query(TeamStatSnapshot)
    if canonical_team_id is not None:
        equivalent_ids = equivalent_canonical_ids(db, canonical_team_id)
        current_mapping = aliased(TeamProviderId)
        query = query.outerjoin(
            current_mapping,
            and_(
                current_mapping.provider == TeamStatSnapshot.provider,
                current_mapping.provider_team_id
                == TeamStatSnapshot.provider_team_id,
                current_mapping.status.in_(VERIFIED_STATUSES),
            ),
        ).filter(or_(
            current_mapping.canonical_team_id.in_(equivalent_ids),
            and_(
                current_mapping.id.is_(None),
                TeamStatSnapshot.canonical_team_id.in_(equivalent_ids),
            ),
        ))
    if provider is not None:
        query = query.filter(TeamStatSnapshot.provider == provider.lower())
    if providers is not None:
        normalized_providers = [str(item).lower() for item in providers]
        query = query.filter(TeamStatSnapshot.provider.in_(normalized_providers))
    if provider_team_id is not None:
        query = query.filter(TeamStatSnapshot.provider_team_id == str(provider_team_id))
    if provider_team_name is not None:
        query = query.filter(TeamStatSnapshot.provider_team_name == provider_team_name)
    if competition_key is not None:
        query = query.filter(TeamStatSnapshot.competition_key == competition_key)
    if season_key is not None:
        query = query.filter(TeamStatSnapshot.season_key == season_key)
    if stage_key is not None:
        query = query.filter(TeamStatSnapshot.stage_key == str(stage_key))
    if scope is not None:
        query = query.filter(TeamStatSnapshot.scope == scope.lower())
    if decision_at is not None:
        query = query.filter(
            TeamStatSnapshot.available_at <= decision_at,
            TeamStatSnapshot.scraped_at <= decision_at,
        )
    if kickoff_at is not None:
        query = query.filter(
            TeamStatSnapshot.coverage_end_at.isnot(None),
            TeamStatSnapshot.coverage_end_at < kickoff_at,
            TeamStatSnapshot.available_at < kickoff_at,
            TeamStatSnapshot.scraped_at < kickoff_at,
        )
    if quality_statuses is not None:
        query = query.filter(
            TeamStatSnapshot.quality_status.in_([str(item) for item in quality_statuses])
        )
    if not include_legacy:
        query = query.filter(
            or_(
                TeamStatSnapshot.backfill_status.is_(None),
                ~TeamStatSnapshot.backfill_status.like("LEGACY%"),
            )
        )
    query = query.order_by(
        TeamStatSnapshot.available_at.desc(),
        TeamStatSnapshot.scraped_at.desc(),
        TeamStatSnapshot.id.desc(),
    )
    if limit is not None:
        query = query.limit(max(0, int(limit)))
    return query.all()


def latest_snapshot(db: Session, **filters: Any) -> TeamStatSnapshot | None:
    rows = query_snapshots(db, **filters, limit=1)
    return rows[0] if rows else None


def persist_evaluation_snapshot(
    db: Session,
    *,
    evaluation_group_id: str,
    match_id: int,
    mode: str,
    policy_version: str,
    tier: str | None,
    snapshot_at: datetime,
    kickoff_at: datetime | None,
    canonical_input: Mapping[str, Any],
    source_provenance: Mapping[str, Any],
    lambda_home: float | None,
    lambda_away: float | None,
    probabilities: Mapping[str, Any],
    validity_label: str,
    excluded_from_metrics: bool = False,
    exclusion_reason: str | None = None,
    invariant_violations: Sequence[str] | None = None,
    commit: bool = True,
) -> SourceArbitrationEvalSnapshot:
    """Persist one immutable paired-evaluation member idempotently."""

    payload = {
        "evaluation_group_id": _require_text(
            "evaluation_group_id",
            evaluation_group_id,
        ),
        "match_id": int(match_id),
        "mode": _require_text("mode", mode),
        "policy_version": _require_text("policy_version", policy_version),
        "tier": tier,
        "snapshot_at": snapshot_at,
        "kickoff_at": kickoff_at,
        "canonical_input": _jsonable(canonical_input),
        "source_provenance": _jsonable(source_provenance),
        "lambda_home": _finite_number(
            "lambda_home",
            lambda_home,
            allow_none=True,
        ),
        "lambda_away": _finite_number(
            "lambda_away",
            lambda_away,
            allow_none=True,
        ),
        "probabilities": _jsonable(probabilities),
        "validity_label": _require_text("validity_label", validity_label),
        "excluded_from_metrics": bool(excluded_from_metrics),
        "exclusion_reason": exclusion_reason,
        "invariant_violations": _jsonable(list(invariant_violations or [])),
    }
    existing = (
        db.query(SourceArbitrationEvalSnapshot)
        .filter(
            SourceArbitrationEvalSnapshot.evaluation_group_id
            == payload["evaluation_group_id"],
            SourceArbitrationEvalSnapshot.mode == payload["mode"],
        )
        .first()
    )
    if existing is not None:
        existing_payload = {
            "evaluation_group_id": existing.evaluation_group_id,
            "match_id": existing.match_id,
            "mode": existing.mode,
            "policy_version": existing.policy_version,
            "tier": existing.tier,
            "snapshot_at": existing.snapshot_at,
            "kickoff_at": existing.kickoff_at,
            "canonical_input": existing.canonical_input_json,
            "source_provenance": existing.source_provenance_json,
            "lambda_home": existing.lambda_home,
            "lambda_away": existing.lambda_away,
            "probabilities": existing.probabilities_json,
            "validity_label": existing.validity_label,
            "excluded_from_metrics": existing.excluded_from_metrics,
            "exclusion_reason": existing.exclusion_reason,
            "invariant_violations": existing.invariant_violations_json or [],
        }
        if _sha256(existing_payload) != _sha256(payload):
            raise SnapshotConflictError(
                "evaluation_group_id/mode already exists with different content"
            )
        return existing

    row = SourceArbitrationEvalSnapshot(
        evaluation_group_id=payload["evaluation_group_id"],
        match_id=payload["match_id"],
        mode=payload["mode"],
        policy_version=payload["policy_version"],
        tier=tier,
        snapshot_at=snapshot_at,
        kickoff_at=kickoff_at,
        canonical_input_json=payload["canonical_input"],
        source_provenance_json=payload["source_provenance"],
        lambda_home=payload["lambda_home"],
        lambda_away=payload["lambda_away"],
        probabilities_json=payload["probabilities"],
        validity_label=payload["validity_label"],
        excluded_from_metrics=payload["excluded_from_metrics"],
        exclusion_reason=exclusion_reason,
        invariant_violations_json=payload["invariant_violations"],
    )
    db.add(row)
    if commit:
        db.commit()
    else:
        db.flush()
    db.refresh(row)
    return row


def snapshot_to_dict(snapshot: TeamStatSnapshot) -> dict[str, Any]:
    return {
        "id": snapshot.id,
        "snapshot_key": snapshot.snapshot_key,
        "ingestion_run_id": snapshot.ingestion_run_id,
        "provider": snapshot.provider,
        "source": snapshot.source,
        "canonical_team_id": snapshot.canonical_team_id,
        "provider_team_id": snapshot.provider_team_id,
        "provider_team_name": snapshot.provider_team_name,
        "competition_key": snapshot.competition_key,
        "season_key": snapshot.season_key,
        "stage_key": snapshot.stage_key,
        "scope": snapshot.scope,
        "available_at": snapshot.available_at,
        "coverage_end_at": snapshot.coverage_end_at,
        "scraped_at": snapshot.scraped_at,
        "sample_size": snapshot.sample_size,
        "field_completeness": snapshot.field_completeness,
        "quality_score": snapshot.quality_score,
        "quality_status": snapshot.quality_status,
        "payload_hash": snapshot.payload_hash,
        "adapter_version": snapshot.adapter_version,
        "schema_version": snapshot.schema_version,
        "backfill_status": snapshot.backfill_status,
        "metrics": {
            value.metric_key: {
                "value": value.value,
                "unit": value.unit,
                "provider_field": value.provider_field,
                "sample_size": value.metric_sample_size,
                "transform_version": value.transform_version,
                "validation_status": value.validation_status,
            }
            for value in snapshot.values
        },
    }
