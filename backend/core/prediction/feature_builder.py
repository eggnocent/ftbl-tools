"""
PredictionFeatureBuilder — Phase 1, snapshot only.

Builds a structured feature dict from DB without calling any prediction math,
LLM, or scraping. Safe to call pre-match or post-match (read-only, no commit).

Usage:
    from backend.core.prediction.feature_builder import build_prediction_features
    features = build_prediction_features(db, match_id, mode="snapshot")
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from backend.core.prediction.feature_registry import FEATURE_VERSION

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# ── Builder version ───────────────────────────────────────────────────────────
_FEATURE_BUILDER_VERSION = "prediction_feature_builder_v1"

# ── NT sentinel ───────────────────────────────────────────────────────────────
_NT_COMPETITIONS: set[str] = set()
_FULLY_NEUTRAL_TOURNAMENTS: set[str] = {
    "FIFA World Cup",
    "Copa America",
    "EURO",
    "Africa Cup of Nations",
    "AFC Asian Cup",
    "FIFA Friendlies",
}


def _nt_competitions() -> set[str]:
    global _NT_COMPETITIONS
    if not _NT_COMPETITIONS:
        try:
            from backend.scraper.espn import NT_COMPETITIONS as _nt
            _NT_COMPETITIONS = set(_nt)
        except Exception:
            pass
    return _NT_COMPETITIONS


def _is_nt(league: str | None) -> bool:
    return bool(league and league in _nt_competitions())


def _is_neutral_or_tournament(league: str | None) -> bool:
    if not league:
        return False
    if league in _FULLY_NEUTRAL_TOURNAMENTS:
        return True
    return _is_nt(league)


# ── Sentinel seasons (backtest only) — exclude from prod queries ──────────────
_SENTINEL_SEASONS = ("PIT", "NT_PIT")


# ── Match section ─────────────────────────────────────────────────────────────
def _build_match_section(match) -> dict:
    return {
        "match_id": match.id,
        "home_team": match.home_team,
        "away_team": match.away_team,
        "home_canonical_team_id": getattr(match, "home_canonical_team_id", None),
        "away_canonical_team_id": getattr(match, "away_canonical_team_id", None),
        "match_date": match.match_date.isoformat() if match.match_date else None,
        "league": match.league,
        "status": match.status,
        "is_national_team_match": _is_nt(match.league),
        "is_neutral_or_tournament_context": _is_neutral_or_tournament(match.league),
    }


# ── TeamStats query ───────────────────────────────────────────────────────────
def _query_team_stats(db: "Session", team_name: str, league: str):
    """Ambil TeamStats terbaru — sama logika query dengan prediction_service."""
    try:
        from sqlalchemy import or_
        from backend.models.database import TeamStats
        from backend.scraper.espn import canonical_season

        base = db.query(TeamStats).filter(
            TeamStats.team_name == team_name,
            TeamStats.league == league,
        )
        # NT: don't filter by season (sentinel "NT")
        if _is_nt(league):
            row = base.filter(
                TeamStats.season.notin_(_SENTINEL_SEASONS)
            ).order_by(TeamStats.season.desc()).first()
        else:
            season = canonical_season(league)
            row = base.filter(TeamStats.season == season).first()
            if row is None:
                row = base.filter(
                    or_(
                        TeamStats.season.is_(None),
                        TeamStats.season.notin_(_SENTINEL_SEASONS),
                    )
                ).order_by(TeamStats.season.desc()).first()
        return row
    except Exception as e:
        logger.debug(f"[FeatureBuilder] _query_team_stats failed ({team_name}/{league}): {e}")
        return None


# ── team_strength section ─────────────────────────────────────────────────────
def _build_team_strength(ts) -> dict:
    """Extract fields from TeamStats row. Null if not available — never fake 0."""
    null_dict = {k: None for k in [
        "xg_per_match", "xga_per_match", "goals_per_match", "goals_against_per_match",
        "shots_per_match", "shots_on_target_per_match", "shots_against_per_match",
        "possession", "pass_accuracy", "tackles", "interceptions", "clearances",
        "aerial_win_rate", "dribble_success_rate", "yellow_cards", "red_cards",
        "apps", "stage_name", "field_completeness", "provider_confidence", "stats_source",
    ]}
    if ts is None:
        return null_dict

    def _f(val) -> float | None:
        """Float, returning None for zero (no data sentinel)."""
        if val is None:
            return None
        try:
            v = float(val)
            return None if v == 0.0 else v
        except (TypeError, ValueError):
            return None

    def _fnz(val) -> float | None:
        """Float, keeping 0.0 for rates that can legitimately be zero."""
        if val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    mp = ts.matches_played or None
    goals_pm = None
    if ts.avg_goals_for is not None:
        goals_pm = float(ts.avg_goals_for) or None
    elif mp and ts.goals_for:
        goals_pm = round(ts.goals_for / mp, 3)

    goals_against_pm = None
    if ts.avg_goals_against is not None:
        goals_against_pm = float(ts.avg_goals_against) or None
    elif mp and ts.goals_against:
        goals_against_pm = round(ts.goals_against / mp, 3)

    return {
        "xg_per_match": _f(ts.xg_per_match),
        "xga_per_match": _f(ts.xga_per_match),
        "goals_per_match": goals_pm,
        "goals_against_per_match": goals_against_pm,
        "shots_per_match": _f(ts.avg_shots),
        "shots_on_target_per_match": _f(ts.avg_shots_on_target),
        "shots_against_per_match": None,  # not stored in TeamStats currently
        "possession": _fnz(ts.avg_possession),
        "pass_accuracy": _fnz(getattr(ts, "accurate_passes_pct", None)),
        "tackles": _f(getattr(ts, "tackles_pm", None)),
        "interceptions": _f(getattr(ts, "interceptions_pm", None)),
        "clearances": _f(getattr(ts, "clearances_pm", None)),
        "aerial_win_rate": _fnz(getattr(ts, "sc_aerial_duels_won_pct", None)),
        "dribble_success_rate": None,  # not stored in current schema
        "yellow_cards": _f(ts.avg_yellow_cards),
        "red_cards": _f(ts.avg_red_cards),
        "apps": mp,
        "stage_name": getattr(ts, "stage_name", None),
        "field_completeness": getattr(ts, "field_completeness", None),
        "provider_confidence": getattr(ts, "provider_confidence", None),
        "stats_source": getattr(ts, "stats_source", None) or "understat_or_sofascore",
    }


# ── team_stats_condition section ──────────────────────────────────────────────
def _build_team_stats_condition(ts, league: str | None, side: str) -> dict:
    """Document venue condition selected and why."""
    is_nt_match = _is_nt(league)
    fully_neutral = (league in _FULLY_NEUTRAL_TOURNAMENTS) if league else False

    if fully_neutral:
        selected_condition = "neutral_blend"
        reason = "FULLY_NEUTRAL_TOURNAMENT: no venue split applicable"
        overall_w, home_w, away_w = 1.0, 0.0, 0.0
    elif is_nt_match:
        selected_condition = "neutral_blend"
        reason = "NATIONAL_TEAM_QUALIFIER_OR_NL: 50% overall blend"
        overall_w, home_w, away_w = 0.50, 0.50, 0.50
    else:
        # Domestic / club: check venue split availability
        has_venue = False
        if ts is not None:
            venue_field = ts.xg_home_pm if side == "home" else ts.xg_away_pm
            has_venue = venue_field is not None

        if has_venue:
            selected_condition = side  # "home" or "away"
            reason = f"DOMESTIC_LEAGUE_VENUE_SPLIT: {side} venue stats available"
            overall_w = 0.0
            home_w = 1.0 if side == "home" else 0.0
            away_w = 1.0 if side == "away" else 0.0
        else:
            selected_condition = "fallback_overall"
            reason = f"DOMESTIC_FALLBACK: {side} venue split not available in DB"
            overall_w, home_w, away_w = 1.0, 0.0, 0.0

    apps_overall = ts.matches_played if ts else None

    return {
        "selected_condition": selected_condition,
        "reason": reason,
        "overall_weight": overall_w,
        "home_weight": home_w,
        "away_weight": away_w,
        "apps_available_overall": apps_overall,
        "apps_available_venue": None,  # not stored separately in current schema
    }


# ── history_context section ───────────────────────────────────────────────────
def _build_history_context(db: "Session", match) -> dict:
    base: dict = {
        "source": "db",
        "previous_meetings_count": None,
        "home_recent_form_count": None,
        "away_recent_form_count": None,
        "home_recent_points": None,
        "away_recent_points": None,
        "home_recent_goals_for": None,
        "home_recent_goals_against": None,
        "away_recent_goals_for": None,
        "away_recent_goals_against": None,
        "form_source": "db_match_history",
    }
    try:
        from backend.models.database import HeadToHead, Match as MatchModel
        from sqlalchemy import or_

        # H2H meetings count
        h2h_count = db.query(HeadToHead).filter(
            or_(
                (HeadToHead.home_team == match.home_team) & (HeadToHead.away_team == match.away_team),
                (HeadToHead.home_team == match.away_team) & (HeadToHead.away_team == match.home_team),
            )
        ).count()
        base["previous_meetings_count"] = h2h_count

        # Recent form from Match history (last 5)
        def _recent_stats(team_name: str, league: str, n: int = 5):
            matches = (
                db.query(MatchModel)
                .filter(
                    MatchModel.league == league,
                    MatchModel.status == "finished",
                    MatchModel.home_score.isnot(None),
                    MatchModel.away_score.isnot(None),
                    or_(MatchModel.home_team == team_name, MatchModel.away_team == team_name),
                )
                .order_by(MatchModel.match_date.desc())
                .limit(n)
                .all()
            )
            count = len(matches)
            if count == 0:
                return 0, None, None, None
            points = gf = ga = 0
            for m in matches:
                is_home = m.home_team == team_name
                scored = m.home_score if is_home else m.away_score
                conceded = m.away_score if is_home else m.home_score
                gf += scored
                ga += conceded
                if scored > conceded:
                    points += 3
                elif scored == conceded:
                    points += 1
            return count, points, gf, ga

        hc, hp, hgf, hga = _recent_stats(match.home_team, match.league)
        ac, ap, agf, aga = _recent_stats(match.away_team, match.league)

        base.update({
            "home_recent_form_count": hc,
            "away_recent_form_count": ac,
            "home_recent_points": hp,
            "away_recent_points": ap,
            "home_recent_goals_for": hgf,
            "home_recent_goals_against": hga,
            "away_recent_goals_for": agf,
            "away_recent_goals_against": aga,
        })
    except Exception as e:
        logger.debug(f"[FeatureBuilder] history_context failed: {e}")
    return base


# ── lineup_context section ────────────────────────────────────────────────────
def _build_lineup_context(db: "Session", match_id: int) -> dict:
    base: dict = {
        "source": "fotmob_lineup_graph",
        "lineup_available": False,
        "home_formation": None,
        "away_formation": None,
        "home_starters_count": None,
        "away_starters_count": None,
        "total_lineup_players": None,
        "home_manager_name": None,
        "away_manager_name": None,
    }
    try:
        from backend.models.database import FotMobMatchLineup, FotMobMatchLineupPlayer

        teams = db.query(FotMobMatchLineup).filter(
            FotMobMatchLineup.match_id == str(match_id)
        ).all()
        players = db.query(FotMobMatchLineupPlayer).filter(
            FotMobMatchLineupPlayer.match_id == str(match_id)
        ).all()

        if not teams and not players:
            return base

        team_by_side = {t.side: t for t in teams}
        h_team = team_by_side.get("home")
        a_team = team_by_side.get("away")
        h_starters = sum(1 for p in players if p.side == "home" and p.lineup_role == "starter")
        a_starters = sum(1 for p in players if p.side == "away" and p.lineup_role == "starter")

        base.update({
            "lineup_available": True,
            "home_formation": h_team.formation if h_team else None,
            "away_formation": a_team.formation if a_team else None,
            "home_starters_count": h_starters,
            "away_starters_count": a_starters,
            "total_lineup_players": len(players),
            "home_manager_name": (
                getattr(h_team, "manager_name", None) or getattr(h_team, "coach_name", None)
            ) if h_team else None,
            "away_manager_name": (
                getattr(a_team, "manager_name", None) or getattr(a_team, "coach_name", None)
            ) if a_team else None,
        })
    except Exception as e:
        logger.debug(f"[FeatureBuilder] lineup_context failed: {e}")
    return base


# ── player_context section ────────────────────────────────────────────────────
def _build_player_context(db: "Session", match_id: int, match) -> dict:
    """Delegates to snapshot_builder._fotmob_player_join_section for governance."""
    base: dict = {
        "ui_stats": {
            "display_allowed": False,
            "safe_as_prematch_candidate": False,
            "source": "FotMobMatchPlayerStats",
            "data_type": "no_data",
        },
        "prediction_stats": {
            "prediction_allowed": False,
            "shadow_allowed": False,
            "production_allowed": False,
            "reason": "no_lineup_players",
            "joined_season_stats": 0,
            "joined_provider_exact": 0,
            "joined_heuristic": 0,
            "joined_candidate": 0,
            "provider_exact_coverage": None,
            "heuristic_coverage": None,
        },
    }
    try:
        from backend.core.prediction.snapshot_builder import _fotmob_player_join_section

        pj = _fotmob_player_join_section(
            db, match_id,
            match_status=getattr(match, "status", None),
            kickoff_at=getattr(match, "match_date", None),
        )
        ui = pj.get("player_stats_ui") or {}
        pred = pj.get("player_stats_prediction") or {}
        joined = pred.get("joined_season_stats", 0) or 0
        heuristic = pred.get("joined_heuristic_approved", 0) or 0

        base["ui_stats"] = {
            "display_allowed": ui.get("display_allowed", False),
            "safe_as_prematch_candidate": ui.get("safe_as_prematch_candidate", False),
            "source": "FotMobMatchPlayerStats",
            "data_type": ui.get("data_type", "no_data"),
        }
        base["prediction_stats"] = {
            "prediction_allowed": pred.get("prediction_allowed", False),
            "shadow_allowed": pred.get("shadow_allowed", False),
            "production_allowed": pred.get("production_allowed", False),
            "reason": pred.get("reason", "no_data"),
            "joined_season_stats": joined,
            "joined_provider_exact": pred.get("joined_provider_exact", 0) or 0,
            "joined_heuristic": heuristic,
            "joined_candidate": pred.get("joined_candidate", 0) or 0,
            "provider_exact_coverage": pred.get("provider_exact_coverage"),
            "heuristic_coverage": round(heuristic / joined, 3) if joined > 0 else None,
        }
    except Exception as e:
        logger.debug(f"[FeatureBuilder] player_context failed: {e}")
    return base


# ── manager_context section ───────────────────────────────────────────────────
def _build_manager_context(db: "Session", match_id: int) -> dict:
    empty_side: dict = {"manager_name": None, "source": "not_available", "profile_available": False}
    base: dict = {"home": dict(empty_side), "away": dict(empty_side)}
    try:
        from backend.services.fotmob_manager_profile_service import build_manager_context_summary

        mgr = build_manager_context_summary(db, match_id)
        if mgr.get("status") in {"AVAILABLE", "PARTIAL"}:
            for side in ("home", "away"):
                item = mgr.get(side) or {}
                base[side] = {
                    "manager_name": item.get("manager_name"),
                    "source": "fotmob_lineup",
                    "profile_available": bool(item.get("profile_available")),
                }
    except Exception as e:
        logger.debug(f"[FeatureBuilder] manager_context from service failed: {e}")
        # Fall back to lineup table directly
        try:
            from backend.models.database import FotMobMatchLineup
            teams = db.query(FotMobMatchLineup).filter(
                FotMobMatchLineup.match_id == str(match_id)
            ).all()
            for t in teams:
                name = getattr(t, "manager_name", None) or getattr(t, "coach_name", None)
                if t.side in ("home", "away"):
                    base[t.side] = {
                        "manager_name": name,
                        "source": "fotmob_lineup",
                        "profile_available": False,
                    }
        except Exception as e2:
            logger.debug(f"[FeatureBuilder] manager_context lineup fallback failed: {e2}")
    return base


# ── national_team_context section ─────────────────────────────────────────────
def _build_national_team_context(db: "Session", match_id: int, league: str | None) -> dict:
    """Delegates to snapshot_builder._national_team_section."""
    from backend.core.prediction.snapshot_builder import _national_team_section
    return _national_team_section(db, match_id, league)


# ── odds_context section ──────────────────────────────────────────────────────
def _build_odds_context(db: "Session", match_id: int) -> dict:
    base: dict = {
        "bookmaker": "1xBet",
        "latest_snapshot_at": None,
        "market_available_1x2": False,
        "market_available_ou": False,
        "market_available_btts": False,
        "market_available_ah": False,
        "market_available_dc": False,
        "is_stale": False,
        "staleness_hours": None,
        "ready_for_market_selection": False,
        "ready_for_value_bet": False,
    }
    try:
        from backend.models.database import MatchOdds

        raw_odds = db.query(MatchOdds).filter(MatchOdds.match_id == match_id).all()
        if not raw_odds:
            return base

        fetched_at = max((o.fetched_at for o in raw_odds if o.fetched_at), default=None)
        if fetched_at:
            now = datetime.now(timezone.utc)
            fa = fetched_at if fetched_at.tzinfo else fetched_at.replace(tzinfo=timezone.utc)
            staleness_h = (now - fa).total_seconds() / 3600
            is_stale = staleness_h > 6
            base["latest_snapshot_at"] = fa.isoformat()
            base["is_stale"] = is_stale
            base["staleness_hours"] = round(staleness_h, 1)
        else:
            is_stale = False

        # Market availability from DB rows
        markets_in_db = {o.market for o in raw_odds}
        has_1x2 = bool({"h2h", "1x2"} & markets_in_db)
        has_ou = bool({"totals", "over_under"} & markets_in_db)
        has_btts = "btts" in markets_in_db
        has_ah = bool({"spreads", "asian_handicap"} & markets_in_db)
        has_dc = "double_chance" in markets_in_db

        base.update({
            "market_available_1x2": has_1x2,
            "market_available_ou": has_ou,
            "market_available_btts": has_btts,
            "market_available_ah": has_ah,
            "market_available_dc": has_dc,
        })

        ready_selection = has_1x2 and not is_stale
        base["ready_for_market_selection"] = ready_selection
        base["ready_for_value_bet"] = ready_selection and has_1x2
    except Exception as e:
        logger.debug(f"[FeatureBuilder] odds_context failed: {e}")
    return base


# ── data_quality section ──────────────────────────────────────────────────────
def _build_data_quality(db: "Session", match_id: int, odds_ctx: dict) -> dict:
    base: dict = {
        "graph_audit_result": "UNKNOWN",
        "prediction_audit_result": "UNKNOWN",
        "failures_count": 0,
        "warnings": [],
        "ready_for_ui": True,
        "ready_for_prematch_analysis": True,
        "ready_for_prediction_data_layer": True,
        "ready_for_prediction_production": False,
        "ready_for_probability_model": True,
        "ready_for_market_selection": odds_ctx.get("ready_for_market_selection", False),
        "ready_for_value_bet": odds_ctx.get("ready_for_value_bet", False),
    }
    try:
        from backend.services.graph_integrity_service import (
            audit_match_graph,
            MatchGraphAuditNotFound,
        )
        audit = audit_match_graph(db, match_id, strict=True)
        result = audit.get("result", "UNKNOWN")
        failures = audit.get("failures") or []
        warnings = audit.get("warnings") or []
        from backend.core.prediction.snapshot_builder import _prediction_audit_classification
        prediction_result, blocking_failures, advisory_failures = _prediction_audit_classification(
            result,
            list(failures),
        )
        base.update({
            "graph_audit_result": result,
            "prediction_audit_result": prediction_result,
            "blocking_failures": blocking_failures,
            "advisory_failures": advisory_failures,
            "failures_count": len(failures),
            "warnings": warnings,
            "ready_for_ui": audit.get("ready_for_ui", True),
            "ready_for_prematch_analysis": audit.get("ready_for_prematch_analysis", True),
            "ready_for_prediction_data_layer": audit.get("ready_for_prediction_data_layer", True),
            "ready_for_prediction_production": audit.get("ready_for_prediction_production", False),
            "ready_for_probability_model": prediction_result in {"PASS", "WARN"},
        })
    except Exception as e:
        logger.debug(f"[FeatureBuilder] data_quality audit failed: {e}")
    return base


# ── Main builder ──────────────────────────────────────────────────────────────
def build_prediction_features(
    db: "Session",
    match_id: int,
    *,
    mode: str = "snapshot",
) -> dict:
    """
    Build a structured snapshot of all prediction features for a match.

    Parameters
    ----------
    db : SQLAlchemy Session
    match_id : int
    mode : str
        "snapshot" — build from DB, no math, no LLM, no write.

    Returns
    -------
    dict with keys: match, team_strength, team_stats_condition, history_context,
                    lineup_context, player_context, manager_context,
                    national_team_context, odds_context, data_quality, feature_meta.

    Invariants:
    - No prediction math changes
    - No final pick changes
    - No market selection changes
    - No LLM call
    - No DB write / auto-persist
    - Null for unavailable fields, never fake 0
    - 1xBet only (no sharp/consensus wording)
    """
    from backend.models.database import Match

    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        return {
            "error": f"Match {match_id} not found",
            "match_id": match_id,
            "feature_meta": {
                "feature_version": FEATURE_VERSION,
                "feature_builder_version": _FEATURE_BUILDER_VERSION,
                "built_at": datetime.now(timezone.utc).isoformat(),
                "mode": mode,
            },
        }

    league = match.league

    # Team stats rows (no math, just DB read)
    home_ts = _query_team_stats(db, match.home_team, league)
    away_ts = _query_team_stats(db, match.away_team, league)

    # Build all sections
    match_section = _build_match_section(match)
    team_strength = {
        "home": _build_team_strength(home_ts),
        "away": _build_team_strength(away_ts),
    }
    team_stats_condition = {
        "home": _build_team_stats_condition(home_ts, league, "home"),
        "away": _build_team_stats_condition(away_ts, league, "away"),
    }
    history_ctx = _build_history_context(db, match)
    lineup_ctx = _build_lineup_context(db, match_id)
    player_ctx = _build_player_context(db, match_id, match)
    manager_ctx = _build_manager_context(db, match_id)

    # Fill manager names from lineup_context if manager_context is empty
    if not manager_ctx.get("home", {}).get("manager_name") and lineup_ctx.get("home_manager_name"):
        manager_ctx.setdefault("home", {})["manager_name"] = lineup_ctx["home_manager_name"]
        manager_ctx["home"]["source"] = "fotmob_lineup"
    if not manager_ctx.get("away", {}).get("manager_name") and lineup_ctx.get("away_manager_name"):
        manager_ctx.setdefault("away", {})["manager_name"] = lineup_ctx["away_manager_name"]
        manager_ctx["away"]["source"] = "fotmob_lineup"

    nt_ctx = _build_national_team_context(db, match_id, league)
    odds_ctx = _build_odds_context(db, match_id)
    data_quality = _build_data_quality(db, match_id, odds_ctx)

    return {
        "match": match_section,
        "team_strength": team_strength,
        "team_stats_condition": team_stats_condition,
        "history_context": history_ctx,
        "lineup_context": lineup_ctx,
        "player_context": player_ctx,
        "manager_context": manager_ctx,
        "national_team_context": nt_ctx,
        "odds_context": odds_ctx,
        "data_quality": data_quality,
        "feature_meta": {
            "feature_version": FEATURE_VERSION,
            "feature_builder_version": _FEATURE_BUILDER_VERSION,
            "built_at": datetime.now(timezone.utc).isoformat(),
            "mode": mode,
        },
    }
