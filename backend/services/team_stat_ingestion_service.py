"""Provider adapters for append-only canonical team-stat snapshots.

Legacy writers continue to materialize ``TeamStats``.  These helpers are the
dual-write boundary: provider payloads are normalized once, linked to verified
canonical identities when possible, and persisted without inventing temporal
coverage.
"""
from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Any, Iterable

from backend.services.team_identity_service import (
    TeamIdentityService,
    VERIFIED_STATUSES,
    identity_team_names,
    normalize_team_name,
)
from backend.services.canonical_identity_resolver import resolve_canonical_id
from backend.services.team_stat_snapshot_service import persist_snapshot


SCHEMA_VERSION = "team_stats_canonical_v1"
SOFASCORE_ADAPTER_VERSION = "sofascore_team_stats_v2"
WHOSCORED_ADAPTER_VERSION = "whoscored_team_stats_v2"
GENERIC_XG_ADAPTER_VERSION = "generic_xg_v1"


class ProviderIdentityConflictError(ValueError):
    """A verified provider ID arrived with a name owned by another club."""

    code = "PROVIDER_IDENTITY_CONFLICT"

    def __init__(self, *, context: dict[str, Any]) -> None:
        self.context = context
        super().__init__(
            f"{self.code}: {context['provider']}:{context['provider_team_id']} "
            f"is not compatible with {context['provider_team_name']}"
        )


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _first_not_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _per_match(total: Any, matches: Any) -> float | None:
    numerator = _float(total)
    denominator = _float(matches)
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return numerator / denominator


def _rate(value: Any) -> float | None:
    number = _float(value)
    if number is None or number < 0 or number > 100:
        return None
    return number if number <= 1 else number / 100


def _metric(
    value: Any,
    unit: str,
    provider_field: str,
    *,
    sample_size: float | int | None = None,
    transform_version: str,
) -> dict[str, Any] | None:
    number = _float(value)
    if number is None:
        return None
    return {
        "value": number,
        "unit": unit,
        "provider_field": provider_field,
        "sample_size": sample_size,
        "transform_version": transform_version,
        "validation_status": "VALID",
    }


def _positive_metric(
    value: Any,
    unit: str,
    provider_field: str,
    *,
    sample_size: float | int | None = None,
    transform_version: str,
) -> dict[str, Any] | None:
    """Treat non-positive generic xG as an upstream missing-data sentinel."""
    number = _float(value)
    if number is None or number <= 0:
        return None
    return _metric(
        number,
        unit,
        provider_field,
        sample_size=sample_size,
        transform_version=transform_version,
    )


def _compact_metrics(metrics: dict[str, dict[str, Any] | None]) -> dict[str, dict[str, Any]]:
    return {key: value for key, value in metrics.items() if value is not None}


def _canonical_team_id(
    db,
    *,
    provider: str,
    provider_team_id: str | int | None,
    provider_team_name: str,
    league_key: str | None,
    season_key: str | None,
    stage_key: str | None,
) -> int | None:
    """Resolve only verified IDs or a unique exact name/alias.

    Fuzzy candidates remain visible in the identity tables but are not allowed
    to become an arbitration input.
    """
    from backend.models.database import TeamProviderId

    if provider_team_id not in (None, ""):
        existing = (
            db.query(TeamProviderId)
            .filter(
                TeamProviderId.provider == provider,
                TeamProviderId.provider_team_id == str(provider_team_id),
                TeamProviderId.status.in_(VERIFIED_STATUSES),
            )
            .first()
        )
        if existing:
            canonical_id = resolve_canonical_id(db, int(existing.canonical_team_id))
            accepted_names = identity_team_names(db, canonical_id)
            incoming_name = normalize_team_name(provider_team_name)
            accepted_normalized = {
                normalize_team_name(name) for name in accepted_names if name
            }
            if not incoming_name or incoming_name not in accepted_normalized:
                raise ProviderIdentityConflictError(context={
                    "provider": provider,
                    "provider_team_id": str(provider_team_id),
                    "provider_team_name": provider_team_name,
                    "canonical_team_id": canonical_id,
                    "accepted_names": sorted(accepted_names),
                    "league_key": league_key,
                    "season_key": season_key,
                    "stage_key": stage_key,
                })
            return canonical_id

    identity = TeamIdentityService(db)
    candidates = identity.resolve_team_by_name(
        provider,
        provider_team_name,
        include_fuzzy=False,
    )
    exact_ids = {
        int(candidate.canonical_team_id)
        for candidate in candidates
        if candidate.confidence >= 0.999
    }
    if len(exact_ids) != 1:
        return None

    canonical_id = resolve_canonical_id(db, exact_ids.pop())
    if provider_team_id not in (None, ""):
        identity.link_provider_team_to_canonical(
            canonical_team_id=canonical_id,
            provider=provider,
            provider_team_id=provider_team_id,
            provider_team_name=provider_team_name,
            league_key=league_key,
            season_key=season_key,
            stage_id=stage_key,
            source="team_stat_snapshot_exact_name",
        )
    return canonical_id


def _quality(canonical_team_id: int | None, metrics: dict[str, Any]) -> tuple[str, float]:
    if canonical_team_id is None:
        return "IDENTITY_UNVERIFIED", 0.0
    return ("ELIGIBLE", min(1.0, len(metrics) / 12.0))


def persist_sofascore_snapshots(
    db,
    records: Iterable[dict[str, Any]],
    *,
    league: str,
    season: str,
    ingestion_run_id: str,
    scrape_job_id: int | None = None,
    available_at: datetime | None = None,
    coverage_end_at: datetime | None = None,
    stage_key: str = "",
) -> dict[str, Any]:
    available = available_at or datetime.utcnow()
    coverage = coverage_end_at if coverage_end_at is not None else available
    persisted = 0
    unmapped: list[str] = []
    snapshot_ids: list[int] = []

    for record in records:
        team_name = str(
            record.get("sofascore_team_name")
            or record.get("team_name")
            or ""
        ).strip()
        if not team_name:
            continue
        provider_team_id = record.get("sofascore_team_id")
        matches = _float(record.get("matches_played"))
        canonical_id = _canonical_team_id(
            db,
            provider="sofascore",
            provider_team_id=provider_team_id,
            provider_team_name=team_name,
            league_key=league,
            season_key=season,
            stage_key=stage_key,
        )

        transform = SOFASCORE_ADAPTER_VERSION
        metrics = _compact_metrics(
            {
                "goals_for_pm": _metric(
                    record.get("avg_goals_for"), "per_match", "avg_goals_for",
                    sample_size=matches, transform_version=transform,
                ),
                "goals_against_pm": _metric(
                    record.get("avg_goals_against"), "per_match", "avg_goals_against",
                    sample_size=matches, transform_version=transform,
                ),
                "xg_for_pm": _metric(
                    record.get("sc_xg_per_match"), "per_match", "sc_xg_per_match",
                    sample_size=matches, transform_version=transform,
                ),
                "xga_pm": _metric(
                    record.get("sc_xga_per_match"), "per_match", "sc_xga_per_match",
                    sample_size=matches, transform_version=transform,
                ),
                "shots_for_pm": _metric(
                    record.get("avg_shots"), "per_match", "avg_shots",
                    sample_size=matches, transform_version=transform,
                ),
                "shots_on_target_for_pm": _metric(
                    record.get("avg_shots_on_target"), "per_match", "avg_shots_on_target",
                    sample_size=matches, transform_version=transform,
                ),
                "shots_inside_box_pm": _metric(
                    _per_match(record.get("sc_shots_inside_box"), matches),
                    "per_match", "sc_shots_inside_box",
                    sample_size=matches, transform_version=transform,
                ),
                "big_chances_pm": _metric(
                    record.get("sc_big_chances_pm"), "per_match", "sc_big_chances_pm",
                    sample_size=matches, transform_version=transform,
                ),
                "possession_rate": _metric(
                    _rate(record.get("avg_possession")), "rate", "avg_possession",
                    sample_size=matches, transform_version=transform,
                ),
                "key_passes_pm": _metric(
                    record.get("key_passes_pm"), "per_match", "key_passes_pm",
                    sample_size=matches, transform_version=transform,
                ),
                "aerial_win_rate": _metric(
                    _rate(record.get("sc_aerial_duels_won_pct")), "rate",
                    "sc_aerial_duels_won_pct",
                    sample_size=matches, transform_version=transform,
                ),
                "tackle_won_pm": _metric(
                    record.get("tackles_pm"), "per_match", "tackles_pm",
                    sample_size=matches, transform_version=transform,
                ),
                "interception_pm": _metric(
                    record.get("interceptions_pm"), "per_match", "interceptions_pm",
                    sample_size=matches, transform_version=transform,
                ),
                "clearance_pm": _metric(
                    record.get("clearances_pm"), "per_match", "clearances_pm",
                    sample_size=matches, transform_version=transform,
                ),
                "foul_committed_pm": _metric(
                    record.get("fouls_pm"), "per_match", "fouls_pm",
                    sample_size=matches, transform_version=transform,
                ),
                "yellow_card_pm": _metric(
                    record.get("avg_yellow_cards"), "per_match", "avg_yellow_cards",
                    sample_size=matches, transform_version=transform,
                ),
                # Provider-specific trace metrics. The v2 resolver ignores keys not
                # registered as canonical decision metrics.
                "errors_leading_to_shot_total": _metric(
                    record.get("sc_errors_leading_to_shot"), "total",
                    "sc_errors_leading_to_shot",
                    sample_size=matches, transform_version=transform,
                ),
                "errors_leading_to_goal_total": _metric(
                    record.get("sc_errors_leading_to_goal"), "total",
                    "sc_errors_leading_to_goal",
                    sample_size=matches, transform_version=transform,
                ),
                "penalties_committed_total": _metric(
                    record.get("sc_penalties_committed"), "total",
                    "sc_penalties_committed",
                    sample_size=matches, transform_version=transform,
                ),
                "fast_break_goals_total": _metric(
                    record.get("sc_fast_break_goals"), "total", "sc_fast_break_goals",
                    sample_size=matches, transform_version=transform,
                ),
                "ball_recovery_pm": _metric(
                    record.get("sc_ball_recovery_pm"), "per_match", "sc_ball_recovery_pm",
                    sample_size=matches, transform_version=transform,
                ),
            }
        )
        quality_status, completeness = _quality(canonical_id, metrics)
        snapshot = persist_snapshot(
            db,
            ingestion_run_id=ingestion_run_id,
            scrape_job_id=scrape_job_id,
            provider="sofascore",
            source="sofascore_team_statistics_overall",
            canonical_team_id=canonical_id,
            provider_team_id=provider_team_id,
            provider_team_name=team_name,
            competition_key=league,
            competition_name=league,
            season_key=season,
            stage_key=stage_key,
            scope="overall",
            available_at=available,
            # The response was observed at ``available`` and cannot contain an
            # event after that instant. Historical replays still reject it when
            # the scrape happened at/after kickoff.
            coverage_end_at=coverage,
            scraped_at=available,
            sample_size=matches,
            field_completeness=completeness,
            quality_score=completeness if canonical_id is not None else 0.0,
            quality_status=quality_status,
            raw_payload=dict(record),
            metrics=metrics,
            adapter_version=SOFASCORE_ADAPTER_VERSION,
            schema_version=SCHEMA_VERSION,
            transform_version=SOFASCORE_ADAPTER_VERSION,
            commit=False,
        )
        snapshot_ids.append(int(snapshot.id))
        persisted += 1
        if canonical_id is None:
            unmapped.append(team_name)

    return {
        "persisted": persisted,
        "snapshot_ids": snapshot_ids,
        "unmapped": sorted(set(unmapped)),
    }


def persist_sofascore_match_xg_snapshots(
    db,
    *,
    league: str,
    season: str,
    team_stats_league: str | None = None,
    ingestion_run_id: str,
    scrape_job_id: int | None = None,
    available_at: datetime | None = None,
    coverage_end_at: datetime | None = None,
) -> dict[str, Any]:
    """Persist SofaScore xG derived from finished match-statistics.

    SofaScore's season ``/statistics/overall`` endpoint may expose team xG
    (``expectedGoals``), but xGA and venue/PIT-safe values still come from the
    event ``/statistics`` endpoint. The match-statistics aggregator therefore
    materializes a second, append-only snapshot containing only source-owned
    xG/xGA. This deliberately does not read another provider's xG or average
    provider values.
    """
    from backend.models.database import Match, MatchStatistics, TeamStats

    stats_league = team_stats_league or league
    rows = (
        db.query(TeamStats)
        .filter(
            TeamStats.league == stats_league,
            TeamStats.season == season,
            TeamStats.sc_xg_per_match.isnot(None),
            TeamStats.sc_xga_per_match.isnot(None),
        )
        .all()
    )
    if not rows:
        return {"persisted": 0, "snapshot_ids": [], "unmapped": []}

    latest_match = (
        db.query(Match.match_date)
        .join(MatchStatistics, Match.id == MatchStatistics.match_id)
        .filter(
            Match.league == league,
            Match.status == "finished",
            MatchStatistics.home_xg.isnot(None),
            MatchStatistics.away_xg.isnot(None),
            Match.match_date.isnot(None),
        )
        .order_by(Match.match_date.desc())
        .first()
    )
    inferred_coverage = latest_match[0] if latest_match else None
    records = [
        {
            "sofascore_team_id": row.sofascore_team_id,
            "sofascore_team_name": row.team_name,
            "matches_played": row.matches_played,
            "sc_xg_per_match": row.sc_xg_per_match,
            "sc_xga_per_match": row.sc_xga_per_match,
        }
        for row in rows
    ]
    return persist_sofascore_snapshots(
        db,
        records,
        league=league,
        season=season,
        ingestion_run_id=ingestion_run_id,
        scrape_job_id=scrape_job_id,
        available_at=available_at,
        coverage_end_at=coverage_end_at or inferred_coverage,
    )


def persist_whoscored_snapshots(
    db,
    records: Iterable[dict[str, Any]],
    *,
    competition: str,
    season: str,
    stage_key: str,
    ingestion_run_id: str,
    scrape_job_id: int | None = None,
    available_at: datetime | None = None,
) -> dict[str, Any]:
    available = available_at or datetime.utcnow()
    persisted = 0
    unmapped: list[str] = []
    snapshot_ids: list[int] = []

    for record in records:
        team_name = str(record.get("team_name") or record.get("teamName") or "").strip()
        if not team_name:
            continue
        provider_team_id = record.get("team_id") or record.get("teamId")
        scope = str(record.get("scope") or "overall").lower()
        sample = _float(
            _first_not_none(record.get("apps"), record.get("matches_played"))
        )
        valid_apps_raw = record.get("valid_apps_per_metric") or {}
        if isinstance(valid_apps_raw, str):
            try:
                valid_apps_raw = json.loads(valid_apps_raw)
            except (TypeError, ValueError):
                valid_apps_raw = {}
        valid_apps = valid_apps_raw if isinstance(valid_apps_raw, dict) else {}

        def metric_sample(*provider_fields: str) -> float | None:
            return _float(
                _first_not_none(
                    *(valid_apps.get(field) for field in provider_fields),
                    sample,
                )
            )

        shots_for_field = (
            "shots_pm" if record.get("shots_pm") is not None else "shots_for_pm"
        )
        shots_against_field = (
            "shots_conceded_pm"
            if record.get("shots_conceded_pm") is not None
            else "shots_against_pm"
        )
        shots_on_target_field = (
            "shots_on_target_pm"
            if record.get("shots_on_target_pm") is not None
            else "shots_on_target_for_pm"
        )
        canonical_id = _canonical_team_id(
            db,
            provider="whoscored",
            provider_team_id=provider_team_id,
            provider_team_name=team_name,
            league_key=competition,
            season_key=season,
            stage_key=stage_key,
        )
        transform = WHOSCORED_ADAPTER_VERSION
        metrics = _compact_metrics(
            {
                "xg_for_pm": _metric(
                    record.get("xg_pm", record.get("xg_for_pm")),
                    "per_match", "xg_pm",
                    sample_size=metric_sample("xg_pm", "xg_for_pm"),
                    transform_version=transform,
                ),
                "xga_pm": _metric(
                    record.get("xga_pm"), "per_match", "xga_pm",
                    sample_size=metric_sample("xga_pm"), transform_version=transform,
                ),
                "shots_for_pm": _metric(
                    record.get(shots_for_field), "per_match", shots_for_field,
                    sample_size=metric_sample(shots_for_field),
                    transform_version=transform,
                ),
                "shots_against_pm": _metric(
                    record.get(shots_against_field), "per_match", shots_against_field,
                    sample_size=metric_sample(shots_against_field),
                    transform_version=transform,
                ),
                "shots_on_target_for_pm": _metric(
                    record.get(shots_on_target_field), "per_match",
                    shots_on_target_field,
                    sample_size=metric_sample(shots_on_target_field),
                    transform_version=transform,
                ),
                "key_passes_pm": _metric(
                    record.get("key_passes_pm"), "per_match", "key_passes_pm",
                    sample_size=metric_sample("key_passes_pm"),
                    transform_version=transform,
                ),
                "box_shot_rate": _metric(
                    record.get("box_shot_rate"), "rate", "box_shot_rate",
                    sample_size=metric_sample("box_shot_rate"),
                    transform_version=transform,
                ),
                "long_ball_share": _metric(
                    _rate(record.get("long_ball_share")), "rate", "long_ball_share",
                    sample_size=metric_sample("long_ball_share"),
                    transform_version=transform,
                ),
                "aerial_win_rate": _metric(
                    _rate(record.get("aerial_win_rate")), "rate", "aerial_win_rate",
                    sample_size=metric_sample("aerial_win_rate"),
                    transform_version=transform,
                ),
                "defensive_pressure_score": _metric(
                    record.get("defensive_pressure_score"), "rate",
                    "defensive_pressure_score",
                    sample_size=metric_sample("defensive_pressure_score"),
                    transform_version=transform,
                ),
            }
        )
        quality_status, completeness = _quality(canonical_id, metrics)
        if sample is not None and sample < 2:
            quality_status = "INSUFFICIENT_SAMPLE"
        snapshot = persist_snapshot(
            db,
            ingestion_run_id=ingestion_run_id,
            scrape_job_id=scrape_job_id,
            provider="whoscored",
            source="whoscored_team_statistics",
            canonical_team_id=canonical_id,
            provider_team_id=provider_team_id,
            provider_team_name=team_name,
            competition_key=competition,
            competition_name=competition,
            season_key=season or "unknown",
            stage_key=str(stage_key or ""),
            scope=scope,
            available_at=available,
            coverage_end_at=available,
            scraped_at=available,
            sample_size=sample,
            field_completeness=completeness,
            quality_score=completeness if canonical_id is not None else 0.0,
            quality_status=quality_status,
            raw_payload=dict(record),
            metrics=metrics,
            adapter_version=WHOSCORED_ADAPTER_VERSION,
            schema_version=SCHEMA_VERSION,
            transform_version=WHOSCORED_ADAPTER_VERSION,
            commit=False,
        )
        snapshot_ids.append(int(snapshot.id))
        persisted += 1
        if canonical_id is None:
            unmapped.append(team_name)

    return {
        "persisted": persisted,
        "snapshot_ids": snapshot_ids,
        "unmapped": sorted(set(unmapped)),
    }


def persist_generic_xg_snapshots(
    db,
    records: Iterable[dict[str, Any]],
    *,
    provider: str,
    league: str,
    season: str,
    ingestion_run_id: str,
    available_at: datetime | None = None,
) -> dict[str, Any]:
    available = available_at or datetime.utcnow()
    persisted = 0
    unmapped: list[str] = []
    rejected_nonpositive = 0

    for record in records:
        team_name = str(record.get("team_name") or "").strip()
        if not team_name:
            continue
        matches = _float(record.get("matches_played"))
        canonical_id = _canonical_team_id(
            db,
            provider=provider,
            provider_team_id=record.get(f"{provider}_team_id"),
            provider_team_name=team_name,
            league_key=league,
            season_key=season,
            stage_key="",
        )
        transform = GENERIC_XG_ADAPTER_VERSION
        home_sample = _float(
            _first_not_none(
                record.get("_home_matches_played"),
                record.get("home_matches_played"),
            )
        )
        away_sample = _float(
            _first_not_none(
                record.get("_away_matches_played"),
                record.get("away_matches_played"),
            )
        )
        recent_sample = (
            min(matches, 5.0) if matches is not None else None
        )
        scope_samples = {
            "overall": matches,
            "home": home_sample,
            "away": away_sample,
            "recent": _first_not_none(
                _float(record.get("_recent_matches_played")),
                recent_sample,
            ),
            "home_recent": _first_not_none(
                _float(record.get("_home_recent_matches_played")),
                min(home_sample, 5.0) if home_sample is not None else None,
            ),
            "away_recent": _first_not_none(
                _float(record.get("_away_recent_matches_played")),
                min(away_sample, 5.0) if away_sample is not None else None,
            ),
        }
        mapping = {
            "xg_per_match": ("xg_for_pm", "overall"),
            "xga_per_match": ("xga_pm", "overall"),
            "xg_home_pm": ("xg_for_pm", "home"),
            "xga_home_pm": ("xga_pm", "home"),
            "xg_away_pm": ("xg_for_pm", "away"),
            "xga_away_pm": ("xga_pm", "away"),
            "xg_last5": ("xg_for_pm", "recent"),
            "xga_last5": ("xga_pm", "recent"),
            "xg_home_last5": ("xg_for_pm", "home_recent"),
            "xga_home_last5": ("xga_pm", "home_recent"),
            "xg_away_last5": ("xg_for_pm", "away_recent"),
            "xga_away_last5": ("xga_pm", "away_recent"),
        }
        by_scope: dict[str, dict[str, Any]] = {}
        for provider_field, (metric_key, scope) in mapping.items():
            raw_value = record.get(provider_field)
            envelope = _positive_metric(
                raw_value,
                "per_match",
                provider_field,
                sample_size=scope_samples[scope],
                transform_version=transform,
            )
            if _float(raw_value) is not None and _float(raw_value) <= 0:
                rejected_nonpositive += 1
            if envelope is not None:
                by_scope.setdefault(scope, {})[metric_key] = envelope

        for scope, metrics in by_scope.items():
            quality_status, completeness = _quality(canonical_id, metrics)
            persist_snapshot(
                db,
                ingestion_run_id=ingestion_run_id,
                provider=provider,
                source=f"{provider}_team_xg",
                canonical_team_id=canonical_id,
                provider_team_id=record.get(f"{provider}_team_id"),
                provider_team_name=team_name,
                competition_key=league,
                competition_name=league,
                season_key=season,
                stage_key="",
                scope=scope,
                available_at=available,
                coverage_end_at=available,
                scraped_at=available,
                sample_size=scope_samples[scope],
                field_completeness=completeness,
                quality_score=completeness if canonical_id is not None else 0.0,
                quality_status=quality_status,
                raw_payload=dict(record),
                metrics=metrics,
                adapter_version=GENERIC_XG_ADAPTER_VERSION,
                schema_version=SCHEMA_VERSION,
                transform_version=GENERIC_XG_ADAPTER_VERSION,
                commit=False,
            )
            persisted += 1
        if canonical_id is None:
            unmapped.append(team_name)

    return {
        "persisted": persisted,
        "unmapped": sorted(set(unmapped)),
        "rejected_nonpositive_fields": rejected_nonpositive,
    }
