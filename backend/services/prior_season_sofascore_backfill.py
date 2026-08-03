"""Safe, resumable backfill of prior-season SofaScore team statistics.

This module deliberately keeps historical writes out of the current-season
dashboard endpoints.  Every write is scoped by the canonical target season and
the provider season ID is resolved before the first request for team statistics.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable
from uuid import uuid4

from sqlalchemy import or_

from backend.core.prediction.seasonal_stats_blend import prior_season_key
from backend.models.database import Match, MatchLineup, MatchStatistics, TeamStats
from backend.services.team_identity_service import normalize_team_name
from backend.scraper.espn import (
    CUP_LEAGUES,
    TIERED_LEAGUES,
    canonical_season,
    season_date_bounds,
)
from backend.scraper.sofascore import LEAGUES as SOFASCORE_LEAGUES
from backend.scraper.sofascore_http import SofascoreChallengeError
from backend.scraper.sofascore_team_stats import (
    discover_league_season_teams,
    discover_league_seasons,
)


_INTERNATIONAL_OR_CUP = {
    *CUP_LEAGUES,
    "Champions League", "Europa League", "Conference League",
    "CONMEBOL Libertadores", "CONMEBOL Sudamericana",
    "Concacaf Champions Cup", "Concacaf League", "AFC Champions League Elite",
}

# Match rows are normally ESPN-labelled while SofaScore TeamStats use these
# canonical labels.  This mirrors the existing venue-xG materializer.
_TEAM_STATS_TO_MATCH_LEAGUE = {
    "A-League Men": "Australian A-League Men",
    "ISL": "Indian Super League",
    "Liga BetPlay": "Colombian Primera A",
    "Liga Profesional": "Argentine Liga Profesional",
    "Primera Nacional": "Argentine Nacional B",
    "Brasileirão Série B": "Brazilian Serie B",
}

# These competitions are deliberately handled through the audited historical
# backfill path first.  They must not be promoted to the routine Tier-B refresh
# until an applied run proves complete native xG *and* xGA coverage.
PRIOR_XG_BACKFILL_CANDIDATES = ("Primera Nacional",)


def domestic_sofascore_leagues() -> list[str]:
    """Production prediction leagues with verified domestic scope.

    The broader SofaScore catalog contains stale/misassigned tournament IDs
    (for example a label currently pointing at a Croatian amateur league). The
    prediction tier list is the safe operational boundary for an apply run.
    """
    verified = {
        league for league in TIERED_LEAGUES
        if league in SOFASCORE_LEAGUES and league not in _INTERNATIONAL_OR_CUP
    }
    # Candidate leagues remain outside TIER_B_LEAGUES/REFRESH_LEAGUES until
    # their coverage gate is met; including them here makes the safe CLI
    # backfill discoverable and repeatable without silently changing production
    # refresh behaviour.
    verified.update(
        league for league in PRIOR_XG_BACKFILL_CANDIDATES
        if league in SOFASCORE_LEAGUES
    )
    return sorted(verified)


def _safe_ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _rows_for_target(db, league: str, season: str) -> list[TeamStats]:
    return db.query(TeamStats).filter(
        TeamStats.league == league,
        TeamStats.season == season,
    ).all()


def _coverage(rows: Iterable[TeamStats]) -> dict[str, Any]:
    entries = list(rows)
    total = len(entries)
    # Legacy data may contain a valid provider xG layer in generic fields
    # (Understat/TSDL or a prior venue-xG materialization).  The backfill is
    # gap-filling, not a reason to re-scrape a complete prior season merely
    # because it predates the newer ``sc_*`` columns.
    xg = sum(1 for row in entries if row.sc_xg_per_match is not None or row.xg_per_match is not None)
    xga = sum(1 for row in entries if row.sc_xga_per_match is not None or row.xga_per_match is not None)
    sofa_xg = sum(1 for row in entries if row.sc_xg_per_match is not None)
    sofa_xga = sum(1 for row in entries if row.sc_xga_per_match is not None)
    return {
        "team_stats_rows": total,
        "xg_rows": xg,
        "xga_rows": xga,
        "sofascore_xg_rows": sofa_xg,
        "sofascore_xga_rows": sofa_xga,
        "xg_coverage": _safe_ratio(xg, total),
        "xga_coverage": _safe_ratio(xga, total),
    }


def _routine_refresh_gate(
    coverage: dict[str, Any],
    *,
    provider_team_count: int,
    unmapped: Iterable[str] = (),
) -> tuple[bool, str]:
    """Return the explicit promotion decision for an audited candidate league."""
    if provider_team_count <= 0:
        return False, "NO_ACTIVE_PROVIDER_TEAMS"
    if coverage["team_stats_rows"] != provider_team_count:
        return False, "TEAM_MAPPING_INCOMPLETE"
    if coverage["xg_rows"] != coverage["team_stats_rows"]:
        return False, "NATIVE_XG_INCOMPLETE"
    if coverage["xga_rows"] != coverage["team_stats_rows"]:
        return False, "NATIVE_XGA_INCOMPLETE"
    if list(unmapped):
        return False, "UNMAPPED_PROVIDER_TEAMS"
    return True, "ELIGIBLE"


def _event_datetime(event: dict[str, Any]) -> datetime | None:
    timestamp = event.get("startTimestamp")
    try:
        return datetime.utcfromtimestamp(int(timestamp)) if timestamp is not None else None
    except (TypeError, ValueError, OSError):
        return None


def _finished_event_team_ids(events: Iterable[dict[str, Any]]) -> set[int]:
    """Provider roster, reduced to clubs that actually played that season."""
    result: set[int] = set()
    for event in events:
        if event.get("status", {}).get("type") != "finished":
            continue
        for side in ("homeTeam", "awayTeam"):
            value = event.get(side, {}).get("id")
            try:
                result.add(int(value))
            except (TypeError, ValueError):
                continue
    return result


def _event_team_names(events: Iterable[dict[str, Any]]) -> set[str]:
    result: set[str] = set()
    for event in events:
        if event.get("status", {}).get("type") != "finished":
            continue
        for side in ("homeTeam", "awayTeam"):
            name = event.get(side, {}).get("name")
            if name:
                result.add(normalize_team_name(str(name)))
    return result


def _event_team_id_by_name(events: Iterable[dict[str, Any]]) -> dict[str, int]:
    """Map normalized provider display names to their active provider IDs."""
    result: dict[str, int] = {}
    for event in events:
        if event.get("status", {}).get("type") != "finished":
            continue
        for side in ("homeTeam", "awayTeam"):
            team = event.get(side, {})
            name = normalize_team_name(str(team.get("name") or ""))
            try:
                team_id = int(team.get("id"))
            except (TypeError, ValueError):
                continue
            if name:
                result[name] = team_id
    return result


def _coverage_for_provider_season(
    rows: Iterable[TeamStats],
    *,
    active_team_ids: set[int],
    active_team_names: set[str],
    active_team_id_by_name: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Coverage denominator is the teams that played, never stale roster rows.

    SofaScore's season roster endpoint occasionally includes an affiliated or
    recently moved club that has no event in the requested competition.  Those
    rows are not a prediction baseline and must not prevent a valid season from
    being called complete.
    """
    name_to_id = active_team_id_by_name or {}
    grouped: dict[int, list[TeamStats]] = {}
    for row in rows:
        team_id = None
        if row.sofascore_team_id is not None:
            try:
                candidate = int(row.sofascore_team_id)
                if candidate in active_team_ids:
                    team_id = candidate
            except (TypeError, ValueError):
                pass
        if team_id is None:
            normalized = normalize_team_name(row.team_name)
            team_id = name_to_id.get(normalized)
            if team_id is None and normalized in active_team_names:
                # Backward compatibility for callers that only have names.
                # Names are unique within a domestic season in current data.
                team_id = -len(grouped) - 1
        if team_id is not None:
            grouped.setdefault(team_id, []).append(row)

    # Several historical aliases can resolve to the same active club.  A team
    # is covered once, while each metric is considered available if any trusted
    # alias row has it.  This keeps a duplicate display name from inflating the
    # denominator or concealing a genuine missing team.
    total = len(grouped)
    xg = sum(any(row.sc_xg_per_match is not None or row.xg_per_match is not None for row in values) for values in grouped.values())
    xga = sum(any(row.sc_xga_per_match is not None or row.xga_per_match is not None for row in values) for values in grouped.values())
    sofa_xg = sum(any(row.sc_xg_per_match is not None for row in values) for values in grouped.values())
    sofa_xga = sum(any(row.sc_xga_per_match is not None for row in values) for values in grouped.values())
    raw_rows = sum(len(values) for values in grouped.values())
    return {
        "team_stats_rows": total,
        "xg_rows": xg,
        "xga_rows": xga,
        "sofascore_xg_rows": sofa_xg,
        "sofascore_xga_rows": sofa_xga,
        "xg_coverage": _safe_ratio(xg, total),
        "xga_coverage": _safe_ratio(xga, total),
        "duplicate_alias_rows": raw_rows - total,
    }


def ingest_historical_fixtures_for_season(
    db,
    *,
    team_stats_league: str,
    season: str,
    events: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    """Upsert finished provider events before historical team/xG materialization.

    The primary key is the provider event ID.  An ESPN row is upgraded only
    after an exact normalized home/away + one-day date match, so distinct games
    cannot be merged by a broad fuzzy team-name guess.  Existing ESPN display
    names are retained; new rows use SofaScore names and IDs as their explicit
    provenance.
    """
    match_league = _TEAM_STATS_TO_MATCH_LEAGUE.get(team_stats_league, team_stats_league)
    finished = [event for event in events if event.get("status", {}).get("type") == "finished"]
    provider_ids = {
        str(event["id"]) for event in finished
        if event.get("id") not in (None, "")
    }
    existing_by_provider = {
        str(row.sofascore_id): row
        for row in db.query(Match).filter(Match.sofascore_id.in_(provider_ids)).all()
        if row.sofascore_id
    } if provider_ids else {}
    start, end = season_date_bounds(season)
    local_rows = db.query(Match).filter(
        Match.league == match_league,
        Match.season == season,
        Match.match_date >= start - timedelta(days=1),
        Match.match_date <= end + timedelta(days=1),
    ).all()

    inserted = updated = skipped = 0
    for event in finished:
        event_id = event.get("id")
        home = event.get("homeTeam", {})
        away = event.get("awayTeam", {})
        home_name, away_name = home.get("name"), away.get("name")
        match_date = _event_datetime(event)
        if event_id in (None, "") or not home_name or not away_name or not match_date:
            skipped += 1
            continue
        row = existing_by_provider.get(str(event_id))
        if row is None:
            home_norm, away_norm = normalize_team_name(home_name), normalize_team_name(away_name)
            candidates = [
                candidate for candidate in local_rows
                if candidate.match_date
                and abs((candidate.match_date - match_date).total_seconds()) <= 36 * 60 * 60
                and normalize_team_name(candidate.home_team) == home_norm
                and normalize_team_name(candidate.away_team) == away_norm
            ]
            row = candidates[0] if len(candidates) == 1 else None
        score_home = event.get("homeScore", {}).get("current")
        score_away = event.get("awayScore", {}).get("current")
        if row is None:
            row = Match(
                sofascore_id=str(event_id),
                home_team=str(home_name),
                away_team=str(away_name),
                home_team_sofascore_id=home.get("id"),
                away_team_sofascore_id=away.get("id"),
                match_date=match_date,
                league=match_league,
                league_id=str(event.get("tournament", {}).get("uniqueTournament", {}).get("id") or ""),
                season=season,
                status="finished",
                home_score=score_home,
                away_score=score_away,
            )
            db.add(row)
            local_rows.append(row)
            inserted += 1
        else:
            row.sofascore_id = str(event_id)
            row.home_team_sofascore_id = home.get("id") or row.home_team_sofascore_id
            row.away_team_sofascore_id = away.get("id") or row.away_team_sofascore_id
            row.status = "finished"
            row.home_score = score_home if score_home is not None else row.home_score
            row.away_score = score_away if score_away is not None else row.away_score
            updated += 1
    db.commit()
    active_ids = _finished_event_team_ids(finished)
    return {
        "provider_events": len(finished),
        "provider_active_teams": len(active_ids),
        "inserted_matches": inserted,
        "updated_matches": updated,
        "skipped_events": skipped,
    }


def materialize_fixture_baselines_for_missing_teams(
    db,
    *,
    team_stats_league: str,
    season: str,
    events: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    """Create a minimal, explicitly non-xG baseline for active missing teams.

    Some historic SofaScore team-stat pages return 404 although the same team
    has finished events in the exact competition.  Leaving that club without a
    TeamStats row makes coverage and early-season blending fail for a provider
    outage.  Fixture results are first-party, season-scoped evidence for
    appearances and goals, but are deliberately *not* treated as xG/xGA.
    """
    aggregate: dict[int, dict[str, Any]] = {}
    for event in events:
        if event.get("status", {}).get("type") != "finished":
            continue
        home, away = event.get("homeTeam", {}), event.get("awayTeam", {})
        home_score = event.get("homeScore", {}).get("current")
        away_score = event.get("awayScore", {}).get("current")
        if home_score is None or away_score is None:
            continue
        for team, own, conceded in ((home, home_score, away_score), (away, away_score, home_score)):
            try:
                team_id = int(team.get("id"))
            except (TypeError, ValueError):
                continue
            name = str(team.get("name") or "").strip()
            if not name:
                continue
            values = aggregate.setdefault(team_id, {
                "team_name": name, "matches": 0, "wins": 0, "draws": 0,
                "losses": 0, "goals_for": 0, "goals_against": 0,
            })
            values["matches"] += 1
            values["goals_for"] += int(own)
            values["goals_against"] += int(conceded)
            if own > conceded:
                values["wins"] += 1
            elif own == conceded:
                values["draws"] += 1
            else:
                values["losses"] += 1

    rows = _rows_for_target(db, team_stats_league, season)
    by_id = {int(row.sofascore_team_id): row for row in rows if row.sofascore_team_id is not None}
    by_name = {normalize_team_name(row.team_name): row for row in rows}
    created: list[str] = []
    for team_id, values in aggregate.items():
        row = by_id.get(team_id) or by_name.get(normalize_team_name(values["team_name"]))
        if row is not None:
            if row.sofascore_team_id is None:
                row.sofascore_team_id = team_id
            continue
        matches = values["matches"]
        row = TeamStats(
            team_name=values["team_name"],
            sofascore_team_id=team_id,
            league=team_stats_league,
            season=season,
            matches_played=matches,
            wins=values["wins"],
            draws=values["draws"],
            losses=values["losses"],
            goals_for=values["goals_for"],
            goals_against=values["goals_against"],
            avg_goals_for=round(values["goals_for"] / matches, 4) if matches else None,
            avg_goals_against=round(values["goals_against"] / matches, 4) if matches else None,
        )
        db.add(row)
        rows.append(row)
        by_id[team_id] = row
        by_name[normalize_team_name(row.team_name)] = row
        created.append(row.team_name)
    db.commit()
    return {"created": sorted(created), "created_count": len(created)}


def build_prior_season_manifest(
    db,
    *,
    leagues: Iterable[str] | None = None,
    session=None,
    target_season: str | None = None,
) -> dict[str, Any]:
    """Read provider season identities and local coverage without writing DB."""
    requested = sorted(set(leagues or domestic_sofascore_leagues()))
    items: list[dict[str, Any]] = []
    for league in requested:
        current = canonical_season(league)
        # Historical replay may need a baseline older than the immediately
        # previous live season.  The explicit target remains exact-provider
        # scoped and is never inferred from a current aggregate.
        target = target_season or prior_season_key(current)
        provider_seasons = discover_league_seasons(league, session=session)
        exact = [item for item in provider_seasons if item.get("season") == target]
        roster = (
            discover_league_season_teams(league, exact[0]["sofascore_season_id"], session=session)
            if len(exact) == 1
            else []
        )
        rows = _rows_for_target(db, league, target) if target else []
        status = "READY" if target and len(exact) == 1 else "SEASON_ID_DISCOVERY_REQUIRED"
        item = {
            "league": league,
            "current_season": current,
            "target_season": target,
            "sofascore_season_id": exact[0]["sofascore_season_id"] if len(exact) == 1 else None,
            "sofascore_season_name": exact[0]["sofascore_season_name"] if len(exact) == 1 else None,
            "provider_matches": len(exact),
            "provider_team_count": len(roster),
            "status": status,
            **_coverage(rows),
        }
        eligible, reason = _routine_refresh_gate(
            item,
            provider_team_count=item["provider_team_count"],
        )
        item["routine_refresh_eligible"] = eligible
        item["routine_refresh_gate_reason"] = reason
        if status == "READY" and eligible:
            item["status"] = "COMPLETE"
        items.append(item)
    return {
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "target": target_season or "immediately_previous_canonical_season",
        "items": items,
        "summary": {
            "leagues": len(items),
            "complete": sum(item["status"] == "COMPLETE" for item in items),
            "ready": sum(item["status"] == "READY" for item in items),
            "blocked": sum(item["status"] == "SEASON_ID_DISCOVERY_REQUIRED" for item in items),
        },
    }


def _target_matches(db, team_stats_league: str, season: str) -> list[Match]:
    start, end = season_date_bounds(season)
    match_league = _TEAM_STATS_TO_MATCH_LEAGUE.get(team_stats_league, team_stats_league)
    return (
        db.query(Match)
        .outerjoin(MatchStatistics, MatchStatistics.match_id == Match.id)
        .filter(
            Match.league == match_league,
            Match.season == season,
            Match.status == "finished",
            Match.match_date >= start,
            Match.match_date <= end,
            or_(
                MatchStatistics.id.is_(None),
                MatchStatistics.home_xg.is_(None),
                MatchStatistics.away_xg.is_(None),
            ),
        )
        .order_by(Match.match_date, Match.id)
        .all()
    )


def _save_match_xg(db, result: dict[str, Any]) -> bool:
    """Persist provider-owned match xG; missing xG stays retryable (no sentinel)."""
    match_id = result["match_id"]
    home_xg = result.get("home_xg")
    away_xg = result.get("away_xg")
    if home_xg is None or away_xg is None:
        return False
    stats = db.query(MatchStatistics).filter(MatchStatistics.match_id == match_id).first()
    if not stats:
        stats = MatchStatistics(match_id=match_id)
        db.add(stats)
    stats.home_xg = home_xg
    stats.away_xg = away_xg
    event_id = result.get("event_id")
    if event_id:
        lineup = db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()
        if not lineup:
            lineup = MatchLineup(match_id=match_id)
            db.add(lineup)
        if not lineup.sofascore_event_id:
            lineup.sofascore_event_id = event_id
    return True


def backfill_match_xg_for_season(
    db,
    *,
    team_stats_league: str,
    season: str,
    provider_season_id: int | None = None,
    fetch=None,
) -> dict[str, Any]:
    """Fill only missing xG for finished target-season matches, then materialize xGA.

    ``fetch`` is injectable for tests and receives the same match-input shape as
    ``batch_fetch_match_stats``.  It must raise ``SofascoreChallengeError`` so
    callers can stop the whole run safely rather than continue hammering API.
    """
    from backend.scraper.sofascore import (
        LEAGUES as SOFASCORE_TOURNAMENTS,
        batch_fetch_match_stats,
        batch_fetch_match_stats_for_season,
    )
    from backend.api.routes import _compute_venue_xg_from_stats

    pending = _target_matches(db, team_stats_league, season)
    match_league = _TEAM_STATS_TO_MATCH_LEAGUE.get(team_stats_league, team_stats_league)
    if not pending:
        updated = _compute_venue_xg_from_stats(match_league, db, season=season)
        return {"pending_matches": 0, "resolved_matches": 0, "teams_updated": updated}

    payload = [
        {"match_id": row.id, "home_team": row.home_team, "away_team": row.away_team, "match_date": row.match_date}
        for row in pending
    ]
    if fetch is not None:
        results = fetch(payload, raise_on_challenge=True)
    elif provider_season_id is not None and SOFASCORE_TOURNAMENTS.get(team_stats_league):
        results = batch_fetch_match_stats_for_season(
            SOFASCORE_TOURNAMENTS[team_stats_league],
            provider_season_id,
            payload,
            raise_on_challenge=True,
        )
    else:
        # Compatibility fallback for callers without provider season metadata.
        results = batch_fetch_match_stats(payload, raise_on_challenge=True)
    resolved = sum(1 for result in results if _save_match_xg(db, result))
    db.commit()
    updated = _compute_venue_xg_from_stats(match_league, db, season=season)
    return {
        "pending_matches": len(pending),
        "provider_results": len(results),
        "resolved_matches": resolved,
        "teams_updated": updated,
    }


def run_prior_season_backfill(
    db,
    *,
    manifest: dict[str, Any],
    session,
    resume: bool = True,
    fetch_match_xg=None,
    fetch_season_events=None,
    include_match_xg: bool = True,
) -> dict[str, Any]:
    """Execute a manifest.  A provider challenge is intentionally propagated."""
    from backend.api.routes import _save_sofascore_team_stats

    results: list[dict[str, Any]] = []
    for item in manifest.get("items", []):
        if item.get("status") == "SEASON_ID_DISCOVERY_REQUIRED":
            results.append({**item, "run_status": "SKIPPED_NO_EXACT_PROVIDER_SEASON"})
            continue
        if resume and item.get("status") == "COMPLETE":
            results.append({**item, "run_status": "SKIPPED_COMPLETE"})
            continue
        league = item["league"]
        season = item["target_season"]
        try:
            if fetch_season_events is None:
                from backend.scraper.sofascore import LEAGUES as SOFASCORE_TOURNAMENTS, fetch_season_events as _fetch
                tournament_id = SOFASCORE_TOURNAMENTS.get(league)
                events = _fetch(
                    tournament_id,
                    item["sofascore_season_id"],
                    raise_on_challenge=True,
                ) if tournament_id else []
            else:
                events = fetch_season_events(league, item["sofascore_season_id"])
            fixture_ingest = ingest_historical_fixtures_for_season(
                db,
                team_stats_league=league,
                season=season,
                events=events,
            )
            active_team_ids = _finished_event_team_ids(events)
            active_team_names = _event_team_names(events)
            active_team_id_by_name = _event_team_id_by_name(events)
            rows = _rows_for_target(db, league, season)
            coverage_before = _coverage_for_provider_season(
                rows,
                active_team_ids=active_team_ids,
                active_team_names=active_team_names,
                active_team_id_by_name=active_team_id_by_name,
            ) if active_team_ids else _coverage(rows)
            # A prior run may be incomplete only because native xG is absent.
            # Do not re-request every team statistics endpoint in phase 1 when
            # the active-season roster already has a complete TeamStats layer.
            if (
                active_team_ids
                and coverage_before["team_stats_rows"] == fixture_ingest["provider_active_teams"]
            ):
                saved = {
                    "league": league,
                    "expected_teams": fixture_ingest["provider_active_teams"],
                    "fetched_teams": coverage_before["team_stats_rows"],
                    "saved_teams": 0,
                    "coverage": 1.0,
                    "unmapped": [],
                    "status": "SKIPPED_TEAM_STATS_ALREADY_COMPLETE",
                }
            else:
                saved = _save_sofascore_team_stats(
                    league,
                    session=session,
                    season=season,
                    sofa_season_id=item["sofascore_season_id"],
                    strict_roster_match=True,
                    allow_verified_provider_roster_create=bool(active_team_ids),
                )
            fixture_baseline = materialize_fixture_baselines_for_missing_teams(
                db,
                team_stats_league=league,
                season=season,
                events=events,
            )
            db.expire_all()
            rows = _rows_for_target(db, league, season)
            coverage = _coverage_for_provider_season(
                rows,
                active_team_ids=active_team_ids,
                active_team_names=active_team_names,
                active_team_id_by_name=active_team_id_by_name,
            ) if active_team_ids else _coverage(rows)
            if include_match_xg and (
                coverage["team_stats_rows"]
                and (
                    coverage["xg_rows"] < coverage["team_stats_rows"]
                    or coverage["xga_rows"] < coverage["team_stats_rows"]
                )
            ):
                xg = backfill_match_xg_for_season(
                    db,
                    team_stats_league=league,
                    season=season,
                    provider_season_id=item.get("sofascore_season_id"),
                    fetch=fetch_match_xg,
                )
            else:
                xg = {
                    "pending_matches": 0,
                    "resolved_matches": 0,
                    "teams_updated": 0,
                    "status": (
                        "SKIPPED_XG_ALREADY_COMPLETE"
                        if include_match_xg
                        else "DEFERRED_TO_EVENT_XG_PHASE"
                    ),
                }
            rows = _rows_for_target(db, league, season)
            coverage = _coverage_for_provider_season(
                rows,
                active_team_ids=active_team_ids,
                active_team_names=active_team_names,
                active_team_id_by_name=active_team_id_by_name,
            ) if active_team_ids else _coverage(rows)
            eligible, gate_reason = _routine_refresh_gate(
                coverage,
                provider_team_count=fixture_ingest["provider_active_teams"],
                unmapped=saved.get("unmapped") or (),
            )
            results.append({
                "league": league,
                "target_season": season,
                "run_status": "COMPLETE" if complete else "PARTIAL",
                "team_stats": saved,
                "fixture_ingest": fixture_ingest,
                "fixture_baseline": fixture_baseline,
                "match_xg": xg,
                "routine_refresh_eligible": eligible,
                "routine_refresh_gate_reason": gate_reason,
                **coverage,
            })
        except SofascoreChallengeError:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            results.append({
                "league": league,
                "target_season": season,
                "run_status": "FAILED",
                "error": str(exc),
            })
    return {"run_id": f"prior-season-sofascore:{uuid4().hex}", "items": results}


__all__ = [
    "backfill_match_xg_for_season",
    "build_prior_season_manifest",
    "domestic_sofascore_leagues",
    "PRIOR_XG_BACKFILL_CANDIDATES",
    "run_prior_season_backfill",
]
