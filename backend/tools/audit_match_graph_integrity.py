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
    FotMobMatchLineup,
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
from backend.services.odds_service import build_1xbet_odds_summary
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
    if history["previous_meetings_count"] < 1:
        if _history_scrape_validated(history):
            warnings.append("HISTORY_PREVIOUS_MEETINGS_EMPTY")
        else:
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
        warnings.append("FOTMOB_PLAYER_STATS_MISSING")  # degraded prompt quality, not blocking
    if player_stats["duplicate_player_stats"] > 0:
        failures.append("FOTMOB_PLAYER_STATS_DUPLICATES")
    if player_stats.get("substantive_players_without_lineup", 0) > 0:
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

    odds = _odds_context(db, match.id)
    if odds["status"] == "NOT_AVAILABLE":
        warnings.append("ODDS_1XBET_MISSING")
    elif odds["status"] == "STALE":
        warnings.append("ODDS_1XBET_STALE")
    elif odds["status"] not in {"AVAILABLE"}:
        warnings.append("ODDS_1XBET_INVALID")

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
        "odds": odds,
        "data_summary": data_summary,
        "failures": failures,
        "warnings": warnings,
        "ready_for_ui": result in {"PASS", "WARN"},
        "ready_for_prematch_analysis": result in {"PASS", "WARN"},
        "ready_for_prediction_data_layer": result in {"PASS", "WARN"},
        "ready_for_prediction_production": False,
    }


def format_audit(audit: dict[str, Any]) -> str:
    team = audit.get("team_identity") or {}
    provider_ids = audit.get("provider_match_ids") or {}
    history = audit.get("history_context") or {}
    lineup = audit.get("lineup") or {}
    player_stats = audit.get("player_stats") or {}
    manager = audit.get("manager") or {}
    fifa = audit.get("fifa_ranking") or {}
    odds = audit.get("odds") or {}
    odds_markets = odds.get("markets") or {}
    odds_1x2 = odds_markets.get("1x2") or {}
    odds_ou = odds_markets.get("over_under") or {}
    odds_btts = odds_markets.get("btts") or {}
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
        "Odds:",
        f"- bookmaker: {odds.get('bookmaker')}",
        f"- latest_snapshot_at: {odds.get('latest_snapshot_at')}",
        f"- markets_available: {odds.get('markets_available')}",
        f"- 1x2_home: {odds_1x2.get('home')}",
        f"- 1x2_draw: {odds_1x2.get('draw')}",
        f"- 1x2_away: {odds_1x2.get('away')}",
        f"- over_2_5: {odds_ou.get('over_2_5')}",
        f"- under_2_5: {odds_ou.get('under_2_5')}",
        f"- btts_yes: {odds_btts.get('yes')}",
        f"- btts_no: {odds_btts.get('no')}",
        f"- overround_1x2: {odds_1x2.get('overround')}",
        f"- status: {odds.get('status')}",
        "",
        "Data summary:",
        f"- history_context: {summary.get('history_context')}",
        f"- lineup: {summary.get('lineup')}",
        f"- player_stats: {summary.get('player_stats')}",
        f"- manager_context: {summary.get('manager_context')}",
        f"- fifa_ranking: {summary.get('fifa_ranking')}",
        f"- odds: {summary.get('odds')}",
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


def _history_scrape_validated(history: dict[str, Any]) -> bool:
    return (
        history.get("source") == "whoscored_dom"
        and history.get("validation_status") == "MATCHED"
        and int(history.get("home_recent_form_count") or 0) >= 5
        and int(history.get("away_recent_form_count") or 0) >= 5
    )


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
    without_lineup = [row for row in rows if row.fotmob_player_id not in lineup_ids]
    return {
        "rows": len(rows),
        "players_with_rating": sum(1 for row in rows if row.rating is not None),
        "players_with_minutes": sum(1 for row in rows if row.minutes_played is not None),
        "players_without_lineup": len(without_lineup),
        "substantive_players_without_lineup": sum(
            1 for row in without_lineup
            if _player_stats_row_has_substance(row) and not _player_stats_row_has_lineup_marker(row)
        ),
        "duplicate_player_stats": duplicate_count,
    }


def _player_stats_row_has_substance(row: FotMobMatchPlayerStats) -> bool:
    if row.rating is not None or row.minutes_played is not None:
        return True
    raw = row.raw_stats_json or {}
    stats = raw.get("stats") if isinstance(raw, dict) else None
    return bool(stats)


def _player_stats_row_has_lineup_marker(row: FotMobMatchPlayerStats) -> bool:
    return row.starter is not None or row.substitute is not None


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


def _odds_context(db: Session, match_id: int | str) -> dict[str, Any]:
    return build_1xbet_odds_summary(db, match_id)


def _data_summary(db: Session, match_id: int | str) -> dict[str, Any]:
    context_summary = get_match_context_summary(db, match_id)
    fifa_summary = build_match_fifa_ranking_summary(db, match_id)
    odds_summary = build_1xbet_odds_summary(db, match_id)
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
        "odds": odds_summary.get("status"),
    }


def _provider_line(statuses: dict[str, str]) -> str:
    return "/".join(f"{provider} {statuses.get(provider, 'MISSING')}" for provider in ("espn", "fotmob", "whoscored"))


def _decimal(value: Any) -> Decimal | None:
    return value if isinstance(value, Decimal) else Decimal(str(value)) if value is not None else None


# ── Strict audit ──────────────────────────────────────────────────────────────

def _strict_identity(db: Session, match: Match) -> dict[str, Any]:
    """Verify home/away names and canonical IDs are self-consistent in DB."""
    failures: list[str] = []
    warnings: list[str] = []
    if not match.home_canonical_team_id:
        failures.append("STRICT_HOME_CANONICAL_ID_NULL")
    if not match.away_canonical_team_id:
        failures.append("STRICT_AWAY_CANONICAL_ID_NULL")
    return {
        "home_team": match.home_team,
        "away_team": match.away_team,
        "home_canonical_team_id": match.home_canonical_team_id,
        "away_canonical_team_id": match.away_canonical_team_id,
        "failures": failures,
        "warnings": warnings,
    }


def _strict_provider_team_ids(db: Session, match: Match) -> dict[str, Any]:
    """All 3 providers (espn, fotmob, whoscored) must be VERIFIED for both teams."""
    failures: list[str] = []
    details: dict[str, Any] = {}
    for side, canonical_id in (("home", match.home_canonical_team_id), ("away", match.away_canonical_team_id)):
        side_detail: dict[str, str] = {}
        for provider in ("espn", "fotmob", "whoscored"):
            row = None
            if canonical_id:
                row = db.query(TeamProviderId).filter(
                    TeamProviderId.canonical_team_id == int(canonical_id),
                    TeamProviderId.provider == provider,
                    TeamProviderId.status.in_(VERIFIED_STATUSES),
                ).first()
            status = row.status if row else "MISSING"
            provider_id = row.provider_team_id if row else None
            side_detail[provider] = f"{status} ({provider_id})" if provider_id else status
            if not row:
                failures.append(f"STRICT_{side.upper()}_{provider.upper()}_TEAM_ID_NOT_VERIFIED")
        details[side] = side_detail
    return {"details": details, "failures": failures}


def _strict_provider_match_ids(db: Session, match: Match) -> dict[str, Any]:
    """Verify specific match provider IDs exist and have VERIFIED status."""
    failures: list[str] = []
    warnings: list[str] = []
    rows = {
        row.provider: row
        for row in db.query(MatchProviderId).filter(
            MatchProviderId.match_id == str(match.id),
            MatchProviderId.provider.in_(["fotmob", "whoscored"]),
        ).all()
    }
    whoscored = rows.get("whoscored")
    fotmob = rows.get("fotmob")

    ws_id = whoscored.provider_match_id if whoscored else None
    ws_status = whoscored.status if whoscored else "MISSING"
    ws_url = (whoscored.provider_match_url if whoscored else None) or match.whoscored_url
    ws_valid = ws_status in VERIFIED_STATUSES
    if not ws_id:
        failures.append("STRICT_WHOSCORED_MATCH_ID_MISSING")
    elif not ws_valid:
        failures.append(f"STRICT_WHOSCORED_MATCH_ID_UNVERIFIED ({ws_status})")

    fm_id = fotmob.provider_match_id if fotmob else None
    fm_status = fotmob.status if fotmob else "MISSING"
    fm_url = fotmob.provider_match_url if fotmob else None
    fm_valid = fm_status in VERIFIED_STATUSES
    if not fm_id:
        failures.append("STRICT_FOTMOB_MATCH_ID_MISSING")
    elif not fm_valid:
        failures.append(f"STRICT_FOTMOB_MATCH_ID_UNVERIFIED ({fm_status})")

    return {
        "whoscored_match_id": ws_id,
        "whoscored_status": ws_status,
        "whoscored_url": ws_url,
        "whoscored_validation": "MATCHED" if ws_valid else ws_status,
        "fotmob_match_id": fm_id,
        "fotmob_status": fm_status,
        "fotmob_url": fm_url,
        "fotmob_validation": "MATCHED" if fm_valid else fm_status,
        "failures": failures,
        "warnings": warnings,
    }


def _strict_history_rows(db: Session, match: Match) -> dict[str, Any]:
    """Cross-check that history rows belong to the correct canonical team IDs."""
    failures: list[str] = []
    warnings: list[str] = []
    home_id = match.home_canonical_team_id
    away_id = match.away_canonical_team_id
    valid_ids = {i for i in (home_id, away_id) if i}

    form_rows = db.query(MatchRecentForm).filter(
        MatchRecentForm.match_id == str(match.id)
    ).all()
    form_wrong = [r for r in form_rows if r.canonical_team_id not in valid_ids]
    home_form_count = sum(1 for r in form_rows if r.canonical_team_id == home_id)
    away_form_count = sum(1 for r in form_rows if r.canonical_team_id == away_id)
    if form_wrong:
        failures.append(f"STRICT_HISTORY_FORM_ROWS_WRONG_TEAM:{len(form_wrong)}")

    pm_rows = db.query(MatchPreviousMeeting).filter(
        MatchPreviousMeeting.match_id == str(match.id)
    ).all()
    pm_orphan = []
    for pm in pm_rows:
        involved = {pm.home_canonical_team_id, pm.away_canonical_team_id}
        if valid_ids and not (involved & valid_ids):
            pm_orphan.append(pm.id)
    if pm_orphan:
        warnings.append(f"STRICT_HISTORY_PM_ROWS_MISSING_CANONICAL:{len(pm_orphan)}")

    return {
        "previous_meetings_count": len(pm_rows),
        "home_recent_form_count": home_form_count,
        "away_recent_form_count": away_form_count,
        "form_rows_wrong_team": len(form_wrong),
        "pm_rows_missing_canonical": len(pm_orphan),
        "failures": failures,
        "warnings": warnings,
    }


def _strict_lineup_rows(db: Session, match: Match) -> dict[str, Any]:
    """Verify lineup side→canonical_team_id mapping, player IDs, no duplicates."""
    failures: list[str] = []
    warnings: list[str] = []
    home_id = match.home_canonical_team_id
    away_id = match.away_canonical_team_id

    team_rows = db.query(FotMobMatchLineup).filter(
        FotMobMatchLineup.match_id == str(match.id)
    ).all()
    side_to_canonical = {r.side: r.canonical_team_id for r in team_rows}
    if side_to_canonical.get("home") != home_id:
        failures.append(
            f"STRICT_LINEUP_HOME_CANONICAL_MISMATCH:"
            f"got={side_to_canonical.get('home')} expected={home_id}"
        )
    if side_to_canonical.get("away") != away_id:
        failures.append(
            f"STRICT_LINEUP_AWAY_CANONICAL_MISMATCH:"
            f"got={side_to_canonical.get('away')} expected={away_id}"
        )

    player_rows = db.query(FotMobMatchLineupPlayer).filter(
        FotMobMatchLineupPlayer.match_id == str(match.id)
    ).all()
    starters = [p for p in player_rows if p.lineup_role == "starter"]
    subs = [p for p in player_rows if p.lineup_role == "substitute"]
    missing_pid = [p for p in player_rows if not p.fotmob_player_id]
    if missing_pid:
        failures.append(f"STRICT_LINEUP_PLAYERS_MISSING_PLAYER_ID:{len(missing_pid)}")

    pid_counts: dict[str, int] = {}
    for p in player_rows:
        if p.fotmob_player_id:
            pid_counts[str(p.fotmob_player_id)] = pid_counts.get(str(p.fotmob_player_id), 0) + 1
    dup_pids = {pid: n for pid, n in pid_counts.items() if n > 1}
    if dup_pids:
        failures.append(f"STRICT_LINEUP_DUPLICATE_PLAYER_IDS:{len(dup_pids)}")

    canonical_wrong = [
        p for p in player_rows
        if (p.side == "home" and p.canonical_team_id != home_id)
        or (p.side == "away" and p.canonical_team_id != away_id)
    ]
    if canonical_wrong:
        failures.append(f"STRICT_LINEUP_PLAYER_CANONICAL_MISMATCH:{len(canonical_wrong)}")

    return {
        "home_lineup_canonical_team_id": side_to_canonical.get("home"),
        "away_lineup_canonical_team_id": side_to_canonical.get("away"),
        "total_players": len(player_rows),
        "starters": len(starters),
        "substitutes": len(subs),
        "home_players": sum(1 for p in player_rows if p.side == "home"),
        "away_players": sum(1 for p in player_rows if p.side == "away"),
        "players_missing_fotmob_player_id": len(missing_pid),
        "duplicate_player_ids": dup_pids,
        "player_canonical_mismatches": len(canonical_wrong),
        "failures": failures,
        "warnings": warnings,
    }


def _strict_player_stats_rows(db: Session, match: Match) -> dict[str, Any]:
    """Cross-ref player stats ↔ lineup: canonical_team_id, player_id membership, source."""
    failures: list[str] = []
    warnings: list[str] = []
    home_id = match.home_canonical_team_id
    away_id = match.away_canonical_team_id

    lineup_players = db.query(FotMobMatchLineupPlayer).filter(
        FotMobMatchLineupPlayer.match_id == str(match.id)
    ).all()
    lineup_pid_to_meta = {
        str(p.fotmob_player_id): {"canonical_team_id": p.canonical_team_id, "side": p.side, "role": p.lineup_role}
        for p in lineup_players if p.fotmob_player_id
    }
    starter_pids = {str(p.fotmob_player_id) for p in lineup_players if p.lineup_role == "starter" and p.fotmob_player_id}
    sub_pids = {str(p.fotmob_player_id) for p in lineup_players if p.lineup_role == "substitute" and p.fotmob_player_id}

    stats_rows = db.query(FotMobMatchPlayerStats).filter(
        FotMobMatchPlayerStats.match_id == str(match.id)
    ).all()

    pid_to_stats: dict[str, Any] = {str(r.fotmob_player_id): r for r in stats_rows}
    pids_in_stats = set(pid_to_stats.keys())

    not_in_lineup = pids_in_stats - set(lineup_pid_to_meta.keys())
    substantive_not_in_lineup = [
        pid for pid in not_in_lineup
        if _player_stats_row_has_substance(pid_to_stats[pid])
        and not _player_stats_row_has_lineup_marker(pid_to_stats[pid])
    ]
    if substantive_not_in_lineup:
        failures.append(f"STRICT_PLAYER_STATS_NOT_IN_LINEUP:{len(substantive_not_in_lineup)}")
    elif not_in_lineup:
        warnings.append(f"STRICT_PLAYER_STATS_EXTRA_EMPTY_SQUAD_ROWS:{len(not_in_lineup)}")

    canonical_mismatch: list[str] = []
    for pid, row in pid_to_stats.items():
        expected_canonical = lineup_pid_to_meta.get(pid, {}).get("canonical_team_id")
        if expected_canonical and row.canonical_team_id != expected_canonical:
            canonical_mismatch.append(pid)
    if canonical_mismatch:
        failures.append(f"STRICT_PLAYER_STATS_CANONICAL_MISMATCH:{len(canonical_mismatch)}")

    sources = list({r.source for r in stats_rows})
    with_rating = sum(1 for r in stats_rows if r.rating is not None)
    with_minutes = sum(1 for r in stats_rows if r.minutes_played is not None)
    profile_only = all(r.source == "fotmob_player_profile" for r in stats_rows)
    match_event = any(r.source == "fotmob" for r in stats_rows) and bool(with_rating or with_minutes)
    stats_type = "match_event" if match_event else ("PREMATCH_PLAYER_PROFILE_STATS" if profile_only or stats_rows else "mixed")

    starter_covered = pids_in_stats & starter_pids
    sub_covered = pids_in_stats & sub_pids

    # Duplicates per player
    dup_q = db.query(
        FotMobMatchPlayerStats.fotmob_player_id,
        func.count(FotMobMatchPlayerStats.id).label("n"),
    ).filter(
        FotMobMatchPlayerStats.match_id == str(match.id)
    ).group_by(
        FotMobMatchPlayerStats.fotmob_player_id
    ).having(func.count(FotMobMatchPlayerStats.id) > 1).count()
    if dup_q:
        failures.append(f"STRICT_PLAYER_STATS_DUPLICATES:{dup_q}")

    notes: list[str] = []
    if profile_only:
        notes.append("PLAYER_STATS_PROFILE_SEASON_PREMATCH")

    return {
        "rows": len(stats_rows),
        "stats_type": stats_type,
        "sources": sources,
        "with_rating": with_rating,
        "with_minutes": with_minutes,
        "pids_not_in_lineup": len(not_in_lineup),
        "substantive_pids_not_in_lineup": len(substantive_not_in_lineup),
        "canonical_mismatches": len(canonical_mismatch),
        "duplicate_player_stats": dup_q,
        "starter_profile_stats_coverage": f"{len(starter_covered)}/{len(starter_pids)}",
        "sub_profile_stats_coverage": f"{len(sub_covered)}/{len(sub_pids)}",
        "full_lineup_profile_stats_coverage": f"{len(pids_in_stats & (starter_pids | sub_pids))}/{len(lineup_pid_to_meta)}",
        "failures": failures,
        "warnings": warnings,
        "notes": notes,
    }


def _strict_manager_rows(db: Session, match: Match) -> dict[str, Any]:
    """Verify manager canonical_team_id matches match home/away canonical IDs."""
    failures: list[str] = []
    warnings: list[str] = []
    home_id = match.home_canonical_team_id
    away_id = match.away_canonical_team_id

    rows = db.query(MatchManagerAssignment).filter(
        MatchManagerAssignment.match_id == str(match.id)
    ).all()
    by_side = {r.side: r for r in rows}

    details: dict[str, Any] = {}
    for side, expected_canonical in (("home", home_id), ("away", away_id)):
        row = by_side.get(side)
        if not row:
            failures.append(f"STRICT_MANAGER_{side.upper()}_ASSIGNMENT_MISSING")
            details[side] = None
            continue
        canonical_ok = row.canonical_team_id == expected_canonical
        if not canonical_ok:
            failures.append(
                f"STRICT_MANAGER_{side.upper()}_CANONICAL_MISMATCH:"
                f"got={row.canonical_team_id} expected={expected_canonical}"
            )
        profile = None
        if row.fotmob_manager_id:
            profile = db.query(FotMobManagerProfile).filter(
                FotMobManagerProfile.fotmob_manager_id == row.fotmob_manager_id
            ).first()
        if not row.manager_name:
            failures.append(f"STRICT_MANAGER_{side.upper()}_NAME_NULL")
        if not profile:
            warnings.append(f"STRICT_MANAGER_{side.upper()}_PROFILE_MISSING")
        details[side] = {
            "manager_name": row.manager_name,
            "fotmob_manager_id": row.fotmob_manager_id,
            "canonical_team_id": row.canonical_team_id,
            "canonical_ok": canonical_ok,
            "profile_available": bool(profile),
        }

    return {"details": details, "failures": failures, "warnings": warnings}


def _strict_fifa_rows(db: Session, match: Match) -> dict[str, Any]:
    """Verify FIFA ranking rows are keyed to correct canonical team IDs.

    Queries FifaTeamRanking directly by canonical_team_id (not via summary,
    which omits canonical_team_id from its return dict).
    """
    failures: list[str] = []
    warnings: list[str] = []
    summary = build_match_fifa_ranking_summary(db, match.id) or {}

    _FIFA_VALID = {"MAPPED", "AUTO_VERIFIED", "MANUAL_APPROVED"}

    def _row_for_canonical(canonical_id: int | None) -> Any:
        if not canonical_id:
            return None
        return db.query(FifaTeamRanking).filter(
            FifaTeamRanking.canonical_team_id == int(canonical_id),
            FifaTeamRanking.ranking_type == "men",
            FifaTeamRanking.mapping_status.in_(_FIFA_VALID),
        ).order_by(FifaTeamRanking.id.desc()).first()

    home_row = _row_for_canonical(match.home_canonical_team_id)
    away_row = _row_for_canonical(match.away_canonical_team_id)

    home_rank = home_row.rank if home_row else (summary.get("home") or {}).get("rank")
    away_rank = away_row.rank if away_row else (summary.get("away") or {}).get("rank")
    home_canonical_ok = bool(home_row)
    away_canonical_ok = bool(away_row)

    if not home_row:
        failures.append(f"STRICT_FIFA_HOME_RANKING_MISSING_FOR_CANONICAL:{match.home_canonical_team_id}")
    if not away_row:
        failures.append(f"STRICT_FIFA_AWAY_RANKING_MISSING_FOR_CANONICAL:{match.away_canonical_team_id}")

    return {
        "home_rank": home_rank,
        "away_rank": away_rank,
        "home_canonical_team_id": match.home_canonical_team_id,
        "away_canonical_team_id": match.away_canonical_team_id,
        "home_canonical_ok": home_canonical_ok,
        "away_canonical_ok": away_canonical_ok,
        "ranking_gap": summary.get("ranking_gap"),
        "points_gap": summary.get("points_gap"),
        "failures": failures,
        "warnings": warnings,
    }


def _strict_odds_rows(db: Session, match: Match) -> dict[str, Any]:
    warnings: list[str] = []
    odds = build_1xbet_odds_summary(db, match.id)
    if odds.get("status") == "NOT_AVAILABLE":
        warnings.append("ODDS_1XBET_MISSING")
    elif odds.get("status") == "STALE":
        warnings.append("ODDS_1XBET_STALE")
    elif odds.get("status") not in {"AVAILABLE"}:
        warnings.append("ODDS_1XBET_INVALID")
    return {**odds, "failures": [], "warnings": warnings}


def build_strict_audit(db: Session, match_id: int | str) -> dict[str, Any]:
    """Full strict audit — all consistency cross-checks in addition to base audit."""
    base = build_audit(db, match_id)
    match = db.query(Match).filter(Match.id == int(match_id)).first()
    if not match:
        return {**base, "strict": False, "strict_failures": ["MATCH_NOT_FOUND"], "strict_warnings": []}

    s_identity = _strict_identity(db, match)
    s_team_ids = _strict_provider_team_ids(db, match)
    s_match_ids = _strict_provider_match_ids(db, match)
    s_history = _strict_history_rows(db, match)
    s_lineup = _strict_lineup_rows(db, match)
    s_stats = _strict_player_stats_rows(db, match)
    s_manager = _strict_manager_rows(db, match)
    s_fifa = _strict_fifa_rows(db, match)
    s_odds = _strict_odds_rows(db, match)

    strict_failures: list[str] = []
    strict_warnings: list[str] = []
    for section in (s_identity, s_team_ids, s_match_ids, s_history, s_lineup, s_stats, s_manager, s_fifa, s_odds):
        strict_failures.extend(section.get("failures") or [])
        strict_warnings.extend(section.get("warnings") or [])

    # Inherit base warnings
    for w in (base.get("warnings") or []):
        if w not in strict_warnings:
            strict_warnings.append(w)

    all_failures = (base.get("failures") or []) + strict_failures
    result = "FAIL" if all_failures else ("WARN" if strict_warnings else "PASS")
    ready_for_ui = result in {"PASS", "WARN"}
    ready_for_prematch_analysis = ready_for_ui and not strict_failures
    ready_for_prediction_data_layer = ready_for_ui and not strict_failures
    ready_for_prediction_production = False

    return {
        **base,
        "strict": True,
        "result": result,
        "strict_sections": {
            "identity": s_identity,
            "provider_team_ids": s_team_ids,
            "provider_match_ids": s_match_ids,
            "history": s_history,
            "lineup": s_lineup,
            "player_stats": s_stats,
            "manager": s_manager,
            "fifa": s_fifa,
            "odds": s_odds,
        },
        "strict_failures": strict_failures,
        "strict_warnings": strict_warnings,
        "all_failures": all_failures,
        "ready_for_ui": ready_for_ui,
        "ready_for_prematch_analysis": ready_for_prematch_analysis,
        "ready_for_prediction_data_layer": ready_for_prediction_data_layer,
        "ready_for_prediction_production": ready_for_prediction_production,
        "warnings": (base.get("warnings") or []) + [w for w in strict_warnings if w not in (base.get("warnings") or [])],
        "failures": all_failures,
    }


def format_strict_audit(audit: dict[str, Any]) -> str:
    si = (audit.get("strict_sections") or {})
    identity = si.get("identity") or {}
    pids = si.get("provider_match_ids") or {}
    lineup = si.get("lineup") or {}
    stats = si.get("player_stats") or {}
    manager = si.get("manager") or {}
    mgr_details = manager.get("details") or {}
    team_ids = si.get("provider_team_ids") or {}
    fifa = si.get("fifa") or {}
    odds = si.get("odds") or {}
    odds_markets = odds.get("markets") or {}
    odds_1x2 = odds_markets.get("1x2") or {}
    odds_ou = odds_markets.get("over_under") or {}
    odds_btts = odds_markets.get("btts") or {}

    all_failures = audit.get("all_failures") or []
    all_warnings = audit.get("warnings") or []

    lines = [
        "Strict graph audit:",
        f"- result:               {audit.get('result')}",
        f"- failures:             {', '.join(all_failures) if all_failures else 'none'}",
        f"- warnings:             {', '.join(all_warnings) if all_warnings else 'none'}",
        f"- ready_for_ui:                   {audit.get('ready_for_ui')}",
        f"- ready_for_prematch_analysis:     {audit.get('ready_for_prematch_analysis')}",
        f"- ready_for_prediction_data_layer: {audit.get('ready_for_prediction_data_layer')}",
        f"- ready_for_prediction_production: {audit.get('ready_for_prediction_production')}",
        "",
        "Coverage:",
        f"- lineup_players:                    {lineup.get('total_players')}",
        f"- starters:                          {lineup.get('starters')}",
        f"- substitutes:                       {lineup.get('substitutes')}",
        f"- player_stats_rows:                 {stats.get('rows')}",
        f"- player_stats_joined_to_lineup:     {stats.get('rows', 0) - stats.get('pids_not_in_lineup', 0)}",
        f"- starter_profile_stats_coverage:    {stats.get('starter_profile_stats_coverage')}",
        f"- full_lineup_profile_stats_coverage:{stats.get('full_lineup_profile_stats_coverage')}",
        f"- stats_type:                        {stats.get('stats_type')}",
        "",
        "Identity:",
        f"- home_team:            {identity.get('home_team')} (canonical_id={identity.get('home_canonical_team_id')})",
        f"- away_team:            {identity.get('away_team')} (canonical_id={identity.get('away_canonical_team_id')})",
        f"- home_team_ids:        {(team_ids.get('details') or {}).get('home')}",
        f"- away_team_ids:        {(team_ids.get('details') or {}).get('away')}",
        f"- whoscored_match_id:   {pids.get('whoscored_match_id')}",
        f"- fotmob_match_id:      {pids.get('fotmob_match_id')}",
        f"- whoscored_validation: {pids.get('whoscored_validation')}",
        f"- fotmob_validation:    {pids.get('fotmob_validation')}",
        f"- whoscored_url:        {pids.get('whoscored_url')}",
        f"- fotmob_url:           {pids.get('fotmob_url')}",
        "",
        "Managers:",
    ]
    for side in ("home", "away"):
        d = mgr_details.get(side)
        if d:
            lines.append(
                f"- {side}:  {d.get('manager_name')} "
                f"(fotmob_id={d.get('fotmob_manager_id')}, "
                f"canonical_team_id={d.get('canonical_team_id')}, "
                f"canonical_ok={d.get('canonical_ok')}, "
                f"profile={d.get('profile_available')})"
            )
        else:
            lines.append(f"- {side}:  MISSING")
    lines += [
        "",
        "FIFA ranking:",
        f"- home_rank:   {fifa.get('home_rank')} (canonical_team_id={fifa.get('home_canonical_team_id')})",
        f"- away_rank:   {fifa.get('away_rank')} (canonical_team_id={fifa.get('away_canonical_team_id')})",
        f"- ranking_gap: {fifa.get('ranking_gap')}",
        f"- points_gap:  {fifa.get('points_gap')}",
        "",
        "Odds:",
        f"- bookmaker:          {odds.get('bookmaker')}",
        f"- latest_snapshot_at: {odds.get('latest_snapshot_at')}",
        f"- markets_available:  {odds.get('markets_available')}",
        f"- 1x2_home:           {odds_1x2.get('home')}",
        f"- 1x2_draw:           {odds_1x2.get('draw')}",
        f"- 1x2_away:           {odds_1x2.get('away')}",
        f"- over_2_5:           {odds_ou.get('over_2_5')}",
        f"- under_2_5:          {odds_ou.get('under_2_5')}",
        f"- btts_yes:           {odds_btts.get('yes')}",
        f"- btts_no:            {odds_btts.get('no')}",
        f"- overround_1x2:      {odds_1x2.get('overround')}",
        f"- status:             {odds.get('status')}",
        "",
        "Notes:",
        "- no scraping executed",
        "- no prediction changes",
        "- no LLM calls",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit one match graph integrity")
    parser.add_argument("--match-id", required=True)
    parser.add_argument("--strict", action="store_true", help="Run strict consistency cross-checks")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        from backend.services.graph_integrity_service import audit_match_graph

        service_audit = audit_match_graph(db, int(args.match_id), strict=args.strict)
        audit = service_audit.get("_raw") or service_audit
        if args.strict and audit.get("strict"):
            audit = {
                **audit,
                "result": service_audit.get("result"),
                "failures": service_audit.get("failures", []),
                "warnings": service_audit.get("warnings", []),
                "all_failures": service_audit.get("failures", []),
                "ready_for_ui": service_audit.get("ready_for_ui"),
                "ready_for_prematch_analysis": service_audit.get("ready_for_prematch_analysis"),
                "ready_for_prediction_data_layer": service_audit.get("ready_for_prediction_data_layer"),
                "ready_for_prediction_production": service_audit.get("ready_for_prediction_production"),
            }
            print(format_strict_audit(audit))
        else:
            audit = {
                **audit,
                "result": service_audit.get("result"),
                "failures": service_audit.get("failures", []),
                "warnings": service_audit.get("warnings", []),
                "ready_for_ui": service_audit.get("ready_for_ui"),
                "ready_for_prematch_analysis": service_audit.get("ready_for_prematch_analysis"),
                "ready_for_prediction_data_layer": service_audit.get("ready_for_prediction_data_layer"),
                "ready_for_prediction_production": service_audit.get("ready_for_prediction_production"),
            }
            print(format_audit(audit))
    finally:
        db.close()


if __name__ == "__main__":
    main()
