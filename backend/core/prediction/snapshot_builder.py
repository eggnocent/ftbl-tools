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

# ── Player graph feature mode ──────────────────────────────────────────────────
# PLAYER_GRAPH_FEATURE_MODE controls how player season stats are used.
#   "disabled" — no player features computed or used
#   "shadow"   — compute and store in snapshot, but NEVER touch prediction math/picks
#   "full"     — use in production prediction; ONLY if provider_exact coverage
#                meets _PROVIDER_EXACT_THRESHOLD and no hard audit failures
# Default: shadow (safe — computes features for corpus collection without risk)
_GRAPH_FEATURE_MODE: str = os.environ.get("PLAYER_GRAPH_FEATURE_MODE", "shadow").lower()
_PROVIDER_EXACT_THRESHOLD: float = float(os.environ.get("PLAYER_PROVIDER_EXACT_THRESHOLD", "0.80"))

# Strict graph audit is intentionally broader than the prediction data path: it
# audits optional enrichment providers such as WhoScored and FIFA as well.  The
# raw strict result remains evidence for ingestion work, while this policy
# answers the different question: can a production prediction safely use its
# own core inputs?
_PREDICTION_AUDIT_POLICY_VERSION = "prediction_relevance_v1"
_PREDICTION_BLOCKING_AUDIT_PREFIXES = (
    "HOME_CANONICAL_TEAM_MISSING",
    "AWAY_CANONICAL_TEAM_MISSING",
    "STRICT_HOME_CANONICAL_ID_NULL",
    "STRICT_AWAY_CANONICAL_ID_NULL",
)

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
    home_arbitration = home_stats.get("_source_arbitration")
    away_arbitration = away_stats.get("_source_arbitration")
    if home_arbitration or away_arbitration:
        sources["team_statistics_arbitration"] = {
            "home": home_arbitration,
            "away": away_arbitration,
        }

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
        "seasonal_blend": stats.get("seasonal_blend"),
        "source_arbitration": stats.get("_source_arbitration"),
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


def _fotmob_lineup_section(db: "Session", match_id: int) -> dict:
    """Read lineup directly from FotMobMatchLineup/Player — same source as /lineup UI endpoint."""
    base = {
        "source": "fotmob_lineup_graph",
        "lineup_available": False,
        "home_starters_count": 0,
        "away_starters_count": 0,
        "total_lineup_players": 0,
        "formation_home": None,
        "formation_away": None,
        "fotmob_match_id": None,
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
        fotmob_mid = (teams[0].fotmob_match_id if teams else
                      (players[0].fotmob_match_id if players else None))
        return {
            "source": "fotmob_lineup_graph",
            "lineup_available": True,
            "home_starters_count": h_starters,
            "away_starters_count": a_starters,
            "total_lineup_players": len(players),
            "formation_home": h_team.formation if h_team else None,
            "formation_away": a_team.formation if a_team else None,
            "fotmob_match_id": fotmob_mid,
        }
    except Exception as e:
        logger.debug(f"[Snapshot] fotmob_lineup_section failed: {e}")
        return base


# Definitively event-only field: present ONLY in post-match scrapes.
# FotMob profile pages never expose minutes_played (it requires a live/finished match page).
_MATCH_EVENT_FIELDS: tuple[str, ...] = (
    "minutes_played",   # None in profile scrape, 0-90+ in match event scrape
)

# Schema-ambiguous fields: present in BOTH profile (season totals) and event (match stats).
# FotMobMatchPlayerStats.goals can be season_goals (profile) or match_goals (event).
# These cannot be used alone to detect leakage — only combined with timestamp guard.
# Future fix: rename to season_goals/season_xg etc. to remove ambiguity.
_SCHEMA_AMBIGUOUS_FIELDS: tuple[str, ...] = (
    "goals", "assists", "xg", "xa", "shots", "shots_on_target",
    "yellow_cards", "red_cards", "rating",
)

# Sources that indicate pre-match player profile page scrape
_PROFILE_SOURCES: frozenset[str] = frozenset({"fotmob", "fotmob_player_profile"})


def _detect_leakage_fields(ms_rows: list) -> list[str]:
    """Return definitively event-only fields that are populated in any row.

    Only checks _MATCH_EVENT_FIELDS (minutes_played) which is unambiguously
    post-match. Schema-ambiguous fields (goals/xg/assists etc.) appear in both
    profile scrapes (season totals) and event scrapes — they are NOT checked
    here. Timestamp guard is the secondary control for ambiguous fields.
    """
    found: list[str] = []
    for field in _MATCH_EVENT_FIELDS:
        for row in ms_rows:
            val = getattr(row, field, None)
            if val is not None:
                found.append(field)
                break
    return found


def _detect_ambiguous_field_leakage(ms_rows: list, scraped_before_kickoff: bool | None) -> list[str]:
    """Check schema-ambiguous fields only when scraped AFTER kickoff (timestamp confirmed).

    Without timestamp evidence, goals/xg/assists could be season totals (safe).
    With scraped_after_kickoff=False, these become leakage evidence.
    """
    # Only flag ambiguous fields when we have positive timestamp evidence of post-kickoff scrape
    if scraped_before_kickoff is not False:
        return []
    found: list[str] = []
    for field in _SCHEMA_AMBIGUOUS_FIELDS:
        for row in ms_rows:
            val = getattr(row, field, None)
            if val is not None:
                found.append(f"{field}(post_kickoff)")
                break
    return found


def _check_scraped_before_kickoff(
    ms_rows: list,
    kickoff_at: datetime | None,
) -> tuple[bool | None, str | None, str | None]:
    """Compare earliest scraped_at across rows against match kickoff.

    Returns (scraped_before_kickoff, scraped_at_str, reason_if_failed).
    """
    if not ms_rows or kickoff_at is None:
        return None, None, "kickoff_time_unknown"
    scraped_ats = [getattr(r, "scraped_at", None) for r in ms_rows]
    scraped_ats = [s for s in scraped_ats if s is not None]
    if not scraped_ats:
        return None, None, "scraped_at_missing"
    earliest = min(scraped_ats)
    earliest_str = earliest.isoformat() if hasattr(earliest, "isoformat") else str(earliest)
    # Normalize kickoff to naive for comparison
    ko = kickoff_at.replace(tzinfo=None) if kickoff_at.tzinfo else kickoff_at
    ea = earliest.replace(tzinfo=None) if hasattr(earliest, "tzinfo") and earliest.tzinfo else earliest
    if ea >= ko:
        return False, earliest_str, "scraped_after_kickoff"
    return True, earliest_str, None


def _classify_ui_safety(
    ms_rows: list,
    match_status: str | None,
    kickoff_at: datetime | None,
) -> dict:
    """Full leakage guard for FotMobMatchPlayerStats (UI section).

    Returns dict with: data_type, display_allowed, safe_as_prematch_candidate,
    leakage_guard_reasons[], scraped_before_kickoff, player_stats_scraped_at.

    Rule: safe_as_prematch_candidate = True only when ALL pass:
    1. source is a profile source (fotmob / fotmob_player_profile)
    2. data_type is player_profile_season_stats
    3. No event-only fields populated with non-zero values
    4. scraped_at < kickoff_at (when both available)
    5. match_status in (None, "scheduled", "pre_match")
    """
    if not ms_rows:
        return {
            "data_type": "no_data",
            "display_allowed": False,
            "safe_as_prematch_candidate": False,
            "leakage_guard_reasons": ["no_rows"],
            "scraped_before_kickoff": None,
            "player_stats_scraped_at": None,
        }

    leakage_reasons: list[str] = []

    # Rule 1+2: source / profile detection
    sources = {getattr(r, "source", None) for r in ms_rows}
    is_profile_source = bool(sources & _PROFILE_SOURCES)
    data_type = "player_profile_season_stats" if is_profile_source else "unknown_source"

    if not is_profile_source:
        leakage_reasons.append(f"unknown_source_{sorted(s for s in sources if s)}")

    # Rule 3a: definitively event-only fields (minutes_played)
    leakage_fields = _detect_leakage_fields(ms_rows)
    if leakage_fields:
        data_type = "match_event_stats"
        leakage_reasons.append(f"event_fields_populated:{','.join(leakage_fields)}")

    # Rule 4: timestamp guard
    scraped_before_ko, scraped_at_str, ts_reason = _check_scraped_before_kickoff(ms_rows, kickoff_at)
    if scraped_before_ko is False:
        leakage_reasons.append("scraped_after_kickoff")
    elif ts_reason and ts_reason not in ("kickoff_time_unknown", "scraped_at_missing"):
        leakage_reasons.append(ts_reason)

    # Rule 3b: schema-ambiguous fields (goals/xg/etc) only flagged when scraped post-kickoff
    ambiguous_leakage = _detect_ambiguous_field_leakage(ms_rows, scraped_before_ko)
    if ambiguous_leakage:
        data_type = "match_event_stats"
        leakage_reasons.append(f"ambiguous_fields_post_kickoff:{','.join(ambiguous_leakage)}")

    # Rule 5: match status
    _NOT_SCHEDULED = match_status not in (None, "scheduled", "pre_match")
    if _NOT_SCHEDULED:
        leakage_reasons.append(f"match_not_scheduled_status={match_status}")

    safe = len(leakage_reasons) == 0
    # Display is allowed even when not safe-for-prediction (UI can show post-match stats)
    display_allowed = len(ms_rows) > 0

    return {
        "data_type": data_type,
        "display_allowed": display_allowed,
        "safe_as_prematch_candidate": safe,
        "leakage_guard_reasons": leakage_reasons,
        "scraped_before_kickoff": scraped_before_ko,
        "player_stats_scraped_at": scraped_at_str,
    }


def _fotmob_player_join_section(
    db: "Session",
    match_id: int,
    match_status: str | None = None,
    kickoff_at: datetime | None = None,
) -> dict:
    """Governance layer: separate FotMobMatchPlayerStats (UI) from PlayerStats (prediction).

    player_stats_ui:
      - Source: FotMobMatchPlayerStats
      - Fields: display_allowed, safe_as_prematch_candidate (NOT prediction_allowed)
      - Leakage guard: source, event-only fields, scraped_at vs kickoff, match status

    player_stats_prediction:
      - Source: PlayerStats by fotmob_player_id (trusted ID join)
      - Fields: prediction_allowed, reason
      - Currently disabled: PlayerStats.fotmob_player_id not backfilled

    join_mode fields:
      - legacy_player_join_mode: production pipeline uses name-based join (observation)
      - graph_player_join_mode: snapshot layer uses fotmob_player_id (id_first)
      - prediction_player_join_mode: "disabled" until season stats ID join works
    """
    base: dict = {
        "player_stats_ui": {
            "source": "FotMobMatchPlayerStats",
            "data_type": "no_data",
            "joined_match_stats": 0,
            "display_allowed": False,
            "safe_as_prematch_candidate": False,
            "leakage_guard_reasons": ["no_rows"],
            "scraped_before_kickoff": None,
            "player_stats_scraped_at": None,
            "match_kickoff_at": kickoff_at.isoformat() if kickoff_at else None,
        },
        "player_stats_prediction": {
            "source": "PlayerStats",
            "join_key": "fotmob_player_id",
            "joined_season_stats": 0,
            "prediction_allowed": False,
            "reason": "season_stats_id_backfill_missing",
        },
        "lineup_players": 0,
        "legacy_player_join_mode": "name_based",
        "graph_player_join_mode": None,
        "prediction_player_join_mode": "disabled",
        "player_prediction_features_available": False,
        "player_prediction_reason": "season_stats_id_backfill_missing",
    }
    try:
        from backend.models.database import FotMobMatchLineupPlayer, FotMobMatchPlayerStats, PlayerStats

        lp_rows = db.query(FotMobMatchLineupPlayer).filter(
            FotMobMatchLineupPlayer.match_id == str(match_id)
        ).all()
        if not lp_rows:
            return base

        player_ids = [r.fotmob_player_id for r in lp_rows if r.fotmob_player_id]
        base["lineup_players"] = len(lp_rows)
        base["graph_player_join_mode"] = "id_first" if player_ids else "no_ids"

        if not player_ids:
            return base

        # ── Tier 1: FotMobMatchPlayerStats (UI display) ──────────────────────
        ms_rows = db.query(FotMobMatchPlayerStats).filter(
            FotMobMatchPlayerStats.match_id == str(match_id),
            FotMobMatchPlayerStats.fotmob_player_id.in_(player_ids),
        ).all()
        ms_by_id = {r.fotmob_player_id: r for r in ms_rows}
        ui_safety = _classify_ui_safety(ms_rows, match_status, kickoff_at)
        base["player_stats_ui"] = {
            "source": "FotMobMatchPlayerStats",
            "joined_match_stats": len(ms_by_id),
            "match_kickoff_at": kickoff_at.isoformat() if kickoff_at else None,
            **ui_safety,
        }

        # ── Tier 2: PlayerStats by fotmob_player_id (prediction features) ────
        ps_rows = db.query(PlayerStats).filter(
            PlayerStats.fotmob_player_id.in_(player_ids)  # type: ignore[union-attr]
        ).all()
        ps_by_id = {r.fotmob_player_id: r for r in ps_rows}
        ps_joined = len(ps_by_id)

        # Tier breakdown and mapping method counts
        n_provider_exact = sum(1 for r in ps_by_id.values() if getattr(r, "fotmob_mapping_tier", None) == "provider_exact")
        n_heuristic      = sum(1 for r in ps_by_id.values() if getattr(r, "fotmob_mapping_tier", None) == "heuristic")
        n_untagged       = ps_joined - n_provider_exact - n_heuristic

        provider_exact_coverage = n_provider_exact / ps_joined if ps_joined else 0.0

        ps_available = ps_joined > 0
        ui_safe = base["player_stats_ui"].get("safe_as_prematch_candidate", False)

        # shadow_allowed: have data + safe prematch + mode not disabled
        shadow_allowed = (
            ps_available
            and ui_safe
            and _GRAPH_FEATURE_MODE != "disabled"
        )
        # production_allowed: strict gate — provider_exact coverage meets threshold
        # + mode=full + no untagged mappings + prematch safe
        production_allowed = (
            shadow_allowed
            and _GRAPH_FEATURE_MODE == "full"
            and n_provider_exact >= int(_PROVIDER_EXACT_THRESHOLD * ps_joined)
            and n_untagged == 0
        )

        # Determine reason tag
        if production_allowed:
            ps_reason = None
        elif shadow_allowed:
            ps_reason = "heuristic_id_backfill_shadow_only"
        elif ps_available and not ui_safe:
            ps_reason = "player_profile_not_prematch_safe"
        elif ps_available and _GRAPH_FEATURE_MODE == "disabled":
            ps_reason = "player_graph_feature_mode_disabled"
        else:
            ps_reason = "season_stats_id_backfill_missing"

        base["player_stats_prediction"] = {
            "source": "PlayerStats",
            "join_key": "fotmob_player_id",
            "joined_season_stats": ps_joined,
            "joined_provider_exact": n_provider_exact,
            "joined_heuristic_approved": n_heuristic,
            "joined_candidate": 0,              # candidates are never committed to DB
            "provider_exact_coverage": round(provider_exact_coverage, 3),
            "prediction_allowed": ps_available and ui_safe,
            "production_allowed": production_allowed,
            "shadow_allowed": shadow_allowed,
            "reason": ps_reason,
        }

        # ── Overall prediction features availability ──────────────────────────
        if production_allowed:
            pred_mode = "id_first_season_stats_production"
            pred_reason = None
        elif shadow_allowed:
            pred_mode = "id_first_season_stats_shadow"
            pred_reason = "heuristic_id_backfill_shadow_only"
        elif ps_available and not ui_safe:
            pred_mode = "disabled"
            pred_reason = "player_profile_not_prematch_safe"
        else:
            pred_mode = "disabled"
            pred_reason = "season_stats_id_backfill_missing"

        # player_prediction_features_available reflects shadow OR production
        base["prediction_player_join_mode"] = pred_mode
        base["player_prediction_features_available"] = shadow_allowed or production_allowed
        base["player_prediction_reason"] = pred_reason
        base["player_graph_feature_mode"] = _GRAPH_FEATURE_MODE

        return base

    except Exception as e:
        logger.debug(f"[Snapshot] fotmob_player_join_section failed: {e}")
        return base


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
    home_lineup: dict | None,   # kept for API compat — snapshot reads graph tables directly
    away_lineup: dict | None,   # kept for API compat — snapshot reads graph tables directly
    market_odds: dict | None,
    history_ctx: dict | None,
    player_join_report: dict | None,   # kept for API compat — snapshot recomputes from graph
) -> dict:
    league = getattr(match, "league", None)
    snap = {
        "feature_version": FEATURE_VERSION,
        "team_stats": {
            "home": _team_stats_section(home_stats, "home"),
            "away": _team_stats_section(away_stats, "away"),
        },
        "home_team_stats_selection": _home_away_condition(home_stats, league, "home"),
        "away_team_stats_selection": _home_away_condition(away_stats, league, "away"),
        "history": _history_section(history_ctx),
        # lineup and player_join read from FotMobMatchLineup/Player (same source as UI endpoint)
        "lineup": _fotmob_lineup_section(db, match_id),
        "player_join": _fotmob_player_join_section(
            db, match_id,
            match_status=getattr(match, "status", None),
            kickoff_at=getattr(match, "match_date", None),
        ),
        "manager": _manager_section(db, match_id),
        "national_team": _national_team_section(db, match_id, league),
        "odds": _odds_section(market_odds),
        "data_quality": {},   # filled by caller from prediction_service._assess_data_quality()
    }

    # ── graph_features_v1: structured feature dict from feature_builder ───────
    try:
        from backend.core.prediction.feature_builder import build_prediction_features
        snap["graph_features_v1"] = build_prediction_features(db, match_id, mode="snapshot")
    except Exception as e:
        logger.debug(f"[Snapshot] graph_features_v1 failed: {e}")
        snap["graph_features_v1"] = {"error": str(e)[:240], "available": False}

    return snap


# ── Audit snapshot ────────────────────────────────────────────────────────────
def _prediction_audit_classification(
    raw_result: str | None,
    failures: list[str],
) -> tuple[str, list[str], list[str]]:
    """Classify strict graph evidence by its relevance to prediction safety."""
    blocking = [
        failure for failure in failures
        if failure.startswith(_PREDICTION_BLOCKING_AUDIT_PREFIXES)
    ]
    advisory = [failure for failure in failures if failure not in blocking]
    if raw_result == "UNAVAILABLE":
        return "UNAVAILABLE", blocking, advisory
    if blocking:
        return "FAIL", blocking, advisory
    # A strict FAIL caused only by optional/provider-context evidence must not
    # masquerade as a production model failure.  Preserve it in
    # graph_audit_result + failures, but expose a prediction-relevant WARN.
    if raw_result in {"FAIL", "WARN"} or advisory:
        return "WARN", blocking, advisory
    return "PASS", blocking, advisory


def build_audit_snapshot(db: "Session", match_id: int) -> dict:
    """Pull graph integrity audit result if available."""
    try:
        from backend.services.graph_integrity_service import (
            MatchGraphAuditNotFound,
            audit_match_graph,
        )
        result = audit_match_graph(db, int(match_id), strict=True)
        raw_result = result.get("result", "UNKNOWN")
        failures = list(result.get("failures", []))
        prediction_result, blocking, advisory = _prediction_audit_classification(
            raw_result,
            failures,
        )
        return {
            # Strict/raw graph evidence: never overwritten by the relevance
            # policy, so data-quality investigations retain complete context.
            "graph_audit_result": raw_result,
            "graph_audit_reason": None,
            "failures": failures,
            "hard_failures": failures,
            "warnings": result.get("warnings", []),
            "prediction_audit_result": prediction_result,
            "prediction_audit_policy": _PREDICTION_AUDIT_POLICY_VERSION,
            "blocking_failures": blocking,
            "advisory_failures": advisory,
            "ready_for_ui": result.get("ready_for_ui", False),
            "ready_for_prematch_analysis": result.get("ready_for_prematch_analysis", False),
            "ready_for_prediction_data_layer": result.get("ready_for_prediction_data_layer", False),
            "ready_for_prediction_production": result.get("ready_for_prediction_production", False),
            "details": result.get("details", {}),
        }
    except MatchGraphAuditNotFound as e:
        logger.debug(f"[Snapshot] audit failed (match_not_found): {e}")
        return {
            "graph_audit_result": "UNAVAILABLE",
            "graph_audit_reason": "match_not_found",
            "failures": [],
            "hard_failures": [],
            "warnings": [],
            "prediction_audit_result": "UNAVAILABLE",
            "prediction_audit_policy": _PREDICTION_AUDIT_POLICY_VERSION,
            "blocking_failures": [],
            "advisory_failures": [],
            "error": str(e)[:240],
            "ready_for_ui": None,
            "ready_for_prematch_analysis": None,
            "ready_for_prediction_data_layer": None,
            "ready_for_prediction_production": None,
        }
    except Exception as e:
        logger.debug(f"[Snapshot] audit failed (tool_error): {e}")
        return {
            "graph_audit_result": "UNAVAILABLE",
            "graph_audit_reason": "tool_error",
            "failures": [],
            "hard_failures": [],
            "warnings": [],
            "prediction_audit_result": "UNAVAILABLE",
            "prediction_audit_policy": _PREDICTION_AUDIT_POLICY_VERSION,
            "blocking_failures": [],
            "advisory_failures": [],
            "error": str(e)[:240],
            "ready_for_ui": None,
            "ready_for_prematch_analysis": None,
            "ready_for_prediction_data_layer": None,
            "ready_for_prediction_production": None,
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
