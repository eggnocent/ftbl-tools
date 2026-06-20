"""
Prediction snapshot builder — freeze prematch state before math runs.

Dibangun SEBELUM ensemble/LLM, simpan di Prediction rows setelah selesai.
Tidak mengubah production pick — hanya observability + corpus collection.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from backend.core.prediction.feature_registry import FEATURE_VERSION, MODEL_VERSION

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

_NT_COMPETITIONS: set[str] = set()   # populated lazily from espn.py sentinel


def _nt_competitions() -> set[str]:
    global _NT_COMPETITIONS
    if not _NT_COMPETITIONS:
        try:
            from backend.scraper.espn import NT_COMPETITIONS as _nt
            _NT_COMPETITIONS = set(_nt)
        except Exception:
            pass
    return _NT_COMPETITIONS


# ── FIFA rank tier buckets ────────────────────────────────────────────────────
def _fifa_tier(rank: int | None) -> str | None:
    if rank is None:
        return None
    if rank <= 10:
        return "top10"
    if rank <= 50:
        return "11-50"
    if rank <= 100:
        return "51-100"
    return "100+"


# ── Provider IDs from graph tables ────────────────────────────────────────────
def _resolve_provider_ids(db: "Session", match_id: int, match) -> dict:
    """Pull fotmob_match_id, whoscored IDs, mapping_status from graph tables."""
    providers: dict[str, Any] = {}
    try:
        from backend.models.database import MatchProviderIds
        pid = db.query(MatchProviderIds).filter(
            MatchProviderIds.match_id == str(match_id)
        ).first()
        if pid:
            providers["fotmob_match_id"] = pid.fotmob_match_id
            providers["whoscored_match_id"] = pid.whoscored_match_id
    except Exception as e:
        logger.debug(f"[Snapshot] provider ids lookup failed: {e}")
    providers["whoscored_url"] = getattr(match, "whoscored_url", None)
    providers["mapping_status"] = getattr(match, "mapping_status", None)
    return providers


# ── Source lineage ────────────────────────────────────────────────────────────
def _resolve_source_lineage(
    db: "Session",
    match_id: int,
    home_stats: dict,
    away_stats: dict,
    home_lineup: dict | None,
    market_odds: dict | None,
    history_ctx: dict | None,
) -> dict:
    sources: dict[str, Any] = {}

    # team statistics source
    sources["team_statistics_home"] = home_stats.get("stats_source") or "unknown"
    sources["team_statistics_away"] = away_stats.get("stats_source") or "unknown"

    # history context
    if history_ctx and history_ctx.get("status") == "AVAILABLE":
        sources["history_context"] = history_ctx.get("source") or "unknown"
        if history_ctx.get("fallback_source"):
            sources["form_source"] = history_ctx["fallback_source"]
            sources["form_fallback_reason"] = history_ctx.get("fallback_reason")
        else:
            sources["form_source"] = history_ctx.get("form_source") or history_ctx.get("source") or "unknown"
    else:
        sources["history_context"] = "not_available"
        sources["form_source"] = "unknown"

    # lineup
    sources["lineup"] = "fotmob" if home_lineup else "not_available"

    # player stats — FotMob profile
    sources["player_stats"] = "fotmob"

    # manager
    try:
        from backend.services.fotmob_manager_profile_service import build_manager_context_summary
        mgr = build_manager_context_summary(db, match_id)
        sources["manager_context"] = "fotmob" if mgr.get("status") in {"AVAILABLE", "PARTIAL"} else "not_available"
    except Exception:
        sources["manager_context"] = "unknown"

    # FIFA ranking
    sources["fifa_ranking"] = "fotmob"   # always fotmob when available

    # odds
    if market_odds:
        sources["odds"] = market_odds.get("source", "1xBet")
        sources["odds_bookmaker"] = market_odds.get("bookmaker", "1xBet")
    else:
        sources["odds"] = "not_available"
        sources["odds_bookmaker"] = None

    return sources


# ── Source snapshot ───────────────────────────────────────────────────────────
def build_source_snapshot(
    db: "Session",
    match_id: int,
    match,
    home_stats: dict,
    away_stats: dict,
    home_lineup: dict | None,
    market_odds: dict | None,
    history_ctx: dict | None,
) -> dict:
    providers = _resolve_provider_ids(db, match_id, match)
    sources = _resolve_source_lineage(
        db, match_id, home_stats, away_stats, home_lineup, market_odds, history_ctx
    )

    # odds markets available
    markets_available: list[str] = []
    if market_odds:
        if market_odds.get("h2h"):
            markets_available.append("1X2")
        if market_odds.get("totals") or market_odds.get("totals_lines"):
            markets_available.append("OVER_UNDER")
        if market_odds.get("btts"):
            markets_available.append("BTTS")
        if market_odds.get("spreads") or market_odds.get("spreads_lines"):
            markets_available.append("AH")
        if market_odds.get("double_chance"):
            markets_available.append("DC")

    return {
        "match_id": match_id,
        "home_team": match.home_team,
        "away_team": match.away_team,
        "league": match.league,
        "snapshot_at": datetime.now(timezone.utc).isoformat(),
        "providers": providers,
        "sources": sources,
        "odds": {
            "bookmaker": "1xBet",
            "snapshot_at": market_odds.get("fetched_at") if market_odds else None,
            "markets": markets_available,
        },
    }


# ── Feature snapshot ──────────────────────────────────────────────────────────
def _team_stats_section(stats: dict, side: str) -> dict:
    condition = stats.get("home_away_condition") or (
        "home" if side == "home" else "away"
    )
    return {
        "xg_per_match": stats.get("xg_per_match"),
        "xga_per_match": stats.get("xga_per_match"),
        "shots_per_match": stats.get("avg_shots") or stats.get("shots_per_match"),
        "possession": stats.get("sc_possession_pm"),
        "home_away_condition": condition,
        "apps": stats.get("matches_played"),
        "stage_name": stats.get("stage_name"),
        "field_completeness": stats.get("field_completeness"),
        "provider_confidence": stats.get("provider_confidence"),
        "stats_source": stats.get("stats_source"),
    }


def _history_section(history_ctx: dict | None) -> dict:
    if not history_ctx or history_ctx.get("status") != "AVAILABLE":
        return {
            "previous_meetings_count": 0,
            "home_recent_form_count": 0,
            "away_recent_form_count": 0,
            "form_source": None,
            "fallback_source": None,
            "fallback_reason": None,
        }
    recent = history_ctx.get("recent_form") or {}
    home_form = recent.get("home") or []
    away_form = recent.get("away") or []
    meetings = history_ctx.get("previous_meetings") or []
    return {
        "previous_meetings_count": len(meetings),
        "home_recent_form_count": len(home_form),
        "away_recent_form_count": len(away_form),
        "form_source": history_ctx.get("form_source") or history_ctx.get("source"),
        "fallback_source": history_ctx.get("fallback_source"),
        "fallback_reason": history_ctx.get("fallback_reason"),
    }


def _lineup_section(
    home_lineup: dict | None,
    away_lineup: dict | None,
    player_join_report: dict | None,
) -> dict:
    if not home_lineup and not away_lineup:
        return {
            "home_formation": None,
            "away_formation": None,
            "starters_count": 0,
            "player_stats_joined": 0,
            "joined_by_id": 0,
            "joined_by_name_fallback": 0,
            "missing_player_stats_count": 0,
            "player_join_mode": None,
        }
    h_start = len(home_lineup.get("starting") or []) if home_lineup else 0
    a_start = len(away_lineup.get("starting") or []) if away_lineup else 0
    pj = player_join_report or {}
    return {
        "home_formation": home_lineup.get("formation") if home_lineup else None,
        "away_formation": away_lineup.get("formation") if away_lineup else None,
        "starters_count": h_start + a_start,
        "player_stats_joined": pj.get("joined_by_id", 0) + pj.get("joined_by_name_fallback", 0),
        "joined_by_id": pj.get("joined_by_id", 0),
        "joined_by_name_fallback": pj.get("joined_by_name_fallback", 0),
        "missing_player_stats_count": pj.get("missing_count", 0),
        "player_join_mode": pj.get("mode", "name_only"),
    }


def _manager_section(db: "Session", match_id: int) -> dict:
    try:
        from backend.services.fotmob_manager_profile_service import build_manager_context_summary
        mgr = build_manager_context_summary(db, match_id)
        if mgr.get("status") not in {"AVAILABLE", "PARTIAL"}:
            return {
                "home_manager_id": None, "home_manager_name": None,
                "away_manager_id": None, "away_manager_name": None,
                "manager_profile_available": False,
                "manager_assignment_source": "not_available",
            }
        h = mgr.get("home") or {}
        a = mgr.get("away") or {}
        return {
            "home_manager_id": h.get("fotmob_manager_id"),
            "home_manager_name": h.get("manager_name"),
            "away_manager_id": a.get("fotmob_manager_id"),
            "away_manager_name": a.get("manager_name"),
            "manager_profile_available": h.get("profile_available", False) or a.get("profile_available", False),
            "manager_assignment_source": mgr.get("source", "fotmob"),
        }
    except Exception as e:
        logger.debug(f"[Snapshot] manager section failed: {e}")
        return {
            "home_manager_id": None, "home_manager_name": None,
            "away_manager_id": None, "away_manager_name": None,
            "manager_profile_available": False,
            "manager_assignment_source": "error",
        }


def _national_team_section(db: "Session", match_id: int, league: str | None) -> dict:
    is_nt = bool(league and league in _nt_competitions())
    base = {
        "is_national_team_match": is_nt,
        "home_fifa_rank": None,
        "away_fifa_rank": None,
        "home_fifa_points": None,
        "away_fifa_points": None,
        "fifa_rank_gap": None,
        "home_fifa_tier": None,
        "away_fifa_tier": None,
        "ranking_snapshot_date": None,
    }
    if not is_nt:
        return base
    try:
        from backend.services.fifa_ranking_service import build_match_fifa_ranking_summary
        ranking = build_match_fifa_ranking_summary(db, match_id)
        if not ranking:
            return base
        h = ranking.get("home") or {}
        a = ranking.get("away") or {}
        h_rank = h.get("rank")
        a_rank = a.get("rank")
        base.update({
            "home_fifa_rank": h_rank,
            "away_fifa_rank": a_rank,
            "home_fifa_points": h.get("points"),
            "away_fifa_points": a.get("points"),
            "fifa_rank_gap": (h_rank - a_rank) if (h_rank and a_rank) else None,
            "home_fifa_tier": _fifa_tier(h_rank),
            "away_fifa_tier": _fifa_tier(a_rank),
            "ranking_snapshot_date": h.get("ranking_date") or a.get("ranking_date"),
        })
    except Exception as e:
        logger.debug(f"[Snapshot] fifa ranking section failed: {e}")
    return base


def _odds_section(market_odds: dict | None) -> dict:
    if not market_odds:
        return {
            "bookmaker": None,
            "snapshot_at": None,
            "market_available_1x2": False,
            "market_available_ou": False,
            "market_available_btts": False,
            "market_available_ah": False,
            "market_available_dc": False,
            "implied_home": None,
            "implied_draw": None,
            "implied_away": None,
            "overround": None,
        }
    h2h = market_odds.get("h2h") or {}
    return {
        "bookmaker": "1xBet",
        "snapshot_at": market_odds.get("fetched_at"),
        "market_available_1x2": bool(h2h),
        "market_available_ou": bool(market_odds.get("totals") or market_odds.get("totals_lines")),
        "market_available_btts": bool(market_odds.get("btts")),
        "market_available_ah": bool(market_odds.get("spreads") or market_odds.get("spreads_lines")),
        "market_available_dc": bool(market_odds.get("double_chance")),
        "implied_home": h2h.get("implied_home"),
        "implied_draw": h2h.get("implied_draw"),
        "implied_away": h2h.get("implied_away"),
        "overround": market_odds.get("vig_pct"),
    }


def _home_away_condition(stats: dict, league: str | None, side: str) -> dict:
    """Document which venue condition was chosen and why."""
    is_nt = bool(league and league in _nt_competitions())
    _FULLY_NEUTRAL = {
        "FIFA World Cup", "Copa America", "EURO",
        "Africa Cup of Nations", "AFC Asian Cup",
        "FIFA Friendlies",
    }
    if league in _FULLY_NEUTRAL:
        condition = "neutral_blend"
        reason = "FULLY_NEUTRAL_TOURNAMENT"
        overall_w = 1.0
        venue_w = 0.0
    elif is_nt:
        condition = "neutral_blend"
        reason = "NATIONAL_TEAM_QUALIFIER_OR_NL"
        overall_w = 0.50
        venue_w = 0.50
    elif stats.get("cup_venue_blend") is not None:
        blend = stats["cup_venue_blend"]
        condition = "cup_blend"
        reason = f"CUP_BLEND_{blend:.0%}"
        overall_w = blend
        venue_w = 1.0 - blend
    else:
        condition = side   # "home" or "away"
        reason = "DOMESTIC_LEAGUE_VENUE_SPLIT"
        overall_w = 0.0
        venue_w = 1.0
    return {
        "condition": condition,
        "reason": reason,
        "overall_weight": overall_w,
        f"{side}_weight": venue_w,
    }


def build_feature_snapshot(
    db: "Session",
    match_id: int,
    match,
    home_stats: dict,
    away_stats: dict,
    home_lineup: dict | None,
    away_lineup: dict | None,
    market_odds: dict | None,
    history_ctx: dict | None,
    player_join_report: dict | None,
) -> dict:
    league = getattr(match, "league", None)
    return {
        "feature_version": FEATURE_VERSION,
        "team_stats": {
            "home": _team_stats_section(home_stats, "home"),
            "away": _team_stats_section(away_stats, "away"),
        },
        "home_team_stats_selection": _home_away_condition(home_stats, league, "home"),
        "away_team_stats_selection": _home_away_condition(away_stats, league, "away"),
        "history": _history_section(history_ctx),
        "lineup": _lineup_section(home_lineup, away_lineup, player_join_report),
        "manager": _manager_section(db, match_id),
        "national_team": _national_team_section(db, match_id, league),
        "odds": _odds_section(market_odds),
        "data_quality": {},   # filled by caller from prediction_service._assess_data_quality()
    }


# ── Audit snapshot ────────────────────────────────────────────────────────────
def build_audit_snapshot(db: "Session", match_id: int) -> dict:
    """Pull graph integrity audit result if available."""
    try:
        from backend.services.graph_integrity_service import audit_match_graph_integrity
        result = audit_match_graph_integrity(db, int(match_id))
        return {
            "graph_audit_result": result.get("status", "UNKNOWN"),
            "hard_failures": result.get("hard_failures", []),
            "warnings": result.get("warnings", []),
            "ready_for_ui": result.get("ready_for_ui", False),
            "ready_for_prematch_analysis": result.get("ready_for_prematch_analysis", False),
            "ready_for_prediction_data_layer": result.get("ready_for_prediction_data_layer", False),
        }
    except Exception as e:
        logger.debug(f"[Snapshot] audit failed (non-critical): {e}")
        return {
            "graph_audit_result": "UNAVAILABLE",
            "hard_failures": [],
            "warnings": [],
            "ready_for_ui": None,
            "ready_for_prematch_analysis": None,
            "ready_for_prediction_data_layer": None,
        }


# ── LLM governance ────────────────────────────────────────────────────────────
def build_llm_signal_snapshot(
    model: str,
    parsed_1x2: str | None,
    parsed_ah_side: str | None,
    enabled: bool,
) -> dict:
    llm_mode = os.getenv("LLM_DIRECTION_MODE", "legacy_authoritative")
    return {
        "enabled": enabled,
        "llm_direction_mode": llm_mode,
        "model": model,
        "prompt_version": "react_v1",
        "temperature": 0,
        "parsed_1x2": parsed_1x2,
        "parsed_ah_side": parsed_ah_side,
    }


# ── Shadow output ─────────────────────────────────────────────────────────────
def build_shadow_output(
    player_join_report: dict | None,
    manager_available: bool,
    fifa_available: bool,
) -> dict:
    pj = player_join_report or {}
    return {
        "would_use_id_player_join": pj.get("mode") == "id_first" or pj.get("joined_by_id", 0) > 0,
        "would_use_manager_context": manager_available,
        "would_use_fifa_context": fifa_available,
        "player_join_summary": pj,
    }


# ── Persist to Prediction rows ────────────────────────────────────────────────
def persist_snapshots_to_predictions(
    db: "Session",
    match_id: int,
    source_snapshot: dict,
    feature_snapshot: dict,
    audit_snapshot: dict,
    model_version: str = MODEL_VERSION,
    feature_version: str = FEATURE_VERSION,
) -> None:
    """Write snapshots to all Prediction rows for this match_id."""
    try:
        from backend.models.database import Prediction
        now = datetime.now(timezone.utc)
        rows = db.query(Prediction).filter(Prediction.match_id == match_id).all()
        if not rows:
            return
        src_json = json.dumps(source_snapshot, ensure_ascii=False, default=str)
        feat_json = json.dumps(feature_snapshot, ensure_ascii=False, default=str)
        audit_json = json.dumps(audit_snapshot, ensure_ascii=False, default=str)
        for row in rows:
            row.source_snapshot = src_json
            row.feature_snapshot = feat_json
            row.audit_snapshot = audit_json
            row.model_version = model_version
            row.feature_version = feature_version
            row.snapshot_created_at = now
        db.commit()
        logger.info(f"[Snapshot] persisted to {len(rows)} prediction rows (match_id={match_id})")
    except Exception as e:
        logger.warning(f"[Snapshot] persist failed (non-critical): {e}")
