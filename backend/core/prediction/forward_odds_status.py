"""
Forward odds status resolver.

Single source of truth for whether a 1xBet odds snapshot is usable for manual
forward freeze capture. Read-only; no production writes.
"""
from __future__ import annotations

from datetime import datetime, timezone

BOOKMAKER = "1xBet"
OK = "OK"
NO_1XBET_ODDS = "NO_1XBET_ODDS"
ODDS_SNAPSHOT_AT_MISSING = "ODDS_SNAPSHOT_AT_MISSING"
ODDS_NOT_PRE_KICKOFF = "ODDS_NOT_PRE_KICKOFF"
ODDS_STALE = "ODDS_STALE"
POST_KICKOFF_BLOCKED = "POST_KICKOFF_BLOCKED"

STATUSES = (
    OK,
    NO_1XBET_ODDS,
    ODDS_SNAPSHOT_AT_MISSING,
    ODDS_NOT_PRE_KICKOFF,
    ODDS_STALE,
    POST_KICKOFF_BLOCKED,
)


def as_aware_utc(v) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, str):
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def resolve_forward_odds_status(
    match_id: int,
    bookmaker: str = BOOKMAKER,
    now: datetime | None = None,
    kickoff_at: datetime | None = None,
    max_age_hours: int = 24,
) -> dict:
    if bookmaker != BOOKMAKER:
        raise ValueError("forward odds status supports 1xBet only")

    from backend.models.database import Match, MatchOdds, SessionLocal

    now_dt = as_aware_utc(now) or datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        match = db.query(Match).filter(Match.id == int(match_id)).first()
        kickoff = as_aware_utc(kickoff_at if kickoff_at is not None else getattr(match, "match_date", None))
        rows = (
            db.query(MatchOdds)
            .filter(MatchOdds.match_id == int(match_id), MatchOdds.bookmaker == bookmaker)
            .all()
        )
        return resolve_forward_odds_status_from_rows(
            match_id=int(match_id),
            rows=rows,
            bookmaker=bookmaker,
            now=now_dt,
            kickoff_at=kickoff,
            max_age_hours=max_age_hours,
        )
    finally:
        db.close()


def resolve_forward_odds_status_from_rows(
    *,
    match_id: int,
    rows: list,
    bookmaker: str = BOOKMAKER,
    now: datetime | None = None,
    kickoff_at: datetime | None = None,
    max_age_hours: int = 24,
) -> dict:
    if bookmaker != BOOKMAKER:
        raise ValueError("forward odds status supports 1xBet only")

    now_dt = as_aware_utc(now) or datetime.now(timezone.utc)
    kickoff = as_aware_utc(kickoff_at)
    book_rows = [r for r in rows if getattr(r, "bookmaker", None) == bookmaker]
    snapshots = [as_aware_utc(getattr(r, "fetched_at", None)) for r in book_rows]
    snapshots = [s for s in snapshots if s is not None]
    latest = max(snapshots, default=None)
    age_hours = None if latest is None else round((now_dt - latest).total_seconds() / 3600.0, 4)
    is_pre_kickoff = bool(latest and (kickoff is None or latest < kickoff))

    if kickoff is not None and kickoff <= now_dt:
        status = POST_KICKOFF_BLOCKED
    elif not book_rows:
        status = NO_1XBET_ODDS
    elif latest is None:
        status = ODDS_SNAPSHOT_AT_MISSING
    elif kickoff is not None and latest >= kickoff:
        status = ODDS_NOT_PRE_KICKOFF
    elif age_hours is not None and age_hours > max_age_hours:
        status = ODDS_STALE
    else:
        status = OK

    return {
        "match_id": int(match_id),
        "bookmaker": bookmaker,
        "odds_available": bool(book_rows),
        "market_count": len(book_rows),
        "odds_snapshot_at": latest.isoformat() if latest else None,
        "is_pre_kickoff": is_pre_kickoff,
        "age_hours": age_hours,
        "status": status,
        "reason": None if status == OK else status,
    }
