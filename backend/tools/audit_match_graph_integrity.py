"""Read-only integrity audit for one match's scrape/data graph."""

from __future__ import annotations

import argparse
from decimal import Decimal
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models.database import (
    FifaRankingSnapshot,
    FifaTeamRanking,
    FotMobManagerProfile,
    FotMobMatchLineupPlayer,
    FotMobMatchPlayerStats,
    Match,
    MatchManagerAssignment,
    MatchProviderId,
    MatchPreviousMeeting,
    MatchRecentForm,
    MatchVenueContext,
    SessionLocal,
    TeamProviderId,
)
from backend.services.fifa_ranking_service import build_match_fifa_ranking_summary
from backend.services.fotmob_manager_profile_service import build_manager_context_summary
from backend.services.match_data_result_service import get_match_context_summary
from backend.services.whoscored_match_context_service import get_match_history_context

VERIFIED_STATUSES = {"AUTO_VERIFIED", "MANUAL_APPROVED"}


def build_audit(db: Session, match_id: int | str) -> dict[str, Any]:
    match = db.query(Match).filter(Match.id == int(match_id)).first()
    failures: list[str] = []
    warnings: list[str] = []
    if not match:
        return {
            "match_id": str(match_id),
            "fixture": None,
            "kickoff": None,
            "result": "FAIL",
            "failures": ["MATCH_NOT_FOUND"],
            "warnings": [],
            "ready_for_ui": False,
        }

    home_id = match.home_canonical_team_id
    away_id = match.away_canonical_team_id
    if not home_id:
        failures.append("HOME_CANONICAL_TEAM_MISSING")
    if not away_id:
        failures.append("AWAY_CANONICAL_TEAM_MISSING")

    team_identity = {
        "home_canonical_team_id": home_id,
        "away_canonical_team_id": away_id,
        "home_providers": _team_provider_statuses(db, home_id),
        "away_providers": _team_provider_statuses(db, away_id),
    }
    for side in ("home", "away"):
        for provider, status in team_identity[f"{side}_providers"].items():
            if status != "OK":
                failures.append(f"{side.upper()}_{provider.upper()}_TEAM_PROVIDER_ID_MISSING")

    provider_ids = _provider_match_ids(db, match)
    if not provider_ids["whoscored_match_id"]:
        failures.append("WHOSCORED_MATCH_ID_MISSING")
    if not provider_ids["whoscored_url"]:
        failures.append("WHOSCORED_URL_MISSING")
    if not provider_ids["fotmob_match_id"]:
        failures.append("FOTMOB_MATCH_ID_MISSING")

    history = _history_context(db, match.id)
    if history["previous_meetings_count"] < 6:
        failures.append("HISTORY_PREVIOUS_MEETINGS_INCOMPLETE")
    if history["home_recent_form_count"] < 5:
        failures.append("HISTORY_HOME_RECENT_FORM_INCOMPLETE")
    if history["away_recent_form_count"] < 5:
        failures.append("HISTORY_AWAY_RECENT_FORM_INCOMPLETE")
    if history.get("venue_name") is None:
        warnings.append("VENUE_CONTEXT_NULL")

    lineup = _lineup_counts(db, match.id)
    if lineup["total_players"] <= 0:
        failures.append("FOTMOB_LINEUP_MISSING")

    player_stats = _player_stats_counts(db, match.id)
    if player_stats["rows"] <= 0:
        failures.append("FOTMOB_PLAYER_STATS_MISSING")
    if player_stats["duplicate_player_stats"] > 0:
        failures.append("FOTMOB_PLAYER_STATS_DUPLICATES")
    if player_stats["players_without_lineup"] > 0:
        failures.append("FOTMOB_PLAYER_STATS_WITHOUT_LINEUP")

    manager = _manager_context(db, match.id)
    if not manager["home_manager"]:
        warnings.append("HOME_MANAGER_ASSIGNMENT_MISSING")
    if not manager["away_manager"]:
        warnings.append("AWAY_MANAGER_ASSIGNMENT_MISSING")
    if manager["home_manager"] and not manager["home_profile_available"]:
        warnings.append("HOME_MANAGER_PROFILE_MISSING")
    if manager["away_manager"] and not manager["away_profile_available"]:
        warnings.append("AWAY_MANAGER_PROFILE_MISSING")

    fifa = _fifa_ranking(db, match)
    if fifa["home_rank"] is None:
        failures.append("HOME_FIFA_RANKING_MISSING")
    if fifa["away_rank"] is None:
        failures.append("AWAY_FIFA_RANKING_MISSING")

    data_summary = _data_summary(db, match.id)
    result = "FAIL" if failures else ("WARN" if warnings else "PASS")
    return {
        "match_id": str(match.id),
        "fixture": f"{match.home_team} vs {match.away_team}",
        "kickoff": str(match.match_date) if match.match_date else None,
        "result": result,
        "team_identity": team_identity,
        "provider_match_ids": provider_ids,
        "history_context": history,
        "lineup": lineup,
        "player_stats": player_stats,
        "manager": manager,
        "fifa_ranking": fifa,
        "data_summary": data_summary,
        "failures": failures,
        "warnings": warnings,
        "ready_for_ui": result in {"PASS", "WARN"},
    }


def format_audit(audit: dict[str, Any]) -> str:
    team = audit.get("team_identity") or {}
    provider_ids = audit.get("provider_match_ids") or {}
    history = audit.get("history_context") or {}
    lineup = audit.get("lineup") or {}
    player_stats = audit.get("player_stats") or {}
    manager = audit.get("manager") or {}
    fifa = audit.get("fifa_ranking") or {}
    summary = audit.get("data_summary") or {}
    lines = [
        "Match Graph Integrity Audit",
        f"- match_id: {audit.get('match_id')}",
        f"- fixture: {audit.get('fixture')}",
        f"- kickoff: {audit.get('kickoff')}",
        f"- result: {audit.get('result')}",
        "",
        "Team identity:",
        f"- home_canonical_team_id: {team.get('home_canonical_team_id')}",
        f"- away_canonical_team_id: {team.get('away_canonical_team_id')}",
        f"- home providers: {_provider_line(team.get('home_providers') or {})}",
        f"- away providers: {_provider_line(team.get('away_providers') or {})}",
        "",
        "Provider match IDs:",
        f"- whoscored_match_id: {provider_ids.get('whoscored_match_id')}",
        f"- whoscored_url: {provider_ids.get('whoscored_url')}",
        f"- fotmob_match_id: {provider_ids.get('fotmob_match_id')}",
        f"- status: {provider_ids.get('status')}",
        "",
        "History context:",
        f"- source: {history.get('source')}",
        f"- previous_meetings_count: {history.get('previous_meetings_count')}",
        f"- home_recent_form_count: {history.get('home_recent_form_count')}",
        f"- away_recent_form_count: {history.get('away_recent_form_count')}",
        f"- validation_status: {history.get('validation_status')}",
        "",
        "Lineup:",
        f"- total_players: {lineup.get('total_players')}",
        f"- starters: {lineup.get('starters')}",
        f"- substitutes: {lineup.get('substitutes')}",
        f"- home_players: {lineup.get('home_players')}",
        f"- away_players: {lineup.get('away_players')}",
        "",
        "Player stats:",
        f"- rows: {player_stats.get('rows')}",
        f"- players_with_rating: {player_stats.get('players_with_rating')}",
        f"- players_with_minutes: {player_stats.get('players_with_minutes')}",
        f"- players_without_lineup: {player_stats.get('players_without_lineup')}",
        f"- duplicate_player_stats: {player_stats.get('duplicate_player_stats')}",
        "",
        "Manager:",
        f"- home_manager: {manager.get('home_manager')}",
        f"- away_manager: {manager.get('away_manager')}",
        f"- home_profile_available: {manager.get('home_profile_available')}",
        f"- away_profile_available: {manager.get('away_profile_available')}",
        "",
        "FIFA ranking:",
        f"- home_rank: {fifa.get('home_rank')}",
        f"- away_rank: {fifa.get('away_rank')}",
        f"- ranking_gap: {fifa.get('ranking_gap')}",
        f"- points_gap: {fifa.get('points_gap')}",
        "",
        "Data summary:",
        f"- history_context: {summary.get('history_context')}",
        f"- lineup: {summary.get('lineup')}",
        f"- player_stats: {summary.get('player_stats')}",
        f"- manager_context: {summary.get('manager_context')}",
        f"- fifa_ranking: {summary.get('fifa_ranking')}",
        "",
        "Failures:",
    ]
    failures = audit.get("failures") or []
    if failures:
        lines.extend(f"- {failure}" for failure in failures)
    else:
        lines.append("- none")
    warnings = audit.get("warnings") or []
    lines.append("")
    lines.append("Warnings:")
    if warnings:
        lines.extend(f"- {warning}" for warning in warnings)
    else:
        lines.append("- none")
    return "\n".join(lines)


def _team_provider_statuses(db: Session, canonical_team_id: int | None) -> dict[str, str]:
    statuses = {}
    for provider in ("espn", "fotmob", "whoscored"):
        row = None
        if canonical_team_id:
            row = db.query(TeamProviderId).filter(
                TeamProviderId.canonical_team_id == int(canonical_team_id),
                TeamProviderId.provider == provider,
                TeamProviderId.status.in_(VERIFIED_STATUSES),
            ).first()
        statuses[provider] = "OK" if row else "MISSING"
    return statuses


def _provider_match_ids(db: Session, match: Match) -> dict[str, Any]:
    rows = {
        row.provider: row
        for row in db.query(MatchProviderId).filter(
            MatchProviderId.match_id == str(match.id),
            MatchProviderId.provider.in_(["fotmob", "whoscored"]),
            MatchProviderId.status.in_(VERIFIED_STATUSES),
        ).all()
    }
    whoscored = rows.get("whoscored")
    fotmob = rows.get("fotmob")
    return {
        "whoscored_match_id": whoscored.provider_match_id if whoscored else None,
        "whoscored_url": (whoscored.provider_match_url if whoscored else None) or match.whoscored_url,
        "fotmob_match_id": fotmob.provider_match_id if fotmob else None,
        "status": {
            "whoscored": whoscored.status if whoscored else "MISSING",
            "fotmob": fotmob.status if fotmob else "MISSING",
        },
    }


def _history_context(db: Session, match_id: int | str) -> dict[str, Any]:
    payload = get_match_history_context(db, match_id)
    counts = payload.get("counts") or {}
    venue = payload.get("venue") or {}
    return {
        "source": payload.get("source"),
        "previous_meetings_count": counts.get("previous_meetings", 0),
        "home_recent_form_count": counts.get("home_recent_form", 0),
        "away_recent_form_count": counts.get("away_recent_form", 0),
        "validation_status": payload.get("validation_status"),
        "venue_name": venue.get("venue_name"),
    }


def _lineup_counts(db: Session, match_id: int | str) -> dict[str, int]:
    rows = db.query(FotMobMatchLineupPlayer).filter(FotMobMatchLineupPlayer.match_id == str(match_id)).all()
    return {
        "total_players": len(rows),
        "starters": sum(1 for row in rows if row.lineup_role == "starter"),
        "substitutes": sum(1 for row in rows if row.lineup_role == "substitute"),
        "home_players": sum(1 for row in rows if row.side == "home"),
        "away_players": sum(1 for row in rows if row.side == "away"),
    }


def _player_stats_counts(db: Session, match_id: int | str) -> dict[str, int]:
    rows = db.query(FotMobMatchPlayerStats).filter(FotMobMatchPlayerStats.match_id == str(match_id)).all()
    lineup_ids = {
        row.fotmob_player_id
        for row in db.query(FotMobMatchLineupPlayer.fotmob_player_id).filter(
            FotMobMatchLineupPlayer.match_id == str(match_id)
        ).all()
    }
    duplicate_count = db.query(
        FotMobMatchPlayerStats.fotmob_player_id,
        func.count(FotMobMatchPlayerStats.id).label("n"),
    ).filter(
        FotMobMatchPlayerStats.match_id == str(match_id)
    ).group_by(
        FotMobMatchPlayerStats.fotmob_player_id
    ).having(func.count(FotMobMatchPlayerStats.id) > 1).count()
    return {
        "rows": len(rows),
        "players_with_rating": sum(1 for row in rows if row.rating is not None),
        "players_with_minutes": sum(1 for row in rows if row.minutes_played is not None),
        "players_without_lineup": sum(1 for row in rows if row.fotmob_player_id not in lineup_ids),
        "duplicate_player_stats": duplicate_count,
    }


def _manager_context(db: Session, match_id: int | str) -> dict[str, Any]:
    out = {
        "home_manager": None,
        "away_manager": None,
        "home_profile_available": False,
        "away_profile_available": False,
    }
    rows = db.query(MatchManagerAssignment).filter(MatchManagerAssignment.match_id == str(match_id)).all()
    for row in rows:
        profile = None
        if row.fotmob_manager_id:
            profile = db.query(FotMobManagerProfile).filter(
                FotMobManagerProfile.fotmob_manager_id == row.fotmob_manager_id
            ).first()
        out[f"{row.side}_manager"] = row.manager_name
        out[f"{row.side}_profile_available"] = bool(profile)
    return out


def _fifa_ranking(db: Session, match: Match) -> dict[str, Any]:
    summary = build_match_fifa_ranking_summary(db, match.id) or {}
    return {
        "home_rank": (summary.get("home") or {}).get("rank"),
        "away_rank": (summary.get("away") or {}).get("rank"),
        "ranking_gap": summary.get("ranking_gap"),
        "points_gap": summary.get("points_gap"),
    }


def _data_summary(db: Session, match_id: int | str) -> dict[str, Any]:
    context_summary = get_match_context_summary(db, match_id)
    fifa_summary = build_match_fifa_ranking_summary(db, match_id)
    lineup_rows = db.query(func.count(FotMobMatchLineupPlayer.id)).filter(
        FotMobMatchLineupPlayer.match_id == str(match_id)
    ).scalar() or 0
    player_rows = db.query(func.count(FotMobMatchPlayerStats.id)).filter(
        FotMobMatchPlayerStats.match_id == str(match_id)
    ).scalar() or 0
    return {
        "history_context": (context_summary.get("history_context") or {}).get("status"),
        "lineup": "AVAILABLE" if lineup_rows else "NOT_AVAILABLE",
        "player_stats": "AVAILABLE" if player_rows else "NOT_AVAILABLE",
        "manager_context": (context_summary.get("manager_context") or {}).get("status"),
        "fifa_ranking": "AVAILABLE" if fifa_summary else "NOT_AVAILABLE",
    }


def _provider_line(statuses: dict[str, str]) -> str:
    return "/".join(f"{provider} {statuses.get(provider, 'MISSING')}" for provider in ("espn", "fotmob", "whoscored"))


def _decimal(value: Any) -> Decimal | None:
    return value if isinstance(value, Decimal) else Decimal(str(value)) if value is not None else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit one match graph integrity")
    parser.add_argument("--match-id", required=True)
    args = parser.parse_args()

    db = SessionLocal()
    try:
        audit = build_audit(db, args.match_id)
        print(format_audit(audit))
    finally:
        db.close()


if __name__ == "__main__":
    main()
