"""Batch backfill FotMob match IDs for Tier-A leagues.

This mirrors the Tier-B batch wrapper and uses the same safety rule: write only
AUTO_VERIFIED exact team-ID + kickoff-proximity matches.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from backend.models.database import SessionLocal, init_db
from backend.scraper.espn import TIER_A_LEAGUES
from backend.tools.backfill_fotmob_match_ids_from_league_page import (
    FOTMOB_LEAGUE_IDS,
    backfill_from_league_page,
    fetch_fotmob_available_seasons,
)
from backend.tools.backfill_fotmob_match_ids_tier_b import _select_seasons


def run_tier_a_batch(
    *,
    leagues: list[str] | None = None,
    from_date: str | None = "2026-08-01",
    to_date: str | None = None,
    seasons: list[str] | None = None,
    apply: bool = False,
    max_date_diff_hours: float = 36.0,
    limit_leagues: int | None = None,
    limit_matches: int | None = None,
    stop_on_error: bool = False,
) -> dict[str, Any]:
    selected_leagues = list(leagues or TIER_A_LEAGUES)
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
    print("Tier-A FotMob match ID batch:")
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
    print("league | season | fixtures | scanned | already | auto | missing | ambiguous | reversed | team_map_required | written")
    for run in result["runs"][:top]:
        print(
            f"{run.get('league')} | {run.get('season')} | {run.get('fotmob_fixture_count')} | "
            f"{run.get('local_matches_scanned')} | {run.get('already_mapped')} | "
            f"{run.get('auto_verified')} | {run.get('missing')} | {run.get('ambiguous')} | "
            f"{run.get('reversed')} | {run.get('team_mapping_required')} | {run.get('written')}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill FotMob match IDs for Tier-A leagues")
    parser.add_argument("--apply", action="store_true", help="Write AUTO_VERIFIED rows; default is dry-run")
    parser.add_argument("--from-date", default="2026-08-01")
    parser.add_argument("--to-date")
    parser.add_argument("--season", action="append", dest="seasons")
    parser.add_argument("--league", action="append", dest="leagues")
    parser.add_argument("--limit-leagues", type=int)
    parser.add_argument("--limit-matches", type=int)
    parser.add_argument("--max-date-diff-hours", type=float, default=36.0)
    parser.add_argument("--stop-on-error", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--top", type=int, default=30)
    args = parser.parse_args()
    init_db()
    result = run_tier_a_batch(
        leagues=args.leagues,
        from_date=args.from_date,
        to_date=args.to_date,
        seasons=args.seasons,
        apply=args.apply,
        max_date_diff_hours=args.max_date_diff_hours,
        limit_leagues=args.limit_leagues,
        limit_matches=args.limit_matches,
        stop_on_error=args.stop_on_error,
    )
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        _print_summary(result, args.top)


if __name__ == "__main__":
    main()
