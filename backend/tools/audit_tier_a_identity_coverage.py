"""Audit Tier A identity coverage for WhoScored/FotMob pipelines.

The match-detail pipeline is FotMob-first, while Tier A team statistics are
WhoScored-first.  This audit keeps those two identity layers visible before
running expensive provider scrapes.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from difflib import SequenceMatcher

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.models.database import Match, MatchProviderId, TeamCanonical, TeamProviderId, init_db, SessionLocal
from backend.scraper.espn import TIER_A_LEAGUES
from backend.services.team_identity_service import VERIFIED_STATUSES, normalize_team_name


@dataclass
class LeagueCoverage:
    league: str
    teams: int
    whoscored_team_ids: int
    fotmob_team_ids: int
    matches: int
    whoscored_match_ids: int
    fotmob_match_ids: int

    @property
    def missing_whoscored_team_ids(self) -> int:
        return self.teams - self.whoscored_team_ids

    @property
    def missing_fotmob_team_ids(self) -> int:
        return self.teams - self.fotmob_team_ids

    @property
    def missing_whoscored_match_ids(self) -> int:
        return self.matches - self.whoscored_match_ids

    @property
    def missing_fotmob_match_ids(self) -> int:
        return self.matches - self.fotmob_match_ids


def _match_query(db: Session, league: str, since: str | None):
    query = db.query(Match).filter(Match.league == league)
    if since:
        query = query.filter(Match.match_date >= since)
    return query


def _canonical_ids(matches: list[Match]) -> set[int]:
    ids: set[int] = set()
    for match in matches:
        if match.home_canonical_team_id:
            ids.add(int(match.home_canonical_team_id))
        if match.away_canonical_team_id:
            ids.add(int(match.away_canonical_team_id))
    return ids


def _team_provider_count(db: Session, canonical_ids: set[int], provider: str) -> int:
    if not canonical_ids:
        return 0
    return (
        db.query(TeamProviderId.canonical_team_id)
        .filter(
            TeamProviderId.provider == provider,
            TeamProviderId.status.in_(VERIFIED_STATUSES),
            TeamProviderId.canonical_team_id.in_(canonical_ids),
        )
        .distinct()
        .count()
    )


def _match_provider_count(db: Session, match_ids: list[str], provider: str) -> int:
    if not match_ids:
        return 0
    return (
        db.query(MatchProviderId.match_id)
        .filter(
            MatchProviderId.provider == provider,
            MatchProviderId.status.in_(VERIFIED_STATUSES),
            MatchProviderId.match_id.in_(match_ids),
        )
        .distinct()
        .count()
    )


def _missing_team_rows(db: Session, league: str, since: str | None) -> list[dict]:
    matches = _match_query(db, league, since).all()
    ids = _canonical_ids(matches)
    if not ids:
        return []
    teams = {
        int(team.id): team
        for team in db.query(TeamCanonical).filter(TeamCanonical.id.in_(ids)).all()
    }
    providers_by_team: dict[int, set[str]] = defaultdict(set)
    for row in db.query(TeamProviderId).filter(
        TeamProviderId.canonical_team_id.in_(ids),
        TeamProviderId.status.in_(VERIFIED_STATUSES),
    ):
        providers_by_team[int(row.canonical_team_id)].add(str(row.provider))
    out = []
    for cid in sorted(ids, key=lambda value: teams.get(value).canonical_name if teams.get(value) else ""):
        missing = [
            provider
            for provider in ("whoscored", "fotmob")
            if provider not in providers_by_team.get(cid, set())
        ]
        if missing:
            team = teams.get(cid)
            out.append({
                "league": league,
                "canonical_team_id": cid,
                "canonical_name": team.canonical_name if team else None,
                "missing": missing,
            })
    return out


def _coverage(db: Session, league: str, since: str | None) -> LeagueCoverage:
    matches = _match_query(db, league, since).all()
    canonical_ids = _canonical_ids(matches)
    match_ids = [str(match.id) for match in matches]
    return LeagueCoverage(
        league=league,
        teams=len(canonical_ids),
        whoscored_team_ids=_team_provider_count(db, canonical_ids, "whoscored"),
        fotmob_team_ids=_team_provider_count(db, canonical_ids, "fotmob"),
        matches=len(match_ids),
        whoscored_match_ids=_match_provider_count(db, match_ids, "whoscored"),
        fotmob_match_ids=_match_provider_count(db, match_ids, "fotmob"),
    )


def _duplicate_candidates(db: Session, leagues: list[str], since: str | None, threshold: float) -> list[dict]:
    ids: set[int] = set()
    league_by_id: dict[int, set[str]] = defaultdict(set)
    for league in leagues:
        for match in _match_query(db, league, since).all():
            for cid in (match.home_canonical_team_id, match.away_canonical_team_id):
                if cid:
                    ids.add(int(cid))
                    league_by_id[int(cid)].add(league)
    teams = sorted(
        db.query(TeamCanonical).filter(TeamCanonical.id.in_(ids or {-1})).all(),
        key=lambda team: normalize_team_name(team.canonical_name),
    )
    out: list[dict] = []
    for i, left in enumerate(teams):
        left_norm = normalize_team_name(left.canonical_name)
        if not left_norm:
            continue
        for right in teams[i + 1 :]:
            right_norm = normalize_team_name(right.canonical_name)
            if not right_norm:
                continue
            if left_norm[0] != right_norm[0]:
                continue
            score = SequenceMatcher(None, left_norm, right_norm).ratio()
            if score < threshold:
                continue
            provider_overlap = _provider_overlap(db, int(left.id), int(right.id))
            out.append({
                "left": {"id": int(left.id), "name": left.canonical_name, "leagues": sorted(league_by_id[int(left.id)])},
                "right": {"id": int(right.id), "name": right.canonical_name, "leagues": sorted(league_by_id[int(right.id)])},
                "similarity": round(score, 4),
                "provider_overlap": provider_overlap,
            })
    return out


def _provider_overlap(db: Session, left_id: int, right_id: int) -> dict[str, list[str]]:
    by_provider: dict[str, dict[int, set[str]]] = defaultdict(lambda: defaultdict(set))
    for row in db.query(TeamProviderId).filter(
        TeamProviderId.canonical_team_id.in_([left_id, right_id]),
        TeamProviderId.status.in_(VERIFIED_STATUSES),
    ):
        by_provider[str(row.provider)][int(row.canonical_team_id)].add(str(row.provider_team_id))
    return {
        provider: sorted(values.get(left_id, set()) & values.get(right_id, set()))
        for provider, values in by_provider.items()
        if values.get(left_id, set()) & values.get(right_id, set())
    }


def build_audit(
    db: Session,
    *,
    since: str | None = None,
    leagues: list[str] | None = None,
    duplicate_threshold: float = 0.88,
) -> dict:
    selected = leagues or list(TIER_A_LEAGUES)
    coverage = [_coverage(db, league, since) for league in selected]
    missing = []
    for league in selected:
        missing.extend(_missing_team_rows(db, league, since))
    return {
        "generated_for": {
            "tier": "A",
            "since": since,
            "leagues": selected,
            "date": date.today().isoformat(),
        },
        "coverage": [
            {
                **asdict(row),
                "missing_whoscored_team_ids": row.missing_whoscored_team_ids,
                "missing_fotmob_team_ids": row.missing_fotmob_team_ids,
                "missing_whoscored_match_ids": row.missing_whoscored_match_ids,
                "missing_fotmob_match_ids": row.missing_fotmob_match_ids,
            }
            for row in coverage
        ],
        "missing_team_provider_ids": missing,
        "duplicate_candidates": _duplicate_candidates(db, selected, since, duplicate_threshold),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit Tier A WhoScored/FotMob identity coverage")
    parser.add_argument("--since", default="2026-01-01", help="Limit matches to local rows on/after this date; empty for all")
    parser.add_argument("--league", action="append", dest="leagues", help="Limit to one or more Tier A league names")
    parser.add_argument("--duplicate-threshold", type=float, default=0.88)
    parser.add_argument("--db-url", default=None)
    args = parser.parse_args()

    if args.db_url:
        engine = create_engine(args.db_url)
        Session = sessionmaker(bind=engine)
        db = Session()
    else:
        init_db()
        db = SessionLocal()
    try:
        since = args.since or None
        print(json.dumps(build_audit(
            db,
            since=since,
            leagues=args.leagues,
            duplicate_threshold=args.duplicate_threshold,
        ), indent=2, ensure_ascii=False))
    finally:
        db.close()


if __name__ == "__main__":
    main()
