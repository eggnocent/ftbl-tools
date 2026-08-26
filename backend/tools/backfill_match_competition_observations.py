"""Offline, checkpointed UEFA competition-evidence backfill (dry-run default)."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
from pathlib import Path
from typing import Any

from sqlalchemy import and_, create_engine, inspect, or_
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backend.core.competition_formats import (
    STAGE_KNOCKOUT_PHASE,
    STAGE_LEAGUE_PHASE,
    STAGE_QUALIFYING,
    SUPPORTED_UEFA_SEASONS,
    canonical_competition_name,
    normalize_season_key,
    resolve_competition_code,
)
from backend.core.timeframes import availability_cutoff_utc, wib_naive_to_utc_naive
from backend.models.database import Match, MatchProviderId, WhoScoredMatch
from backend.services.competition_state import (
    capture_competition_observation,
    resolve_competition_match_state,
    whoscored_observation,
)
from backend.services.team_identity_service import VERIFIED_STATUSES


UEFA_LEAGUE_NAMES = ("Champions League", "Europa League", "Conference League")
SUPPORTED_DATE_FROM = datetime(2024, 7, 1)
SUPPORTED_DATE_TO = datetime(2027, 7, 1)
SUPPORTED_SEASON_LABELS = tuple(sorted({
    *SUPPORTED_UEFA_SEASONS,
    "2024/25", "2025/26", "2026/27",
    "2024", "2025", "2026",
}))


@dataclass(frozen=True)
class BackfillFilters:
    match_ids: tuple[int, ...] = ()
    competitions: tuple[str, ...] = ()
    seasons: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    date_from: datetime | None = None
    date_to: datetime | None = None
    after_id: int = 0
    limit: int | None = None


def _read_checkpoint(path: Path | None) -> int:
    if not path or not path.exists():
        return 0
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return int(payload.get("last_match_id") or 0)
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return 0


def _write_checkpoint(path: Path | None, payload: dict[str, Any]) -> None:
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str),
        encoding="utf-8",
    )
    temporary.replace(path)


def _query(db: Session, filters: BackfillFilters, checkpoint: int):
    query = db.query(Match).filter(
        Match.league.in_(UEFA_LEAGUE_NAMES),
        Match.id > max(filters.after_id, checkpoint),
    )
    if not (
        filters.match_ids or filters.seasons
        or filters.date_from or filters.date_to
    ):
        query = query.filter(or_(
            and_(
                Match.match_date >= SUPPORTED_DATE_FROM,
                Match.match_date < SUPPORTED_DATE_TO,
            ),
            Match.season.in_(SUPPORTED_SEASON_LABELS),
        ))
    if filters.match_ids:
        query = query.filter(Match.id.in_(filters.match_ids))
    if filters.competitions:
        competition_names = tuple(
            canonical_competition_name(value) or value
            for value in filters.competitions
        )
        query = query.filter(Match.league.in_(competition_names))
    if filters.seasons:
        season_labels: set[str] = set(filters.seasons)
        season_clauses = []
        for value in filters.seasons:
            normalized = normalize_season_key(value)
            if normalized is None:
                continue
            start_year, end_year = (int(part) for part in normalized.split("-", 1))
            season_labels.update({
                normalized,
                f"{start_year:04d}/{end_year % 100:02d}",
                str(start_year),
            })
            season_clauses.append(and_(
                Match.match_date >= datetime(start_year, 7, 1),
                Match.match_date < datetime(end_year, 7, 1),
            ))
        query = query.filter(or_(
            Match.season.in_(tuple(sorted(season_labels))),
            *season_clauses,
        ))
    if filters.statuses:
        query = query.filter(Match.status.in_(filters.statuses))
    if filters.date_from:
        query = query.filter(Match.match_date >= filters.date_from)
    if filters.date_to:
        query = query.filter(Match.match_date < filters.date_to)
    query = query.order_by(Match.id.asc())
    return query.limit(filters.limit) if filters.limit is not None else query


def _season_for_match(match: Match) -> tuple[str | None, bool]:
    normalized = normalize_season_key(match.season)
    if normalized:
        return normalized, False
    if match.match_date:
        year = match.match_date.year if match.match_date.month >= 7 else match.match_date.year - 1
        return f"{year:04d}-{year + 1:04d}", True
    return None, False


def _calendar_stage(match: Match) -> tuple[str | None, str | None]:
    """Coarse diagnostics only; never infer a knockout/qualifying round."""
    if match.match_date is None:
        return None, None
    month = match.match_date.month
    if month in {7, 8}:
        return STAGE_QUALIFYING, None
    if month in {9, 10, 11, 12, 1}:
        return STAGE_LEAGUE_PHASE, "LEAGUE_PHASE"
    if month in {2, 3, 4, 5, 6}:
        return STAGE_KNOCKOUT_PHASE, None
    return None, None


def _mapped_whoscored_row(db: Session, match: Match) -> WhoScoredMatch | None:
    mapping = db.query(MatchProviderId).filter(
        MatchProviderId.match_id == str(match.id),
        MatchProviderId.provider == "whoscored",
        MatchProviderId.status.in_(VERIFIED_STATUSES),
    ).one_or_none()
    if mapping is None:
        return None
    try:
        provider_id = int(mapping.provider_match_id)
    except (TypeError, ValueError):
        return None
    return db.query(WhoScoredMatch).filter(
        WhoScoredMatch.provider == "whoscored",
        WhoScoredMatch.whoscored_match_id == provider_id,
    ).one_or_none()


def _observation_for_match(db: Session, match: Match) -> dict[str, Any]:
    observed_at = (
        wib_naive_to_utc_naive(match.match_date) - timedelta(seconds=1)
        if match.match_date else datetime.utcnow()
    )
    season_key, season_inferred = _season_for_match(match)
    ws_row = _mapped_whoscored_row(db, match)
    if ws_row is not None:
        observation = whoscored_observation(
            match,
            ws_row,
            observed_at=observed_at,
            evidence_mode="RECONSTRUCTED",
        )
        observation["source"] = "uefa_local_whoscored_reconstruction"
    else:
        stage_code, round_code = _calendar_stage(match)
        observation = {
            "provider": "reconstruction",
            "source": "uefa_local_calendar_reconstruction",
            "competition": match.league,
            "stage_code": stage_code,
            "round_code": round_code,
            "field_sources": {
                "stage_code": "CALENDAR" if stage_code else "UNKNOWN",
                "round_code": "CALENDAR" if round_code else "UNKNOWN",
            },
            "reason_codes": ["COMP_STATE_CALENDAR_INFERENCE_ONLY"] if stage_code else [],
            "observed_at": observed_at,
            "evidence_mode": "RECONSTRUCTED",
        }
    observation.update({
        "competition_code": resolve_competition_code(match.league),
        "season_key": season_key,
        "match_status": match.status,
        # A legacy match score can include extra time or shootouts. Retain it as
        # an audit value, never relabel it as regulation evidence.
        "home_score": match.home_score,
        "away_score": match.away_score,
        "result_period_status": "UNKNOWN",
        "observed_at": observed_at,
        "evidence_mode": "RECONSTRUCTED",
    })
    reasons = set(observation.get("reason_codes") or [])
    if season_inferred:
        reasons.add("COMP_STATE_SEASON_DATE_INFERRED")
    if season_key not in SUPPORTED_UEFA_SEASONS:
        reasons.add("COMP_STATE_UNSUPPORTED_RULESET")
    observation["reason_codes"] = sorted(reasons)
    return observation


def backfill_match_competition_observations(
    db: Session,
    *,
    apply: bool = False,
    filters: BackfillFilters | None = None,
    batch_size: int = 100,
    checkpoint_path: str | Path | None = None,
    max_retries: int = 2,
) -> dict[str, Any]:
    if max_retries < 0 or max_retries > 5:
        raise ValueError("max_retries must be between 0 and 5")
    selected = filters or BackfillFilters()
    checkpoint_file = (
        Path(checkpoint_path).expanduser().resolve() if checkpoint_path else None
    )
    checkpoint = _read_checkpoint(checkpoint_file) if apply else 0
    matches = list(_query(db, selected, checkpoint))
    status_counts: Counter[str] = Counter()
    reason_counts: Counter[str] = Counter()
    competition_counts: Counter[str] = Counter()
    persisted = already_present = retries = failures = 0
    pending_persisted = 0
    last_committed_id = checkpoint
    pending_last_id = checkpoint
    stopped_at: int | None = None

    for index, match in enumerate(matches, start=1):
        observation = _observation_for_match(db, match)
        competition_counts[str(observation.get("competition_code") or "UNKNOWN")] += 1
        if apply:
            success = False
            result = None
            for attempt in range(max_retries + 1):
                try:
                    with db.begin_nested():
                        result = capture_competition_observation(db, match, observation)
                        if not result.captured:
                            raise RuntimeError(
                                "competition observation schema unavailable or capture rejected"
                            )
                    success = True
                    break
                except OperationalError:
                    if attempt >= max_retries:
                        break
                    retries += 1
            if not success or result is None:
                failures += 1
                stopped_at = int(match.id)
                db.rollback()
                persisted -= pending_persisted
                pending_persisted = 0
                break
            already_present += int(result.already_present)
            persisted += int(not result.already_present)
            pending_persisted += int(not result.already_present)
            status_counts[
                f"NORMALIZATION_{result.normalization_status or 'UNKNOWN'}"
            ] += 1

            state = resolve_competition_match_state(
                db,
                match,
                as_of_utc=availability_cutoff_utc(match.match_date),
            )
            if state:
                status_counts[f"STATE_{state.resolution_status}"] += 1
                reason_counts.update(state.reason_codes)
            else:
                reason_counts.update(result.reason_codes)
        else:
            stage = observation.get("stage_code") or observation.get("stage_name")
            round_value = observation.get("round_code") or observation.get("round_name")
            calendar_only = (
                "COMP_STATE_CALENDAR_INFERENCE_ONLY"
                in (observation.get("reason_codes") or ())
            )
            status_counts[
                "PREVIEW_READY" if stage and round_value and not calendar_only else (
                    "PREVIEW_PARTIAL" if stage or round_value else "PREVIEW_UNRESOLVED"
                )
            ] += 1
            reason_counts.update(observation.get("reason_codes") or ())

        pending_last_id = int(match.id)
        if apply and index % max(1, batch_size) == 0:
            db.commit()
            pending_persisted = 0
            last_committed_id = pending_last_id
            _write_checkpoint(checkpoint_file, {
                "last_match_id": last_committed_id,
                "updated_at": datetime.utcnow().isoformat(),
                "completed": False,
            })

    if apply and failures == 0:
        db.commit()
        last_committed_id = pending_last_id
        _write_checkpoint(checkpoint_file, {
            "last_match_id": last_committed_id,
            "updated_at": datetime.utcnow().isoformat(),
            "completed": True,
        })
    return {
        "mode": "apply" if apply else "dry-run",
        "network_requests": 0,
        "matched": len(matches),
        "persisted": persisted,
        "already_present": already_present,
        "failures": failures,
        "retries": retries,
        "stopped_at_match_id": stopped_at,
        "competition_counts": dict(sorted(competition_counts.items())),
        "status_counts": dict(sorted(status_counts.items())),
        "reason_counts": dict(sorted(reason_counts.items())),
        "evidence_mode": "RECONSTRUCTED",
        "prediction_eligible_rows_created": 0,
        "resume_cursor": last_committed_id if apply else pending_last_id,
        "checkpoint_path": str(checkpoint_file) if checkpoint_file else None,
    }


def _parse_datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="football.db")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--match-id", type=int, action="append", default=[])
    parser.add_argument("--competition", action="append", default=[])
    parser.add_argument("--season", action="append", default=[])
    parser.add_argument("--status", action="append", default=[])
    parser.add_argument("--date-from", default=None)
    parser.add_argument("--date-to", default=None)
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument(
        "--checkpoint",
        default=".backups/uefa-competition-observations.checkpoint.json",
    )
    args = parser.parse_args(argv)
    database = Path(args.db).expanduser().resolve()
    if not database.exists():
        raise SystemExit(f"database does not exist: {database}")
    engine = create_engine(f"sqlite:///{database}")
    tables = set(inspect(engine).get_table_names())
    if args.apply and "match_competition_observations" not in tables:
        raise SystemExit(
            "competition-state schema missing; run python -m "
            "backend.tools.migrate_match_competition_observations --apply first"
        )
    Session = sessionmaker(bind=engine)
    with Session() as db:
        report = backfill_match_competition_observations(
            db,
            apply=args.apply,
            filters=BackfillFilters(
                match_ids=tuple(args.match_id),
                competitions=tuple(args.competition),
                seasons=tuple(args.season),
                statuses=tuple(args.status),
                date_from=_parse_datetime(args.date_from),
                date_to=_parse_datetime(args.date_to),
                after_id=args.after_id,
                limit=args.limit,
            ),
            batch_size=args.batch_size,
            checkpoint_path=args.checkpoint if args.apply else None,
            max_retries=args.max_retries,
        )
    engine.dispose()
    print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return 1 if report["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
