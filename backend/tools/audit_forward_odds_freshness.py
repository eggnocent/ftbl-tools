"""
Audit forward 1xBet odds freshness — Phase 18.5.

Manual CLI audit only. Reads scheduled matches and MatchOdds, reports whether
the latest 1xBet odds snapshot is usable for forward freeze capture. No DB
writes, no LLM, no production market selection.
"""
from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"
_STALE_HOURS = 24.0

NO_1XBET_ODDS = "NO_1XBET_ODDS"
ODDS_NOT_PRE_KICKOFF = "ODDS_NOT_PRE_KICKOFF"
ODDS_STALE = "ODDS_STALE"
ODDS_SNAPSHOT_AT_MISSING = "ODDS_SNAPSHOT_AT_MISSING"
POST_KICKOFF_BLOCKED = "POST_KICKOFF_BLOCKED"


def _as_aware_utc(v) -> datetime | None:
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


def _match_row(match, odds_rows: list, now: datetime, bookmaker: str) -> dict:
    kickoff = _as_aware_utc(getattr(match, "match_date", None))
    fixture = f"{match.home_team} vs {match.away_team}"
    rows = [r for r in odds_rows if r.bookmaker == bookmaker]
    if kickoff is not None and kickoff <= now:
        latest = max((r.fetched_at for r in rows if r.fetched_at is not None), default=None)
        latest_dt = _as_aware_utc(latest)
        age_hours = round((now - latest_dt).total_seconds() / 3600.0, 4) if latest_dt else None
        return {
            "match_id": match.id,
            "fixture": fixture,
            "kickoff_at": kickoff.isoformat(),
            "odds_available": bool(rows),
            "bookmaker": bookmaker,
            "odds_snapshot_at": latest_dt.isoformat() if latest_dt else None,
            "is_pre_kickoff": bool(latest_dt and latest_dt < kickoff),
            "age_hours": age_hours,
            "market_count": len(rows),
            "status": POST_KICKOFF_BLOCKED,
        }
    if not rows:
        return {
            "match_id": match.id,
            "fixture": fixture,
            "kickoff_at": kickoff.isoformat() if kickoff else None,
            "odds_available": False,
            "bookmaker": bookmaker,
            "odds_snapshot_at": None,
            "is_pre_kickoff": False,
            "age_hours": None,
            "market_count": 0,
            "status": NO_1XBET_ODDS,
        }

    latest = max((r.fetched_at for r in rows if r.fetched_at is not None), default=None)
    if latest is None:
        status = ODDS_SNAPSHOT_AT_MISSING
        latest_dt = None
        age_hours = None
        is_pre_kickoff = False
    else:
        latest_dt = _as_aware_utc(latest)
        age_hours = round((now - latest_dt).total_seconds() / 3600.0, 4) if latest_dt else None
        is_pre_kickoff = bool(latest_dt and (kickoff is None or latest_dt < kickoff))
        if latest_dt is None:
            status = ODDS_SNAPSHOT_AT_MISSING
        elif kickoff is not None and latest_dt >= kickoff:
            status = ODDS_NOT_PRE_KICKOFF
        elif age_hours is not None and age_hours > _STALE_HOURS:
            status = ODDS_STALE
        else:
            status = "OK"

    return {
        "match_id": match.id,
        "fixture": fixture,
        "kickoff_at": kickoff.isoformat() if kickoff else None,
        "odds_available": True,
        "bookmaker": bookmaker,
        "odds_snapshot_at": latest_dt.isoformat() if latest_dt else None,
        "is_pre_kickoff": is_pre_kickoff,
        "age_hours": age_hours,
        "market_count": len(rows),
        "status": status,
    }


def _resolve_matches(db, match_ids: list[int] | None, from_now: bool,
                     hours_ahead: float, now: datetime):
    from backend.models.database import Match

    q = db.query(Match)
    if match_ids:
        return q.filter(Match.id.in_(match_ids)).all()
    if from_now:
        start = now.replace(tzinfo=None)
        end = (now + timedelta(hours=hours_ahead)).replace(tzinfo=None)
        return q.filter(Match.match_date != None, Match.match_date > start, Match.match_date <= end).all()  # noqa: E711
    return q.all()


def run(match_ids: list[int] | None = None, from_now: bool = False,
        hours_ahead: float = 72.0, odds_bookmaker: str = _BOOKMAKER,
        output_json: str | None = None, now: datetime | None = None) -> dict:
    if odds_bookmaker != _BOOKMAKER:
        raise ValueError("forward odds freshness audit supports 1xBet only")

    from backend.models.database import MatchOdds, SessionLocal, init_db

    init_db()
    now = _as_aware_utc(now) or datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        matches = _resolve_matches(db, match_ids, from_now, hours_ahead, now)
        rows_by_match: dict[int, list] = {}
        for r in db.query(MatchOdds).all():
            rows_by_match.setdefault(int(r.match_id), []).append(r)
        audits = [
            _match_row(m, rows_by_match.get(int(m.id), []), now, odds_bookmaker)
            for m in matches
        ]
    finally:
        db.close()

    status_counts: dict[str, int] = {}
    for row in audits:
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1
    for status in (
        "OK",
        NO_1XBET_ODDS,
        ODDS_NOT_PRE_KICKOFF,
        ODDS_STALE,
        ODDS_SNAPSHOT_AT_MISSING,
        POST_KICKOFF_BLOCKED,
    ):
        status_counts.setdefault(status, 0)

    out = {
        "tool": "audit_forward_odds_freshness",
        "bookmaker": odds_bookmaker,
        "from_now": from_now,
        "hours_ahead": hours_ahead,
        "scanned": len(audits),
        "summary": status_counts,
        "matches": audits,
        "recommended_action": "REFRESH_1XBET_ODDS_MANUALLY_BEFORE_FREEZE",
        "command_hint": "POST /api/scrape/match/{match_id}/odds",
        "used_for_final_prediction": False,
        "production_write": False,
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[odds-freshness] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    s = out["summary"]
    print(f"\n{'='*70}")
    print("Forward Odds Freshness Audit — Phase 18.5")
    print(f"{'='*70}")
    print(f"  scanned={out['scanned']} bookmaker={out['bookmaker']}")
    print(f"  OK={s['OK']}  NO_1XBET_ODDS={s[NO_1XBET_ODDS]}  "
          f"ODDS_NOT_PRE_KICKOFF={s[ODDS_NOT_PRE_KICKOFF]}  "
          f"ODDS_STALE={s[ODDS_STALE]}  "
          f"ODDS_SNAPSHOT_AT_MISSING={s[ODDS_SNAPSHOT_AT_MISSING]}  "
          f"POST_KICKOFF_BLOCKED={s[POST_KICKOFF_BLOCKED]}")
    print(f"  recommended_action={out['recommended_action']}")
    print(f"  command_hint={out['command_hint']}")
    print(f"{'='*70}\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Audit forward 1xBet odds freshness")
    ap.add_argument("--match-ids", default=None, help="Comma-separated match IDs")
    ap.add_argument("--from-now", action="store_true")
    ap.add_argument("--hours-ahead", type=float, default=72.0)
    ap.add_argument("--odds-bookmaker", default=_BOOKMAKER)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    ids = [int(x.strip()) for x in args.match_ids.split(",")] if args.match_ids else None
    out = run(match_ids=ids, from_now=args.from_now, hours_ahead=args.hours_ahead,
              odds_bookmaker=args.odds_bookmaker, output_json=args.output_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
