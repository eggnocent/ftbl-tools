"""Explicit conversions between event time and data-availability time.

``Match.match_date`` is stored as Asia/Jakarta wall time without tzinfo, while
scrape/ingestion timestamps are UTC wall time without tzinfo.  Point-in-time
guards must convert the kickoff before comparing those two timestamp families.
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo


WIB = ZoneInfo("Asia/Jakarta")


def utc_naive(value: datetime | str | None) -> datetime | None:
    """Observation timestamps: naive means UTC; offsets are converted, never dropped."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def wib_naive_to_utc_naive(value: datetime) -> datetime:
    """Convert the DB kickoff contract to the UTC-naive availability contract."""
    if value.tzinfo is None:
        aware = value.replace(tzinfo=WIB)
    else:
        aware = value
    return aware.astimezone(timezone.utc).replace(tzinfo=None)


def availability_cutoff_utc(
    kickoff_wib_naive: datetime | None,
    *,
    now_utc: datetime | None = None,
) -> datetime:
    """Return the latest UTC instant data may have been available for a run."""
    current = now_utc or datetime.now(timezone.utc).replace(tzinfo=None)
    if kickoff_wib_naive is None:
        return current
    return min(wib_naive_to_utc_naive(kickoff_wib_naive), current)


def now_wib_naive() -> datetime:
    """Return current event time in the database's WIB-naive contract."""
    return datetime.now(WIB).replace(tzinfo=None)


def event_cutoff_wib(
    kickoff_wib_naive: datetime | None,
    *,
    now_wib: datetime | None = None,
) -> datetime:
    """Return the latest event timestamp admissible for match-history reads."""
    current = now_wib or now_wib_naive()
    return min(kickoff_wib_naive, current) if kickoff_wib_naive else current


__all__ = (
    "WIB",
    "availability_cutoff_utc",
    "event_cutoff_wib",
    "now_wib_naive",
    "wib_naive_to_utc_naive",
)
