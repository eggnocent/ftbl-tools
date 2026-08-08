"""Backfill FotMob match IDs from a league overview page.

This is the cheap path for a full league window: fetch one FotMob league page,
parse ``__NEXT_DATA__.props.pageProps.fixtures.allMatches``, then match local
matches by verified FotMob home/away team IDs plus kickoff proximity.

Default mode is dry-run. Use ``--apply`` to write AUTO_VERIFIED rows.
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import requests

from backend.models.database import Match, MatchProviderId, SessionLocal, TeamProviderId, init_db
from backend.services.match_identity_service import MatchIdentityService
from backend.services.team_identity_service import VERIFIED_STATUSES


FOTMOB_LEAGUE_IDS: dict[str, int] = {
    # Minimal verified set. The CLI also accepts --fotmob-league-id for any
    # league not listed here.
    "Premier League": 47,
    "Championship": 48,
    "League One": 108,
    "League Two": 109,
    "La Liga": 87,
    "Serie A": 55,
    "Bundesliga": 54,
    "2. Bundesliga": 146,
    "Ligue 1": 53,
    "Eredivisie": 57,
    "Primeira Liga": 61,
    "Pro League": 40,
    "Süper Lig": 71,
    "Russian Premier League": 63,
    "Scottish Premiership": 64,
    "Brasileirão Série A": 268,
    "MLS": 130,
    "La Liga 2": 140,
    "Ligue 2": 110,
    "Serie B": 86,
    "Eerste Divisie": 111,
    "HNL": 252,
    "Swiss Super League": 69,
    "Romanian Superliga": 189,
    "Israeli Premier League": 127,
    "Qatar Stars League": 535,
    "Arabian Gulf League": 538,
    "Fortuna Liga": 122,
    "SuperLiga": 182,
    "J1 League": 223,
    "K League 1": 9080,
    "Saudi Pro League": 536,
    "Brasileirão Série B": 8814,
    "Chilean Primera División": 273,
    "Chinese Super League": 120,
    "LigaPro Ecuador": 246,
    "ISL": 9478,
    "Liga 1 Peru": 131,
    "Venezuelan Primera División": 339,
    "Liga 1": 8983,
    "Allsvenskan": 67,
    "Austrian Bundesliga": 38,
    "Super League": 135,
    "Danish Superliga": 46,
    "Eliteserien": 59,
    "Ekstraklasa": 196,
    "A-League Men": 113,
    "Thai League 1": 8984,
    "Egyptian Premier League": 519,
    "Liga BetPlay": 274,
    "Liga Profesional": 112,
}

_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0"
_NEXT_RE = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>')


@dataclass(frozen=True)
class FotMobLeagueFixture:
    provider_match_id: str
    home_fotmob_team_id: str
    away_fotmob_team_id: str
    home_name: str
    away_name: str
    utc_time: str
    page_url: str | None
    round_name: str | None

    @property
    def provider_match_name(self) -> str:
        return f"{self.home_name} v {self.away_name}"


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%d")


def _slug(value: str) -> str:
    text = value.casefold()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-") or "league"


def _fotmob_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _date_diff_hours(local_kickoff: datetime | None, fotmob_utc_time: str | None) -> float | None:
    """Return nearest hour diff while tolerating UTC/local storage drift.

    Some local rows are stored in local time while FotMob provides UTC. We mirror
    the existing match identity logic by considering 0h, +7h, and -7h offsets.
    """
    fotmob_dt = _fotmob_datetime(fotmob_utc_time)
    if not local_kickoff or not fotmob_dt:
        return None
    local = local_kickoff.replace(tzinfo=None)
    offsets = (timedelta(hours=0), timedelta(hours=7), timedelta(hours=-7))
    return round(min(abs((fotmob_dt + offset - local).total_seconds()) / 3600 for offset in offsets), 2)


def fetch_fotmob_league_fixtures(
    *,
    league_name: str,
    fotmob_league_id: int | None = None,
    url: str | None = None,
    season: str | None = None,
) -> list[FotMobLeagueFixture]:
    league_id = int(fotmob_league_id or FOTMOB_LEAGUE_IDS[league_name])
    page_url = url or f"https://www.fotmob.com/leagues/{league_id}/overview/{_slug(league_name)}"
    if season and url is None:
        page_url = f"{page_url}?season={requests.utils.quote(str(season), safe='')}"
    response = requests.get(page_url, headers={"User-Agent": _UA}, timeout=30)
    response.raise_for_status()
    match = _NEXT_RE.search(response.text)
    if not match:
        raise ValueError(f"FotMob __NEXT_DATA__ not found for {page_url}")
    data = json.loads(match.group(1))
    page_props = data.get("props", {}).get("pageProps", {})
    raw_fixtures = ((page_props.get("fixtures") or {}).get("allMatches") or [])

    fixtures: list[FotMobLeagueFixture] = []
    for item in raw_fixtures:
        if not isinstance(item, dict) or item.get("id") in (None, ""):
            continue
        home = item.get("home") or {}
        away = item.get("away") or {}
        status = item.get("status") or {}
        if home.get("id") in (None, "") or away.get("id") in (None, ""):
            continue
        fixtures.append(FotMobLeagueFixture(
            provider_match_id=str(item["id"]),
            home_fotmob_team_id=str(home["id"]),
            away_fotmob_team_id=str(away["id"]),
            home_name=str(home.get("name") or home.get("shortName") or ""),
            away_name=str(away.get("name") or away.get("shortName") or ""),
            utc_time=str(status.get("utcTime") or ""),
            page_url=item.get("pageUrl"),
            round_name=str(item.get("roundName") or item.get("round") or "") or None,
        ))
    return fixtures


def fetch_fotmob_available_seasons(
    *,
    league_name: str,
    fotmob_league_id: int | None = None,
    url: str | None = None,
) -> list[str]:
    league_id = int(fotmob_league_id or FOTMOB_LEAGUE_IDS[league_name])
    page_url = url or f"https://www.fotmob.com/leagues/{league_id}/overview/{_slug(league_name)}"
    response = requests.get(page_url, headers={"User-Agent": _UA}, timeout=30)
    response.raise_for_status()
    match = _NEXT_RE.search(response.text)
    if not match:
        raise ValueError(f"FotMob __NEXT_DATA__ not found for {page_url}")
    data = json.loads(match.group(1))
    seasons = data.get("props", {}).get("pageProps", {}).get("allAvailableSeasons") or []
    return [str(item) for item in seasons if item]


def _existing_fotmob_match_ids(db) -> set[str]:
    return {
        str(row.match_id)
        for row in db.query(MatchProviderId.match_id).filter(
            MatchProviderId.provider == "fotmob",
            MatchProviderId.status.in_(VERIFIED_STATUSES),
        ).all()
    }


def _team_fotmob_id(db, canonical_team_id: int | None) -> str | None:
    if not canonical_team_id:
        return None
    row = db.query(TeamProviderId).filter(
        TeamProviderId.provider == "fotmob",
        TeamProviderId.canonical_team_id == int(canonical_team_id),
        TeamProviderId.status.in_(VERIFIED_STATUSES),
    ).first()
    return str(row.provider_team_id) if row else None


def _match_rows(
    db,
    *,
    league_name: str,
    from_date: datetime | None,
    to_date: datetime | None,
    limit: int | None,
) -> list[Match]:
    query = db.query(Match).filter(Match.league == league_name)
    if from_date:
        query = query.filter(Match.match_date >= from_date)
    if to_date:
        query = query.filter(Match.match_date <= to_date.replace(hour=23, minute=59, second=59))
    rows = query.order_by(Match.match_date.asc(), Match.id.asc()).all()
    if limit is not None:
        rows = rows[: max(0, int(limit))]
    return rows


def backfill_from_league_page(
    *,
    league_name: str,
    fotmob_league_id: int | None = None,
    url: str | None = None,
    season: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    max_date_diff_hours: float = 36.0,
    include_existing: bool = False,
    apply: bool = False,
    force: bool = False,
    limit: int | None = None,
    db=None,
) -> dict[str, Any]:
    own_session = db is None
    db = db or SessionLocal()
    try:
        fixtures = fetch_fotmob_league_fixtures(
            league_name=league_name,
            fotmob_league_id=fotmob_league_id,
            url=url,
            season=season,
        )
        by_team_pair: dict[tuple[str, str], list[FotMobLeagueFixture]] = {}
        for fixture in fixtures:
            by_team_pair.setdefault(
                (fixture.home_fotmob_team_id, fixture.away_fotmob_team_id),
                [],
            ).append(fixture)

        local_matches = _match_rows(
            db,
            league_name=league_name,
            from_date=_parse_date(from_date),
            to_date=_parse_date(to_date),
            limit=limit,
        )
        existing_match_ids = _existing_fotmob_match_ids(db)
        identity = MatchIdentityService(db)

        summary: dict[str, Any] = {
            "league": league_name,
            "fotmob_league_id": int(fotmob_league_id or FOTMOB_LEAGUE_IDS.get(league_name) or 0),
            "season": season,
            "mode": "apply" if apply else "dry_run",
            "fotmob_fixture_count": len(fixtures),
            "scanned_matches": len(local_matches),
            "already_mapped": 0,
            "team_mapping_required": 0,
            "auto_verified": 0,
            "ambiguous": 0,
            "reversed": 0,
            "missing": 0,
            "written": 0,
            "rows": [],
        }

        for match in local_matches:
            if not include_existing and str(match.id) in existing_match_ids:
                summary["already_mapped"] += 1
                continue
            home_fotmob = _team_fotmob_id(db, match.home_canonical_team_id)
            away_fotmob = _team_fotmob_id(db, match.away_canonical_team_id)
            if not home_fotmob or not away_fotmob:
                summary["team_mapping_required"] += 1
                summary["rows"].append({
                    "match_id": str(match.id),
                    "kickoff": match.match_date.isoformat() if match.match_date else None,
                    "home": match.home_team,
                    "away": match.away_team,
                    "status": "TEAM_MAPPING_REQUIRED",
                    "home_fotmob_team_id": home_fotmob,
                    "away_fotmob_team_id": away_fotmob,
                })
                continue

            candidates: list[tuple[float, str, FotMobLeagueFixture]] = []
            for orientation, pair in (
                ("exact", (home_fotmob, away_fotmob)),
                ("reversed", (away_fotmob, home_fotmob)),
            ):
                for fixture in by_team_pair.get(pair, []):
                    hours = _date_diff_hours(match.match_date, fixture.utc_time)
                    if hours is not None and hours <= max_date_diff_hours:
                        candidates.append((hours, orientation, fixture))

            if not candidates:
                summary["missing"] += 1
                summary["rows"].append({
                    "match_id": str(match.id),
                    "kickoff": match.match_date.isoformat() if match.match_date else None,
                    "home": match.home_team,
                    "away": match.away_team,
                    "status": "MISSING",
                    "home_fotmob_team_id": home_fotmob,
                    "away_fotmob_team_id": away_fotmob,
                })
                continue

            candidates.sort(key=lambda item: (item[0], item[2].provider_match_id))
            best_hours, orientation, fixture = candidates[0]
            row_info = {
                "match_id": str(match.id),
                "kickoff": match.match_date.isoformat() if match.match_date else None,
                "home": match.home_team,
                "away": match.away_team,
                "candidate_fotmob_match_id": fixture.provider_match_id,
                "candidate_name": fixture.provider_match_name,
                "date_diff_hours": best_hours,
                "orientation": orientation,
                "fotmob_kickoff_utc": fixture.utc_time,
                "status": "AUTO_VERIFIED" if len(candidates) == 1 and orientation == "exact" else "CANDIDATE",
                "reason": "EXACT_TEAM_IDS_AND_DATE_FROM_LEAGUE_PAGE" if orientation == "exact" else "HOME_AWAY_REVERSED_NEEDS_REVIEW",
            }
            if len(candidates) > 1:
                row_info["status"] = "CANDIDATE"
                row_info["reason"] = "AMBIGUOUS_MULTIPLE_LEAGUE_PAGE_FIXTURES"
                summary["ambiguous"] += 1
            elif orientation == "reversed":
                summary["reversed"] += 1
            else:
                summary["auto_verified"] += 1

            if apply and row_info["status"] == "AUTO_VERIFIED":
                try:
                    saved = identity.upsert_match_provider_id(
                        match_id=match.id,
                        provider="fotmob",
                        provider_match_id=fixture.provider_match_id,
                        provider_match_name=fixture.provider_match_name,
                        provider_match_url=f"https://www.fotmob.com{fixture.page_url}" if fixture.page_url else None,
                        confidence=1.0,
                        status="AUTO_VERIFIED",
                        source="fotmob_league_page_fixture_exact_v1",
                        force=force,
                    )
                    if saved.provider_match_id == fixture.provider_match_id:
                        summary["written"] += 1
                    row_info["write_status"] = "WROTE"
                except ValueError as exc:
                    # A single duplicate provider_match_id should not abort a
                    # whole league-season batch. Keep the conflict visible and
                    # continue with the remaining exact matches.
                    row_info["write_status"] = "SKIPPED_CONFLICT"
                    row_info["error"] = str(exc)
                    summary["ambiguous"] += 1
            else:
                row_info["write_status"] = "DRY_RUN" if not apply else "SKIPPED_NOT_AUTO_VERIFIED"
            summary["rows"].append(row_info)

        if apply:
            db.commit()
        else:
            db.rollback()
        return summary
    except Exception:
        db.rollback()
        raise
    finally:
        if own_session:
            db.close()


def _print_summary(summary: dict[str, Any], top: int) -> None:
    print("Backfill FotMob match IDs from league page:")
    for key in (
        "league",
        "fotmob_league_id",
        "season",
        "mode",
        "fotmob_fixture_count",
        "scanned_matches",
        "already_mapped",
        "team_mapping_required",
        "auto_verified",
        "ambiguous",
        "reversed",
        "missing",
        "written",
    ):
        print(f"- {key}: {summary[key]}")
    print("")
    print("Top rows:")
    print("match_id | kickoff | home | away | candidate | status | reason | diff_h | write_status")
    for row in summary["rows"][:top]:
        print(
            f"{row.get('match_id')} | {row.get('kickoff')} | {row.get('home')} | {row.get('away')} | "
            f"{row.get('candidate_fotmob_match_id')} | {row.get('status')} | {row.get('reason')} | "
            f"{row.get('date_diff_hours')} | {row.get('write_status')}"
        )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Backfill FotMob match IDs from one league page")
    parser.add_argument("--league", required=True, help="Local league name, e.g. 'J1 League'")
    parser.add_argument("--fotmob-league-id", type=int, help="FotMob league ID; optional for known leagues")
    parser.add_argument("--url", help="Explicit FotMob league overview URL")
    parser.add_argument("--season", help="FotMob season query value, e.g. 2026 or 2026/2027")
    parser.add_argument("--from-date", help="YYYY-MM-DD")
    parser.add_argument("--to-date", help="YYYY-MM-DD")
    parser.add_argument("--max-date-diff-hours", type=float, default=36.0)
    parser.add_argument("--include-existing", action="store_true")
    parser.add_argument("--apply", action="store_true", help="Write AUTO_VERIFIED mappings")
    parser.add_argument("--force", action="store_true", help="Allow replacing weaker existing mappings")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--top", type=int, default=40)
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    init_db()
    if not args.fotmob_league_id and not args.url and args.league not in FOTMOB_LEAGUE_IDS:
        raise SystemExit(f"unknown FotMob league id for {args.league!r}; pass --fotmob-league-id or --url")
    summary = backfill_from_league_page(
        league_name=args.league,
        fotmob_league_id=args.fotmob_league_id,
        url=args.url,
        season=args.season,
        from_date=args.from_date,
        to_date=args.to_date,
        max_date_diff_hours=args.max_date_diff_hours,
        include_existing=args.include_existing,
        apply=bool(args.apply),
        force=bool(args.force),
        limit=args.limit,
    )
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        _print_summary(summary, top=int(args.top))


if __name__ == "__main__":
    main()
