"""Read-only coverage audit for canonical domestic-cup prediction input scope."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from backend.core.domestic_competitions import competition_spec
from backend.core.league_seasons import canonical_season, season_date_bounds
from backend.models.database import Match, SessionLocal
from backend.services.domestic_cup_input_scope import resolve_prediction_input_scope
from backend.services.match_competition_context import resolve_match_competition_context


_WIB = ZoneInfo("Asia/Jakarta")


def _now_wib_naive() -> datetime:
    return datetime.now(_WIB).replace(tzinfo=None)


def _history_count(
    db: Session,
    *,
    team_name: str,
    competition_key: str,
    season_key: str | None,
    cutoff_at: datetime,
) -> int:
    query = db.query(Match.id).filter(
        Match.league == competition_key,
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
        Match.match_date < cutoff_at,
        (Match.home_team == team_name) | (Match.away_team == team_name),
    )
    if season_key:
        try:
            start, end = season_date_bounds(season_key)
        except (TypeError, ValueError):
            return 0
        query = query.filter(Match.match_date >= start, Match.match_date <= end)
    return int(query.count())


def audit_input_scope(
    db: Session,
    *,
    as_of: datetime | None = None,
    competition: str | None = None,
    season: str | None = None,
    include_details: bool = False,
) -> dict[str, Any]:
    evaluation_at = as_of or _now_wib_naive()
    query = db.query(Match).filter(Match.status.in_(("scheduled", "postponed")))
    if competition:
        query = query.filter(Match.league == competition)
    if season:
        query = query.filter(Match.season == season)
    matches = [
        match for match in query.order_by(Match.match_date, Match.id).all()
        if (spec := competition_spec(match.league)) and spec.kind == "DOMESTIC_CUP"
    ]
    context_statuses: Counter[str] = Counter()
    source_counts: Counter[str] = Counter()
    fallback_reasons: Counter[str] = Counter()
    by_competition: dict[str, Counter[str]] = defaultdict(Counter)
    legacy_samples: list[int] = []
    selected_samples: list[int] = []
    details: list[dict[str, Any]] = []

    for match in matches:
        cutoff = min(match.match_date, evaluation_at) if match.match_date else evaluation_at
        context = resolve_match_competition_context(db, match, as_of=cutoff)
        context_statuses[context.resolution_status if context else "UNAVAILABLE"] += 1
        target_season = (
            context.season_key if context and context.season_key
            else canonical_season(match.league)
        )
        scope = resolve_prediction_input_scope(
            match, context, default_season=target_season, mode="active")
        match_detail = {
            "match_id": match.id,
            "competition_key": match.league,
            "kickoff_at": match.match_date.isoformat() if match.match_date else None,
            "context_status": context.resolution_status if context else "UNAVAILABLE",
            "sides": {},
        }
        for side_name, team_name, side_scope in (
            ("home", match.home_team, scope.home),
            ("away", match.away_team, scope.away),
        ):
            legacy_n = _history_count(
                db, team_name=team_name, competition_key=match.league,
                season_key=target_season, cutoff_at=cutoff)
            selected_n = _history_count(
                db, team_name=team_name,
                competition_key=side_scope.competition_key,
                season_key=side_scope.season_key, cutoff_at=cutoff)
            legacy_samples.append(legacy_n)
            selected_samples.append(selected_n)
            source_counts[side_scope.scope_source] += 1
            by_competition[match.league][side_scope.scope_source] += 1
            for reason in side_scope.reason_codes:
                fallback_reasons[reason] += 1
            match_detail["sides"][side_name] = {
                "team": team_name,
                "scope_source": side_scope.scope_source,
                "selected_competition": side_scope.competition_key,
                "season_key": side_scope.season_key,
                "legacy_cup_sample": legacy_n,
                "selected_sample": selected_n,
                "reason_codes": list(side_scope.reason_codes),
            }
        if include_details:
            details.append(match_detail)

    def sample_summary(values: list[int]) -> dict[str, Any]:
        return {
            "sides": len(values),
            "ge_5": sum(value >= 5 for value in values),
            "zero": sum(value == 0 for value in values),
            "average": round(sum(values) / len(values), 2) if values else 0.0,
            "minimum": min(values) if values else None,
            "maximum": max(values) if values else None,
        }

    report: dict[str, Any] = {
        "audit_version": "domestic_cup_input_scope_audit_v1",
        "read_only": True,
        "evaluation_as_of": evaluation_at.isoformat(),
        "matches": len(matches),
        "sides": len(matches) * 2,
        "context_statuses": dict(sorted(context_statuses.items())),
        "scope_sources": dict(sorted(source_counts.items())),
        "fallback_reasons": dict(sorted(fallback_reasons.items())),
        "sample_coverage": {
            "legacy_cup": sample_summary(legacy_samples),
            "selected_scope": sample_summary(selected_samples),
        },
        "by_competition": {
            key: dict(sorted(value.items()))
            for key, value in sorted(by_competition.items())
        },
    }
    if include_details:
        report["details"] = details
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--competition", default=None)
    parser.add_argument("--season", default=None)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--include-details", action="store_true")
    args = parser.parse_args(argv)
    as_of = datetime.fromisoformat(args.as_of) if args.as_of else None
    db = SessionLocal()
    try:
        report = audit_input_scope(
            db, as_of=as_of, competition=args.competition,
            season=args.season, include_details=args.include_details,
        )
    finally:
        db.close()
    print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
