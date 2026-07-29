"""Conservative backfill from mutable ``team_stats`` into immutable snapshots."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from backend.models.database import (
    TeamAliasCanonical,
    TeamCanonical,
    TeamProviderId,
    TeamStatSnapshot,
    TeamStats,
)
from backend.services.team_identity_service import (
    VERIFIED_STATUSES,
    normalize_team_name,
)
from backend.services.team_stat_snapshot_service import persist_snapshot

BACKFILL_VERSION = "legacy-team-stats-v1"
UNKNOWN_KEY = "LEGACY_UNKNOWN"
UNKNOWN_AVAILABLE_AT = datetime(1970, 1, 1)

IDENTITY_COLUMNS = {
    "id",
    "team_name",
    "fbref_team_id",
    "sofascore_team_id",
    "league",
    "league_id",
    "season",
    "updated_at",
}
STAT_COLUMNS = [
    column.name
    for column in TeamStats.__table__.columns
    if column.name not in IDENTITY_COLUMNS
]

LEGACY_METRICS = {
    "matches_played": "matches_played_total",
    "wins": "wins_total",
    "draws": "draws_total",
    "losses": "losses_total",
    "goals_for": "goals_for_total",
    "goals_against": "goals_against_total",
    "xg": "xg_for_total",
    "xga": "xga_total",
    "xg_per_match": "xg_for_pm",
    "xga_per_match": "xga_pm",
    "avg_goals_for": "goals_for_pm",
    "avg_goals_against": "goals_against_pm",
    "xg_last5": "xg_for_recent_pm",
    "xga_last5": "xga_recent_pm",
    "goals_for_last5": "goals_for_recent_pm",
    "goals_against_last5": "goals_against_recent_pm",
    "xg_home_pm": "xg_for_home_pm",
    "xga_home_pm": "xga_home_pm",
    "gf_home_pm": "goals_for_home_pm",
    "ga_home_pm": "goals_against_home_pm",
    "xg_away_pm": "xg_for_away_pm",
    "xga_away_pm": "xga_away_pm",
    "gf_away_pm": "goals_for_away_pm",
    "ga_away_pm": "goals_against_away_pm",
    "xg_home_last5": "xg_for_home_recent_pm",
    "xga_home_last5": "xga_home_recent_pm",
    "xg_away_last5": "xg_for_away_recent_pm",
    "xga_away_last5": "xga_away_recent_pm",
    "var_goals_home": "goals_home_variance",
    "var_goals_away": "goals_away_variance",
    "var_goals_overall": "goals_variance",
    "ppda": "ppda",
}

SOFASCORE_METRICS = {
    "avg_possession": "possession_rate",
    "avg_shots": "shots_for_pm",
    "avg_shots_on_target": "shots_on_target_for_pm",
    "avg_corners": "corners_pm",
    "avg_yellow_cards": "yellow_card_pm",
    "avg_red_cards": "red_card_pm",
    "sc_avg_rating": "average_rating",
    "sc_assists_pm": "assists_pm",
    "big_chances_created_pm": "big_chances_created_pm",
    "big_chances_missed_pm": "big_chances_missed_pm",
    "dribbles_pm": "dribbles_pm",
    "clean_sheets": "clean_sheets_total",
    "clean_sheet_pct": "clean_sheet_rate",
    "sc_big_chances_pm": "big_chances_pm",
    "sc_shots_off_target_pm": "shots_off_target_pm",
    "sc_blocked_shots_pm": "blocked_shots_pm",
    "sc_free_kicks_pm": "free_kicks_pm",
    "sc_hit_woodwork": "hit_woodwork_total",
    "sc_fast_breaks": "fast_breaks_total",
    "sc_fast_break_goals": "fast_break_goals_total",
    "sc_penalty_goals": "penalty_goals_total",
    "sc_penalties_taken": "penalties_taken_total",
    "sc_free_kick_goals": "free_kick_goals_total",
    "sc_free_kick_shots": "free_kick_shots_total",
    "sc_goals_inside_box": "goals_inside_box_total",
    "sc_shots_inside_box": "shots_inside_box_total",
    "sc_goals_outside_box": "goals_outside_box_total",
    "sc_shots_outside_box": "shots_outside_box_total",
    "sc_left_foot_goals": "left_foot_goals_total",
    "sc_right_foot_goals": "right_foot_goals_total",
    "sc_headed_goals": "headed_goals_total",
    "accurate_passes_pm": "accurate_passes_pm",
    "accurate_passes_pct": "pass_accuracy_rate",
    "key_passes_pm": "key_passes_pm",
    "sc_own_half_passes_pm": "own_half_passes_pm",
    "sc_own_half_passes_pct": "own_half_pass_accuracy_rate",
    "sc_opp_half_passes_pm": "opposition_half_passes_pm",
    "sc_opp_half_passes_pct": "opposition_half_pass_accuracy_rate",
    "sc_long_balls_pm": "long_balls_pm",
    "sc_long_balls_pct": "long_ball_accuracy_rate",
    "sc_crosses_pm": "crosses_pm",
    "sc_crosses_pct": "cross_accuracy_rate",
    "tackles_pm": "tackles_pm",
    "interceptions_pm": "interception_pm",
    "clearances_pm": "clearance_pm",
    "fouls_pm": "foul_committed_pm",
    "sc_saves_pm": "saves_pm",
    "sc_ball_recovery_pm": "ball_recoveries_pm",
    "sc_errors_leading_to_shot": "errors_leading_to_shot_total",
    "sc_errors_leading_to_goal": "errors_leading_to_goal_total",
    "sc_penalties_committed": "penalties_committed_total",
    "sc_penalty_goals_conceded": "penalty_goals_conceded_total",
    "sc_clearances_off_line": "clearances_off_line_total",
    "sc_last_man_tackles": "last_man_tackles_total",
    "sc_duels_won_pm": "duels_won_pm",
    "sc_duels_won_pct": "duel_win_rate",
    "sc_ground_duels_won_pm": "ground_duels_won_pm",
    "sc_ground_duels_won_pct": "ground_duel_win_rate",
    "sc_aerial_duels_won_pm": "aerial_duels_won_pm",
    "sc_aerial_duels_won_pct": "aerial_win_rate",
    "sc_possession_lost_pm": "possession_lost_pm",
    "sc_throw_ins_pm": "throw_ins_pm",
    "sc_goal_kicks_pm": "goal_kicks_pm",
    "sc_offsides_pm": "offsides_pm",
    "sc_xg_per_match": "xg_for_pm",
    "sc_xga_per_match": "xga_pm",
}

WHOSCORED_METRICS = {
    "ws_xg_per_match": "xg_for_pm",
    "ws_xga_per_match": "xga_pm",
}

RATE_SOURCE_FIELDS = {
    "avg_possession",
    "clean_sheet_pct",
    "accurate_passes_pct",
    "sc_own_half_passes_pct",
    "sc_opp_half_passes_pct",
    "sc_long_balls_pct",
    "sc_crosses_pct",
    "sc_duels_won_pct",
    "sc_ground_duels_won_pct",
    "sc_aerial_duels_won_pct",
}


def _row_dict(row: TeamStats) -> dict[str, Any]:
    return {column.name: getattr(row, column.name) for column in TeamStats.__table__.columns}


def _completeness(row: dict[str, Any]) -> int:
    return sum(row.get(column) is not None for column in STAT_COLUMNS)


def _timestamp_sort_key(value: datetime | None) -> datetime:
    return value or UNKNOWN_AVAILABLE_AT


def _different(left: Any, right: Any) -> bool:
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) != float(right)
    return left != right


def build_legacy_merge_plan(rows: Iterable[TeamStats]) -> dict[str, Any]:
    """Choose deterministic survivors without modifying the legacy rows."""

    grouped: dict[tuple[str, str, str | None], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        item = _row_dict(row)
        grouped[(item["team_name"], item["league"], item["season"])].append(item)

    logical_rows: list[dict[str, Any]] = []
    duplicate_groups = 0
    extra_duplicate_rows = 0
    safe_fields_merged = 0
    conflicts: list[dict[str, Any]] = []

    for identity, candidates in sorted(
        grouped.items(),
        key=lambda item: tuple(str(value or "") for value in item[0]),
    ):
        ordered = sorted(
            candidates,
            key=lambda item: (
                _completeness(item),
                _timestamp_sort_key(item.get("updated_at")),
                int(item["id"]),
            ),
            reverse=True,
        )
        survivor = dict(ordered[0])
        survivor["_legacy_row_ids"] = [int(item["id"]) for item in ordered]
        survivor["_conflict_fields"] = []
        if len(ordered) > 1:
            duplicate_groups += 1
            extra_duplicate_rows += len(ordered) - 1

        merge_fields = set(STAT_COLUMNS) | {
            "fbref_team_id",
            "sofascore_team_id",
            "league_id",
        }
        for field in sorted(merge_fields):
            populated = [
                (int(item["id"]), item.get(field))
                for item in ordered
                if item.get(field) is not None
            ]
            if not populated:
                continue
            distinct: list[Any] = []
            for _, value in populated:
                if not any(not _different(value, known) for known in distinct):
                    distinct.append(value)

            current = survivor.get(field)
            if current is None and len(distinct) == 1:
                survivor[field] = distinct[0]
                if int(ordered[0]["id"]) != populated[0][0]:
                    safe_fields_merged += 1
            elif len(distinct) > 1:
                survivor["_conflict_fields"].append(field)
                conflicts.append(
                    {
                        "team_name": identity[0],
                        "league": identity[1],
                        "season": identity[2],
                        "survivor_id": int(ordered[0]["id"]),
                        "field": field,
                        "values": [
                            {"row_id": row_id, "value": value}
                            for row_id, value in populated
                        ],
                    }
                )

        survivor["_conflict_fields"].sort()
        timestamps = [
            item.get("updated_at")
            for item in ordered
            if item.get("updated_at") is not None
        ]
        survivor["_available_at"] = max(timestamps) if timestamps else UNKNOWN_AVAILABLE_AT
        logical_rows.append(survivor)

    return {
        "source_rows": sum(len(items) for items in grouped.values()),
        "logical_rows": logical_rows,
        "duplicate_groups": duplicate_groups,
        "extra_duplicate_rows": extra_duplicate_rows,
        "safe_fields_merged": safe_fields_merged,
        "conflicts": conflicts,
    }


def _verified_mapping(
    db: Session,
    provider: str,
    provider_team_id: str | int | None,
) -> int | None:
    if provider_team_id in (None, ""):
        return None
    rows = (
        db.query(TeamProviderId)
        .filter(
            TeamProviderId.provider == provider,
            TeamProviderId.provider_team_id == str(provider_team_id),
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        )
        .all()
    )
    ids = {int(row.canonical_team_id) for row in rows}
    return next(iter(ids)) if len(ids) == 1 else None


class LegacyIdentityIndex:
    """Read-only exact identity index; no fuzzy matching and no new mappings."""

    def __init__(self, db: Session) -> None:
        self.provider_ids: dict[tuple[str, str], set[int]] = defaultdict(set)
        for mapping in (
            db.query(TeamProviderId)
            .filter(TeamProviderId.status.in_(VERIFIED_STATUSES))
            .all()
        ):
            self.provider_ids[
                (str(mapping.provider), str(mapping.provider_team_id))
            ].add(int(mapping.canonical_team_id))

        self.canonical_names: dict[str, set[int]] = defaultdict(set)
        for team in db.query(TeamCanonical).all():
            self.canonical_names[normalize_team_name(team.canonical_name)].add(
                int(team.id)
            )
        self.aliases: dict[tuple[str | None, str], set[int]] = defaultdict(set)
        for alias in db.query(TeamAliasCanonical).all():
            self.aliases[
                (alias.provider, normalize_team_name(alias.alias))
            ].add(int(alias.canonical_team_id))

    def resolve(
        self,
        *,
        provider: str,
        provider_team_id: str | int | None,
        team_name: str,
    ) -> tuple[int | None, str]:
        if provider_team_id not in (None, ""):
            provider_ids = self.provider_ids.get(
                (provider, str(provider_team_id)),
                set(),
            )
            if len(provider_ids) == 1:
                return next(iter(provider_ids)), "VERIFIED_PROVIDER_ID"

        normalized = normalize_team_name(team_name)
        exact_ids = set(self.canonical_names.get(normalized, set()))
        exact_ids.update(self.aliases.get((None, normalized), set()))
        exact_ids.update(self.aliases.get((provider, normalized), set()))
        if len(exact_ids) == 1:
            return next(iter(exact_ids)), "UNAMBIGUOUS_EXACT_NAME"
        return None, "UNRESOLVED_LEGACY_IDENTITY"


def _exact_name_mapping(
    db: Session,
    team_name: str,
    *,
    provider: str | None,
) -> int | None:
    normalized = normalize_team_name(team_name)
    if not normalized:
        return None
    ids = {
        int(team.id)
        for team in db.query(TeamCanonical).all()
        if normalize_team_name(team.canonical_name) == normalized
    }
    alias_query = db.query(TeamAliasCanonical)
    if provider:
        alias_query = alias_query.filter(
            (TeamAliasCanonical.provider == provider)
            | (TeamAliasCanonical.provider.is_(None))
        )
    for alias in alias_query.all():
        if normalize_team_name(alias.alias) == normalized:
            ids.add(int(alias.canonical_team_id))
    return next(iter(ids)) if len(ids) == 1 else None


def _canonical_id(
    db: Session,
    row: dict[str, Any],
    provider: str,
    *,
    identity_index: LegacyIdentityIndex | None = None,
) -> tuple[int | None, str]:
    provider_id = None
    if provider == "sofascore":
        provider_id = row.get("sofascore_team_id")
    if identity_index is not None:
        return identity_index.resolve(
            provider=provider,
            provider_team_id=provider_id,
            team_name=row["team_name"],
        )
    exact_provider = _verified_mapping(db, provider, provider_id)
    if exact_provider is not None:
        return exact_provider, "VERIFIED_PROVIDER_ID"
    exact_name = _exact_name_mapping(db, row["team_name"], provider=provider)
    if exact_name is not None:
        return exact_name, "UNAMBIGUOUS_EXACT_NAME"
    return None, "UNRESOLVED_LEGACY_IDENTITY"


def _rate(value: Any) -> float:
    number = float(value)
    return number / 100.0 if number > 1 else number


def _metrics_for(
    row: dict[str, Any],
    mapping: dict[str, str],
) -> dict[str, dict[str, Any]]:
    conflicts = set(row.get("_conflict_fields") or [])
    metrics: dict[str, dict[str, Any]] = {}
    for source_field, metric_key in mapping.items():
        raw_value = row.get(source_field)
        if raw_value is None:
            continue
        value = _rate(raw_value) if source_field in RATE_SOURCE_FIELDS else float(raw_value)
        metrics[metric_key] = {
            "value": value,
            "provider_field": source_field,
            "sample_size": row.get("matches_played"),
            "transform_version": BACKFILL_VERSION,
            "validation_status": (
                "LEGACY_CONFLICT_PRESERVED"
                if source_field in conflicts
                else "LEGACY_UNVERIFIED"
            ),
        }
    return metrics


def _snapshot_specs(
    db: Session,
    row: dict[str, Any],
    *,
    identity_index: LegacyIdentityIndex | None = None,
) -> list[dict[str, Any]]:
    specs = []
    for provider, source, mapping in (
        ("legacy", "team_stats.generic", LEGACY_METRICS),
        ("sofascore", "team_stats.sofascore", SOFASCORE_METRICS),
        ("whoscored", "team_stats.whoscored_xg", WHOSCORED_METRICS),
    ):
        metrics = _metrics_for(row, mapping)
        if not metrics:
            continue
        canonical_team_id, identity_status = _canonical_id(
            db,
            row,
            provider,
            identity_index=identity_index,
        )
        provider_team_id = (
            row.get("sofascore_team_id")
            if provider == "sofascore"
            else row.get("fbref_team_id") if provider == "legacy" else None
        )
        competition_key = (
            row.get("ws_xg_competition")
            if provider == "whoscored" and row.get("ws_xg_competition")
            else row.get("league_id") or row.get("league") or UNKNOWN_KEY
        )
        season_key = row.get("season") or UNKNOWN_KEY
        partial_reasons = []
        if canonical_team_id is None:
            partial_reasons.append("CANONICAL_TEAM_UNRESOLVED")
        if competition_key == UNKNOWN_KEY:
            partial_reasons.append("COMPETITION_UNKNOWN")
        if season_key == UNKNOWN_KEY:
            partial_reasons.append("SEASON_UNKNOWN")
        if row["_available_at"] == UNKNOWN_AVAILABLE_AT:
            partial_reasons.append("AVAILABLE_AT_UNKNOWN")
        if row.get("_conflict_fields"):
            partial_reasons.append("LEGACY_FIELD_CONFLICT")
        backfill_status = (
            "LEGACY_PARTIAL" if partial_reasons else "LEGACY_CURRENT_STATE"
        )
        expected = len(mapping)
        specs.append(
            {
                "provider": provider,
                "source": source,
                "canonical_team_id": canonical_team_id,
                "provider_team_id": provider_team_id,
                "provider_team_name": row["team_name"],
                "competition_key": str(competition_key),
                "competition_name": row.get("league"),
                "season_key": str(season_key),
                "stage_key": "",
                "scope": "overall",
                "available_at": row["_available_at"],
                # Deliberately unknown: these rows cannot satisfy historical PIT.
                "coverage_end_at": None,
                "sample_size": (
                    row.get("ws_xg_apps")
                    if provider == "whoscored"
                    else row.get("matches_played")
                ),
                "metrics": metrics,
                "raw_payload": {
                    "source_table": "team_stats",
                    "legacy_row_ids": row["_legacy_row_ids"],
                    "survivor_id": row["id"],
                    "provider_family": provider,
                    "identity_status": identity_status,
                    "partial_reasons": partial_reasons,
                    "conflict_fields": row.get("_conflict_fields") or [],
                    "values": {
                        field: row.get(field)
                        for field in mapping
                        if row.get(field) is not None
                    },
                },
                "quality_status": backfill_status,
                "adapter_version": BACKFILL_VERSION,
                "schema_version": "team-stat-snapshot-v1",
                "scraped_at": row["_available_at"],
                "field_completeness": (
                    round(len(metrics) / expected, 6) if expected else 0.0
                ),
                "quality_score": 0.15 if partial_reasons else 0.35,
                "transform_version": BACKFILL_VERSION,
                "backfill_status": backfill_status,
                "legacy_team_stats_id": int(row["id"]),
            }
        )
    return specs


def _backfill_snapshot_key(
    ingestion_run_id: str,
    spec: dict[str, Any],
) -> str:
    """Deterministic key that preserves distinct legacy survivor rows.

    Multiple legacy names can resolve to one canonical identity in the same
    competition/season. They remain separate trace snapshots until an explicit
    identity merge, so the survivor row ID is part of the backfill key.
    """
    payload = {
        "ingestion_run_id": ingestion_run_id,
        "provider": spec["provider"],
        "source": spec["source"],
        "legacy_team_stats_id": spec["legacy_team_stats_id"],
        "provider_team_name": spec["provider_team_name"],
        "competition_key": spec["competition_key"],
        "season_key": spec["season_key"],
        "stage_key": spec["stage_key"],
        "scope": spec["scope"],
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def backfill(
    *,
    db: Session | None = None,
    apply: bool = True,
    limit: int | None = None,
    ingestion_run_id: str = BACKFILL_VERSION,
) -> dict[str, Any]:
    owns_session = db is None
    if db is None:
        engine = create_engine("sqlite:///./football.db")
        db = sessionmaker(bind=engine)()
    try:
        db.execute(text("PRAGMA foreign_keys=ON"))
        rows_query = db.query(TeamStats).order_by(TeamStats.id.asc())
        if limit is not None:
            rows_query = rows_query.limit(max(0, int(limit)))
        merge_plan = build_legacy_merge_plan(rows_query.all())
        identity_index = LegacyIdentityIndex(db)
        specs = [
            spec
            for row in merge_plan["logical_rows"]
            for spec in _snapshot_specs(
                db,
                row,
                identity_index=identity_index,
            )
        ]
        result = {
            "backfill_version": BACKFILL_VERSION,
            "applied": bool(apply),
            "source_rows": merge_plan["source_rows"],
            "logical_team_stats_rows": len(merge_plan["logical_rows"]),
            "duplicate_groups": merge_plan["duplicate_groups"],
            "extra_duplicate_rows": merge_plan["extra_duplicate_rows"],
            "safe_fields_merged": merge_plan["safe_fields_merged"],
            "conflict_count": len(merge_plan["conflicts"]),
            "conflicts": merge_plan["conflicts"],
            "snapshots_planned": len(specs),
            "metrics_planned": sum(len(spec["metrics"]) for spec in specs),
            "snapshots_created": 0,
            "snapshots_existing": 0,
            "coverage_end_policy": "UNKNOWN_NULL_PIT_INELIGIBLE",
        }
        if not apply:
            return result

        before = db.query(TeamStatSnapshot).count()
        for spec in specs:
            persist_snapshot(
                db,
                ingestion_run_id=ingestion_run_id,
                snapshot_key=_backfill_snapshot_key(ingestion_run_id, spec),
                commit=False,
                **spec,
            )
        db.commit()
        after = db.query(TeamStatSnapshot).count()
        result["snapshots_created"] = after - before
        result["snapshots_existing"] = len(specs) - result["snapshots_created"]
        return result
    except Exception:
        if apply:
            db.rollback()
        raise
    finally:
        if owns_session:
            db.close()
            engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Plan or backfill legacy TeamStats into immutable snapshots"
    )
    parser.add_argument("--db", default="football.db", help="SQLite database path")
    parser.add_argument("--apply", action="store_true", help="write immutable snapshots")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--output-json",
        default=None,
        help="optional path for the full conflict report",
    )
    args = parser.parse_args()

    engine = create_engine(f"sqlite:///{Path(args.db).expanduser().resolve()}")
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        tables = set(inspect(engine).get_table_names())
        if "team_stats" not in tables:
            raise SystemExit("team_stats table is missing")
        if args.apply and "team_stat_snapshots" not in tables:
            raise SystemExit(
                "team_stat_snapshots table is missing; run "
                "backend.tools.migrate_team_stat_snapshots --apply first"
            )
        Session = sessionmaker(bind=engine)
        with Session() as db:
            result = backfill(db=db, apply=args.apply, limit=args.limit)
    finally:
        engine.dispose()

    if args.output_json:
        Path(args.output_json).write_text(
            json.dumps(result, indent=2, default=str),
            encoding="utf-8",
        )
    display = dict(result)
    if len(display["conflicts"]) > 20:
        display["conflicts"] = display["conflicts"][:20]
        display["conflicts_truncated"] = True
    print(json.dumps(display, indent=2, default=str))


if __name__ == "__main__":
    main()
