"""Merge duplicate local matches that point to the same FotMob fixture.

Use this after league-page FotMob match-ID backfill. If a local match is still
missing a FotMob match ID, but exact home/away FotMob team IDs + date resolve to
a FotMob fixture already mapped to another local match, the missing row is a
duplicate of the mapped row.

Default mode is dry-run. The merge guard is intentionally strict:
- same local league
- same home/away canonical team IDs
- kickoff difference <= max-date-diff-hours
- scores do not conflict
- survivor is the row already owning the FotMob match ID
"""

from __future__ import annotations

import argparse
from datetime import datetime
from typing import Any

from backend.models.database import Match, MatchProviderId, SessionLocal, TeamProviderId, init_db
from backend.scraper.espn import TIER_B_LEAGUES
from backend.tools.backfill_fotmob_match_ids_from_league_page import (
    FOTMOB_LEAGUE_IDS,
    _date_diff_hours,
    fetch_fotmob_league_fixtures,
)
from backend.tools.backfill_fotmob_match_ids_tier_b import _select_seasons
from backend.tools.backfill_fotmob_match_ids_from_league_page import fetch_fotmob_available_seasons
from backend.tools.dedupe_duplicate_matches import _merge_refs


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%d")


def _score_compatible(left: Match, right: Match) -> bool:
    left_score = (left.home_score, left.away_score)
    right_score = (right.home_score, right.away_score)
    if None in left_score or None in right_score:
        return True
    return left_score == right_score


def _team_fotmob_id(db, canonical_team_id: int | None) -> str | None:
    if not canonical_team_id:
        return None
    row = db.query(TeamProviderId).filter_by(
        provider="fotmob",
        canonical_team_id=int(canonical_team_id),
    ).first()
    return str(row.provider_team_id) if row else None


def _local_matches(db, league: str, from_date: datetime | None, to_date: datetime | None) -> list[Match]:
    query = db.query(Match).filter(Match.league == league)
    if from_date:
        query = query.filter(Match.match_date >= from_date)
    if to_date:
        query = query.filter(Match.match_date <= to_date.replace(hour=23, minute=59, second=59))
    return query.order_by(Match.match_date.asc(), Match.id.asc()).all()


def find_duplicate_pairs(
    db,
    *,
    league: str,
    from_date: str | None,
    to_date: str | None,
    max_date_diff_hours: float,
) -> list[dict[str, Any]]:
    available = fetch_fotmob_available_seasons(league_name=league)
    seasons = _select_seasons(available, from_date=from_date, to_date=to_date, explicit_seasons=None)
    fixture_maps: list[dict[tuple[str, str], list[tuple[str, Any]]]] = []
    for season in seasons:
        fixtures = fetch_fotmob_league_fixtures(league_name=league, season=season)
        by_pair: dict[tuple[str, str], list[tuple[str, Any]]] = {}
        for fixture in fixtures:
            by_pair.setdefault(
                (fixture.home_fotmob_team_id, fixture.away_fotmob_team_id),
                [],
            ).append((season, fixture))
        fixture_maps.append(by_pair)

    all_fotmob_rows = {
        str(row.match_id): row
        for row in db.query(MatchProviderId).filter(MatchProviderId.provider == "fotmob").all()
    }
    provider_owner = {
        str(row.provider_match_id): row
        for row in db.query(MatchProviderId).filter(MatchProviderId.provider == "fotmob").all()
    }

    pairs: list[dict[str, Any]] = []
    for match in _local_matches(db, league, _parse_date(from_date), _parse_date(to_date)):
        if str(match.id) in all_fotmob_rows:
            continue
        home_fotmob = _team_fotmob_id(db, match.home_canonical_team_id)
        away_fotmob = _team_fotmob_id(db, match.away_canonical_team_id)
        if not home_fotmob or not away_fotmob:
            continue

        candidates: list[tuple[float, str, Any]] = []
        for fixture_map in fixture_maps:
            for season, fixture in fixture_map.get((home_fotmob, away_fotmob), []):
                hours = _date_diff_hours(match.match_date, fixture.utc_time)
                if hours is not None and hours <= max_date_diff_hours:
                    candidates.append((hours, season, fixture))
        if not candidates:
            continue
        candidates.sort(key=lambda item: (item[0], item[2].provider_match_id))
        hours, season, fixture = candidates[0]
        owner_row = provider_owner.get(fixture.provider_match_id)
        if not owner_row or str(owner_row.match_id) == str(match.id):
            continue
        survivor = db.query(Match).filter(Match.id == int(owner_row.match_id)).first()
        if not survivor:
            continue
        ok = (
            survivor.league == match.league
            and survivor.home_canonical_team_id == match.home_canonical_team_id
            and survivor.away_canonical_team_id == match.away_canonical_team_id
            and _score_compatible(match, survivor)
        )
        pairs.append({
            "league": league,
            "season": season,
            "loser_match_id": int(match.id),
            "survivor_match_id": int(survivor.id),
            "provider_match_id": fixture.provider_match_id,
            "date_diff_hours": hours,
            "safe": bool(ok),
            "reason": "SAFE_SAME_CANONICAL_SCORE_AND_FOTMOB_FIXTURE" if ok else "UNSAFE_GUARD_FAILED",
            "loser": {
                "kickoff": match.match_date.isoformat() if match.match_date else None,
                "home": match.home_team,
                "away": match.away_team,
                "score": [match.home_score, match.away_score],
            },
            "survivor": {
                "kickoff": survivor.match_date.isoformat() if survivor.match_date else None,
                "home": survivor.home_team,
                "away": survivor.away_team,
                "score": [survivor.home_score, survivor.away_score],
            },
        })
    return pairs


def run(
    *,
    leagues: list[str] | None = None,
    from_date: str | None = "2026-01-01",
    to_date: str | None = None,
    max_date_diff_hours: float = 36.0,
    apply: bool = False,
) -> dict[str, Any]:
    init_db()
    db = SessionLocal()
    selected = list(leagues or TIER_B_LEAGUES)
    result: dict[str, Any] = {
        "mode": "apply" if apply else "dry_run",
        "pairs": 0,
        "safe_pairs": 0,
        "merged": 0,
        "moved": 0,
        "dropped": 0,
        "unsafe_pairs": 0,
        "errors": [],
        "rows": [],
    }
    try:
        for league in selected:
            if league not in FOTMOB_LEAGUE_IDS:
                result["errors"].append({"league": league, "error": "MISSING_FOTMOB_LEAGUE_ID"})
                continue
            try:
                pairs = find_duplicate_pairs(
                    db,
                    league=league,
                    from_date=from_date,
                    to_date=to_date,
                    max_date_diff_hours=max_date_diff_hours,
                )
            except Exception as exc:
                result["errors"].append({"league": league, "error": str(exc)})
                continue
            for pair in pairs:
                result["pairs"] += 1
                result["rows"].append(pair)
                if not pair["safe"]:
                    result["unsafe_pairs"] += 1
                    continue
                result["safe_pairs"] += 1
                if not apply:
                    continue
                survivor = db.query(Match).filter(Match.id == int(pair["survivor_match_id"])).first()
                loser = db.query(Match).filter(Match.id == int(pair["loser_match_id"])).first()
                if not survivor or not loser:
                    continue
                moved, dropped = _merge_refs(db, loser, survivor)
                db.delete(loser)
                result["merged"] += 1
                result["moved"] += moved
                result["dropped"] += dropped
        if apply:
            db.commit()
        else:
            db.rollback()
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _print(result: dict[str, Any], top: int) -> None:
    print("Dedupe matches by FotMob fixture:")
    for key in ("mode", "pairs", "safe_pairs", "unsafe_pairs", "merged", "moved", "dropped"):
        print(f"- {key}: {result[key]}")
    if result["errors"]:
        print("- errors:")
        for err in result["errors"]:
            print(f"  - {err['league']}: {err['error']}")
    print("")
    print("Top rows:")
    print("league | loser | survivor | provider_match_id | safe | reason")
    for row in result["rows"][:top]:
        print(
            f"{row['league']} | {row['loser_match_id']} | {row['survivor_match_id']} | "
            f"{row['provider_match_id']} | {row['safe']} | {row['reason']}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Dedupe local matches that resolve to an existing FotMob fixture")
    parser.add_argument("--league", action="append")
    parser.add_argument("--from-date", default="2026-01-01")
    parser.add_argument("--to-date")
    parser.add_argument("--max-date-diff-hours", type=float, default=36.0)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--top", type=int, default=40)
    args = parser.parse_args()
    result = run(
        leagues=args.league,
        from_date=args.from_date,
        to_date=args.to_date,
        max_date_diff_hours=args.max_date_diff_hours,
        apply=bool(args.apply),
    )
    if args.json:
        import json
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print(result, top=int(args.top))


if __name__ == "__main__":
    main()
