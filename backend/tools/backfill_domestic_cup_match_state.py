"""Checkpointed domestic-cup match-state evidence backfill (dry-run default)."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backend.core.domestic_competitions import DOMESTIC_CUP_NAMES
from backend.models.database import Match, MatchCompetitionContext
from backend.services.domestic_cup_match_state import (
    persist_match_state_observation,
    resolve_domestic_cup_match_state,
)
from backend.services.match_competition_context import (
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
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str),
        encoding="utf-8",
    )
    temporary.replace(path)


def _query(db: Session, filters: BackfillFilters, checkpoint: int):
    query = db.query(Match).filter(
        Match.league.in_(tuple(DOMESTIC_CUP_NAMES)),
        Match.id > max(filters.after_id, checkpoint),
    )
    if filters.match_ids:
        query = query.filter(Match.id.in_(filters.match_ids))
    if filters.competitions:
        query = query.filter(Match.league.in_(filters.competitions))
    if filters.seasons:
        query = query.filter(Match.season.in_(filters.seasons))
    if filters.statuses:
        query = query.filter(Match.status.in_(filters.statuses))
    if filters.date_from:
        query = query.filter(Match.match_date >= filters.date_from)
    if filters.date_to:
        query = query.filter(Match.match_date < filters.date_to)
    query = query.order_by(Match.id.asc())
    return query.limit(filters.limit) if filters.limit is not None else query


def _context_for_match(db: Session, match: Match):
    stored = db.query(MatchCompetitionContext).filter(
        MatchCompetitionContext.match_id == match.id,
    ).one_or_none()
    if stored is not None:
        return stored
    return resolve_match_competition_context(db, match, as_of=datetime.utcnow())


def _observation_payload(context: Any) -> dict[str, Any]:
    return {
        "source": "phase3_context_backfill",
        "round_name": getattr(context, "round_name", None),
        "round_number": getattr(context, "round_number", None),
        "tie_format": getattr(context, "tie_format", "UNKNOWN"),
        "leg_number": getattr(context, "leg_number", None),
        "venue_mode": getattr(context, "venue_mode", "UNKNOWN"),
        # Historical Match.home_score/away_score may include ET or shootouts.
        # Backfill intentionally does not relabel them as regulation evidence.
        "regulation_home_score": None,
        "regulation_away_score": None,
        "result_period_status": "UNKNOWN",
    }


def backfill_domestic_cup_match_states(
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
    state_counts: Counter[str] = Counter()
    reason_counts: Counter[str] = Counter()
    evidence_counts: Counter[str] = Counter()
    persisted = retries = failures = 0
    pending_persisted = 0
    last_committed_id = checkpoint
    pending_last_id = checkpoint
    stopped_at: int | None = None

    for index, match in enumerate(matches, start=1):
        context = _context_for_match(db, match)
        if context is None:
            state_counts["UNAVAILABLE"] += 1
            reason_counts["CUP_CONTEXT_UNAVAILABLE"] += 1
            continue
        evidence_mode = "RECONSTRUCTED"
        observed_at = (
            match.match_date - timedelta(seconds=1)
            if match.match_date else datetime.utcnow()
        )
        payload = _observation_payload(context)
        evidence_counts[evidence_mode] += 1

        if apply:
            success = False
            for attempt in range(max_retries + 1):
                try:
                    with db.begin_nested():
                        row = persist_match_state_observation(
                            db,
                            match,
                            payload,
                            provider="reconstruction",
                            evidence_mode=evidence_mode,
                            observed_at=observed_at,
                        )
                        if row is None:
                            raise RuntimeError(
                                "observation capture disabled or schema unavailable"
                            )
                    success = True
                    break
                except OperationalError:
                    if attempt >= max_retries:
                        break
                    retries += 1
            if not success:
                failures += 1
                stopped_at = int(match.id)
                db.rollback()
                persisted -= pending_persisted
                pending_persisted = 0
                break
            persisted += 1
            pending_persisted += 1

        state = resolve_domestic_cup_match_state(
            db,
            match,
            context,
            as_of=(match.match_date or datetime.utcnow()),
        )
        if state is None:
            state_counts["UNAVAILABLE"] += 1
        else:
            state_counts[state.tie_state] += 1
            reason_counts.update(state.reason_codes)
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
        "matched": len(matches),
        "persisted": persisted,
        "failures": failures,
        "retries": retries,
        "stopped_at_match_id": stopped_at,
        "state_counts": dict(sorted(state_counts.items())),
        "reason_counts": dict(sorted(reason_counts.items())),
        "evidence_mode_counts": dict(sorted(evidence_counts.items())),
        "regulation_results_fabricated": 0,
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
        default=".backups/cup-match-state-backfill.checkpoint.json",
    )
    args = parser.parse_args(argv)
    database = Path(args.db).expanduser().resolve()
    if not database.exists():
        raise SystemExit(f"database does not exist: {database}")
    engine = create_engine(f"sqlite:///{database}")
    tables = set(inspect(engine).get_table_names())
    if args.apply and "domestic_cup_match_state_observations" not in tables:
        raise SystemExit(
            "match-state evidence schema missing; run "
            "python -m backend.tools.migrate_domestic_cup_match_state --apply first"
        )
    Session = sessionmaker(bind=engine)
    with Session() as db:
        report = backfill_domestic_cup_match_states(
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
