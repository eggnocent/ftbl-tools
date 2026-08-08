"""Batch backfill FotMob match IDs for Tier-B leagues.

This wraps ``backfill_fotmob_match_ids_from_league_page`` and keeps the same
safety rule: only AUTO_VERIFIED exact team-ID + date matches are written.
Default mode is dry-run.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from typing import Any

from backend.models.database import SessionLocal, init_db
from backend.scraper.espn import TIER_B_LEAGUES
from backend.tools.backfill_fotmob_match_ids_from_league_page import (
    FOTMOB_LEAGUE_IDS,
    backfill_from_league_page,
    fetch_fotmob_available_seasons,
)


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%d")


def _candidate_years(from_date: str | None, to_date: str | None) -> set[int]:
    start = _parse_date(from_date)
    end = _parse_date(to_date)
    if start is None and end is None:
        return {datetime.utcnow().year - 1, datetime.utcnow().year, datetime.utcnow().year + 1}
    if start is None:
        start = end
    if end is None:
        end = start
    assert start is not None and end is not None
    years = set(range(start.year - 1, end.year + 2))
    return years


def _season_years(season: str) -> set[int]:
    return {int(item) for item in re.findall(r"\d{4}", season)}


def _select_seasons(
    available: list[str],
    *,
    from_date: str | None,
    to_date: str | None,
    explicit_seasons: list[str] | None,
) -> list[str]:
    if explicit_seasons:
        return [item for item in explicit_seasons if item in set(available)]
    years = _candidate_years(from_date, to_date)
    selected = [season for season in available if _season_years(season) & years]
    # Keep FotMob's order (usually latest first), but avoid very old history.
    return selected[:4]


def run_tier_b_batch(
    *,
    leagues: list[str] | None = None,
    from_date: str | None = "2026-01-01",
    to_date: str | None = None,
    seasons: list[str] | None = None,
    apply: bool = False,
    max_date_diff_hours: float = 36.0,
    limit_leagues: int | None = None,
    limit_matches: int | None = None,
    stop_on_error: bool = False,
) -> dict[str, Any]:
    selected_leagues = list(leagues or TIER_B_LEAGUES)
    if limit_leagues is not None:
        selected_leagues = selected_leagues[: max(0, int(limit_leagues))]

    db = SessionLocal()
    summaries: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    try:
        for league in selected_leagues:
            if league not in FOTMOB_LEAGUE_IDS:
                err = {"league": league, "error": "MISSING_FOTMOB_LEAGUE_ID"}
                errors.append(err)
                if stop_on_error:
                    break
                continue
            try:
                available = fetch_fotmob_available_seasons(league_name=league)
                selected_seasons = _select_seasons(
                    available,
                    from_date=from_date,
                    to_date=to_date,
                    explicit_seasons=seasons,
                )
                if not selected_seasons:
                    selected_seasons = [None]  # type: ignore[list-item]
                for season in selected_seasons:
                    summary = backfill_from_league_page(
                        league_name=league,
                        season=season,
                        from_date=from_date,
                        to_date=to_date,
                        max_date_diff_hours=max_date_diff_hours,
                        apply=apply,
                        limit=limit_matches,
                        db=db,
                    )
                    summary["available_seasons"] = available[:8]
                    summaries.append(summary)
            except Exception as exc:
                db.rollback()
                err = {"league": league, "error": str(exc)}
                errors.append(err)
                if stop_on_error:
                    break
        return {
            "mode": "apply" if apply else "dry_run",
            "league_count": len(selected_leagues),
            "season_runs": len(summaries),
            "written": sum(int(s.get("written") or 0) for s in summaries),
            "auto_verified": sum(int(s.get("auto_verified") or 0) for s in summaries),
            "already_mapped": sum(int(s.get("already_mapped") or 0) for s in summaries),
            "missing": sum(int(s.get("missing") or 0) for s in summaries),
            "ambiguous": sum(int(s.get("ambiguous") or 0) for s in summaries),
            "reversed": sum(int(s.get("reversed") or 0) for s in summaries),
            "team_mapping_required": sum(int(s.get("team_mapping_required") or 0) for s in summaries),
            "errors": errors,
            "runs": summaries,
        }
    finally:
        db.close()


def _print_summary(result: dict[str, Any], top: int) -> None:
    print("Tier-B FotMob match ID batch:")
    for key in (
        "mode",
        "league_count",
        "season_runs",
        "written",
        "auto_verified",
        "already_mapped",
        "missing",
        "ambiguous",
        "reversed",
        "team_mapping_required",
    ):
        print(f"- {key}: {result[key]}")
    if result["errors"]:
        print("- errors:")
        for err in result["errors"]:
            print(f"  - {err['league']}: {err['error']}")
    print("")
    print("Top season runs:")
    print("league | season | fixtures | scanned | already | auto | missing | ambiguous | reversed | written")
    for run in result["runs"][:top]:
        print(
            f"{run.get('league')} | {run.get('season')} | {run.get('fotmob_fixture_count')} | "
            f"{run.get('scanned_matches')} | {run.get('already_mapped')} | {run.get('auto_verified')} | "
            f"{run.get('missing')} | {run.get('ambiguous')} | {run.get('reversed')} | {run.get('written')}"
        )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Batch backfill FotMob match IDs for Tier-B leagues")
    parser.add_argument("--league", action="append", help="Specific Tier-B league; may be repeated")
    parser.add_argument("--from-date", default="2026-01-01")
    parser.add_argument("--to-date")
    parser.add_argument("--season", action="append", help="Explicit FotMob season(s), e.g. 2026 or 2026/2027")
    parser.add_argument("--max-date-diff-hours", type=float, default=36.0)
    parser.add_argument("--limit-leagues", type=int)
    parser.add_argument("--limit-matches", type=int)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--stop-on-error", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--top", type=int, default=60)
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    init_db()
    result = run_tier_b_batch(
        leagues=args.league,
        from_date=args.from_date,
        to_date=args.to_date,
        seasons=args.season,
        apply=bool(args.apply),
        max_date_diff_hours=float(args.max_date_diff_hours),
        limit_leagues=args.limit_leagues,
        limit_matches=args.limit_matches,
        stop_on_error=bool(args.stop_on_error),
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_summary(result, top=int(args.top))


if __name__ == "__main__":
    main()
