"""Idempotent domestic-cup context backfill (dry-run by default)."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session, sessionmaker

from backend.core.domestic_competitions import DOMESTIC_CUP_NAMES
from backend.models.database import Match, MatchCompetitionContext, TeamStats
from backend.services.match_competition_context import (
    persist_match_competition_context,
    resolve_match_competition_context,
)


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
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8")
    temporary.replace(path)


def _query(db: Session, filters: BackfillFilters, checkpoint: int):
    q = db.query(Match).filter(
        Match.league.in_(tuple(DOMESTIC_CUP_NAMES)),
        Match.id > max(filters.after_id, checkpoint),
    )
    if filters.match_ids:
        q = q.filter(Match.id.in_(filters.match_ids))
    if filters.competitions:
        q = q.filter(Match.league.in_(filters.competitions))
    if filters.seasons:
        q = q.filter(Match.season.in_(filters.seasons))
    if filters.statuses:
        q = q.filter(Match.status.in_(filters.statuses))
    if filters.date_from:
        q = q.filter(Match.match_date >= filters.date_from)
    if filters.date_to:
        q = q.filter(Match.match_date < filters.date_to)
    q = q.order_by(Match.id.asc())
    if filters.limit is not None:
        q = q.limit(filters.limit)
    return q


def _legacy_source(db: Session, match: Match, side: str) -> str:
    team_id = getattr(match, f"{side}_canonical_team_id")
    team_name = getattr(match, f"{side}_team")
    direct = db.query(TeamStats).filter(
        TeamStats.league == match.league,
        TeamStats.canonical_team_id == team_id,
    ).order_by(TeamStats.season.desc(), TeamStats.matches_played.desc()).first() if team_id else None
    if direct is None:
        direct = db.query(TeamStats).filter(
            TeamStats.league == match.league,
            TeamStats.team_name == team_name,
        ).order_by(TeamStats.season.desc(), TeamStats.matches_played.desc()).first()
    candidates_q = db.query(TeamStats).filter(~TeamStats.league.in_(tuple(DOMESTIC_CUP_NAMES)))
    candidates_q = candidates_q.filter(
        TeamStats.canonical_team_id == team_id
    ) if team_id else candidates_q.filter(TeamStats.team_name == team_name)
    candidates = candidates_q.all()
    domestic = max(candidates, key=lambda row: (str(row.season or ""), row.matches_played or 0), default=None)
    if domestic and (direct is None or (domestic.matches_played or 0) > (direct.matches_played or 0)):
        return domestic.league
    return direct.league if direct else match.league


def backfill_match_competition_contexts(
    db: Session,
    *,
    apply: bool = False,
    filters: BackfillFilters | None = None,
    batch_size: int = 100,
    checkpoint_path: str | Path | None = None,
) -> dict[str, Any]:
    filters = filters or BackfillFilters()
    checkpoint_file = Path(checkpoint_path).expanduser().resolve() if checkpoint_path else None
    checkpoint = _read_checkpoint(checkpoint_file) if apply else 0
    rows = list(_query(db, filters, checkpoint))
    status_counts: Counter[str] = Counter()
    reason_counts: Counter[str] = Counter()
    source_changes = 0
    provider_refresh_candidates: list[int] = []
    last_match_id = checkpoint
    persisted = 0
    for index, match in enumerate(rows, start=1):
        reconstructed_at = datetime.now(UTC).replace(tzinfo=None)
        context = resolve_match_competition_context(
            db,
            match,
            as_of=reconstructed_at,
        )
        if context is None:
            continue
        # Enrichment discovered by this offline pass must never masquerade as
        # forward evidence.  Existing provider evidence retains its own mode.
        context = replace(
            context,
            format_evidence_mode="RECONSTRUCTED",
            provenance={
                **dict(context.provenance),
                "format_rule_evidence_mode": "RECONSTRUCTED",
                "format_rule_backfill_source": "domestic_cup_format_registry_backfill",
            },
        )
        status_counts[context.resolution_status] += 1
        reason_counts.update(context.reason_codes)
        if match.status == "scheduled" and context.resolution_status != "READY":
            provider_refresh_candidates.append(int(match.id))
        legacy_home = _legacy_source(db, match, "home")
        legacy_away = _legacy_source(db, match, "away")
        if (
            context.home.parent_competition_key
            and context.home.parent_competition_key != legacy_home
        ) or (
            context.away.parent_competition_key
            and context.away.parent_competition_key != legacy_away
        ):
            source_changes += 1
        if apply:
            persist_match_competition_context(db, match, context=context)
            persisted += 1
            if index % max(1, batch_size) == 0:
                db.commit()
                last_match_id = int(match.id)
                _write_checkpoint(checkpoint_file, {
                    "last_match_id": last_match_id,
                    "updated_at": datetime.now(UTC).isoformat(),
                    "completed": False,
                })
        last_match_id = int(match.id)
    if apply:
        db.commit()
        _write_checkpoint(checkpoint_file, {
            "last_match_id": last_match_id,
            "updated_at": datetime.now(UTC).isoformat(),
            "completed": True,
        })
    return {
        "mode": "apply" if apply else "dry-run",
        "matched": len(rows),
        "processed": sum(status_counts.values()),
        "persisted": persisted,
        "status_counts": dict(sorted(status_counts.items())),
        "reason_counts": dict(sorted(reason_counts.items())),
        "source_changed_matches": source_changes,
        "provider_refresh_candidate_count": len(provider_refresh_candidates),
        "provider_refresh_candidates": provider_refresh_candidates,
        "resume_cursor": last_match_id,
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
    parser.add_argument("--checkpoint", default=".backups/cup-context-backfill.checkpoint.json")
    args = parser.parse_args(argv)
    database = Path(args.db).expanduser().resolve()
    if not database.exists():
        raise SystemExit(f"database does not exist: {database}")
    engine = create_engine(f"sqlite:///{database}")
    tables = set(inspect(engine).get_table_names())
    if "matches" not in tables:
        raise SystemExit("matches table is missing")
    if args.apply and "match_competition_contexts" not in tables:
        raise SystemExit(
            "match_competition_contexts is missing; run "
            "python -m backend.tools.migrate_match_competition_context --apply first"
        )
    Session = sessionmaker(bind=engine)
    with Session() as db:
        result = backfill_match_competition_contexts(
            db,
            apply=args.apply,
            filters=BackfillFilters(
                match_ids=tuple(args.match_id), competitions=tuple(args.competition),
                seasons=tuple(args.season), statuses=tuple(args.status),
                date_from=_parse_datetime(args.date_from), date_to=_parse_datetime(args.date_to),
                after_id=args.after_id, limit=args.limit,
            ),
            batch_size=args.batch_size,
            checkpoint_path=args.checkpoint if args.apply else None,
        )
    engine.dispose()
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
