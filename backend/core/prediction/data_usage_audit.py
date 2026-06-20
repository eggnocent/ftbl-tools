"""
Data usage audit — per-source availability and usage tracking.

Answers: for a given match, which data sources are available in DB,
which are used by legacy prediction, and which are shadow-only.

Does NOT call prediction math, LLM, or scraping.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


# ── Source definitions ────────────────────────────────────────────────────────
# Each entry: source key → static metadata about usage in legacy prediction pipeline
_SOURCE_REGISTRY: list[dict[str, Any]] = [
    {
        "source": "canonical_team_identity",
        "used_by_legacy_prediction": False,
        "used_by_lambda": False,
        "used_by_market_selection": False,
        "used_by_prompt": False,
        "used_by_snapshot": True,
        "ui_only": False,
        "risk_flags": [],
        "description": "TeamCanonical + TeamProviderId graph (canonical identity layer)",
    },
    {
        "source": "espn_provider_ids",
        "used_by_legacy_prediction": True,
        "used_by_lambda": False,
        "used_by_market_selection": False,
        "used_by_prompt": False,
        "used_by_snapshot": True,
        "ui_only": False,
        "risk_flags": [],
        "description": "ESPN team/match IDs stored in sofascore_id column (reuse)",
    },
    {
        "source": "fotmob_provider_ids",
        "used_by_legacy_prediction": False,
        "used_by_lambda": False,
        "used_by_market_selection": False,
        "used_by_prompt": False,
        "used_by_snapshot": True,
        "ui_only": True,
        "risk_flags": [],
        "description": "FotMob match/team IDs from MatchProviderIds; pipeline key for lineup",
    },
    {
        "source": "whoscored_provider_ids",
        "used_by_legacy_prediction": False,
        "used_by_lambda": False,
        "used_by_market_selection": False,
        "used_by_prompt": False,
        "used_by_snapshot": True,
        "ui_only": True,
        "risk_flags": [],
        "description": "WhoScored match/team IDs from Match.whoscored_url + MatchProviderIds",
    },
    {
        "source": "whoscored_team_statistics",
        "used_by_legacy_prediction": True,
        "used_by_lambda": True,
        "used_by_market_selection": True,
        "used_by_prompt": True,
        "used_by_snapshot": True,
        "ui_only": False,
        "risk_flags": [],
        "description": "TeamStats rows (xG/xGA/shots/possession etc.) from Understat+Sofascore+WhoScored",
    },
    {
        "source": "whoscored_home_away_condition",
        "used_by_legacy_prediction": True,
        "used_by_lambda": True,
        "used_by_market_selection": False,
        "used_by_prompt": True,
        "used_by_snapshot": True,
        "ui_only": False,
        "risk_flags": ["venue_split_may_be_stale"],
        "description": "Home/away xG venue split from TeamStats (xg_home_pm, xg_away_pm etc.)",
    },
    {
        "source": "whoscored_history_context",
        "used_by_legacy_prediction": True,
        "used_by_lambda": False,
        "used_by_market_selection": True,
        "used_by_prompt": True,
        "used_by_snapshot": True,
        "ui_only": False,
        "risk_flags": [],
        "description": "H2H + recent form from Match history + HeadToHead table",
    },
    {
        "source": "fotmob_lineup_graph",
        "used_by_legacy_prediction": True,
        "used_by_lambda": False,
        "used_by_market_selection": False,
        "used_by_prompt": True,
        "used_by_snapshot": True,
        "ui_only": False,
        "risk_flags": ["requires_fotmob_scrape_before_kickoff"],
        "description": "FotMobMatchLineup + FotMobMatchLineupPlayer; injected into LLM prompt",
    },
    {
        "source": "fotmob_player_match_stats_ui",
        "used_by_legacy_prediction": False,
        "used_by_lambda": False,
        "used_by_market_selection": False,
        "used_by_prompt": False,
        "used_by_snapshot": True,
        "ui_only": True,
        "risk_flags": ["leakage_risk_post_kickoff"],
        "description": "FotMobMatchPlayerStats (per-match display stats); UI only, leakage guard active",
    },
    {
        "source": "player_stats_season_profile",
        "used_by_legacy_prediction": False,
        "used_by_lambda": False,
        "used_by_market_selection": False,
        "used_by_prompt": False,
        "used_by_snapshot": True,
        "ui_only": False,
        "risk_flags": ["shadow_only_until_id_backfill_complete"],
        "description": "PlayerStats (season-level) by fotmob_player_id; shadow-only (id_backfill pending)",
    },
    {
        "source": "manager_context",
        "used_by_legacy_prediction": False,
        "used_by_lambda": False,
        "used_by_market_selection": False,
        "used_by_prompt": False,
        "used_by_snapshot": True,
        "ui_only": True,
        "risk_flags": [],
        "description": "FotMob manager name + profile from FotMobMatchLineup/MatchManagerAssignment",
    },
    {
        "source": "fifa_ranking",
        "used_by_legacy_prediction": False,
        "used_by_lambda": False,
        "used_by_market_selection": False,
        "used_by_prompt": False,
        "used_by_snapshot": True,
        "ui_only": True,
        "risk_flags": ["nt_only"],
        "description": "FIFA ranking from FifaTeamRanking (NT matches only); snapshot observation",
    },
    {
        "source": "onexbet_odds",
        "used_by_legacy_prediction": True,
        "used_by_lambda": False,
        "used_by_market_selection": True,
        "used_by_prompt": True,
        "used_by_snapshot": True,
        "ui_only": False,
        "risk_flags": ["stale_after_6h", "single_bookmaker_no_sharp_anchor"],
        "description": "MatchOdds from 1xBet (sole odds source); used for edge calc + market selection",
    },
    {
        "source": "graph_audit_snapshot",
        "used_by_legacy_prediction": False,
        "used_by_lambda": False,
        "used_by_market_selection": False,
        "used_by_prompt": False,
        "used_by_snapshot": True,
        "ui_only": False,
        "risk_flags": [],
        "description": "Graph integrity audit result (PASS/WARN/FAIL); readiness gate input",
    },
    {
        "source": "prediction_readiness",
        "used_by_legacy_prediction": True,
        "used_by_lambda": False,
        "used_by_market_selection": True,
        "used_by_prompt": False,
        "used_by_snapshot": True,
        "ui_only": False,
        "risk_flags": [],
        "description": "PredictionReadiness gates; suppresses best_bet when odds missing/stale",
    },
    {
        "source": "llm_signal",
        "used_by_legacy_prediction": True,
        "used_by_lambda": False,
        "used_by_market_selection": True,
        "used_by_prompt": False,
        "used_by_snapshot": True,
        "ui_only": False,
        "risk_flags": [
            "llm_primary_1x2_direction_framework_b",
            "skipped_for_some_leagues_e.g._j1_liga1",
        ],
        "description": "LLM Turn 1 ReAct output (1x2 direction pick); Framework B primary source",
    },
]


# ── Availability check ────────────────────────────────────────────────────────
def _check_availability(db: "Session", match_id: int) -> dict[str, bool]:
    """Check which sources have data in DB for this match."""
    avail: dict[str, bool] = {s["source"]: False for s in _SOURCE_REGISTRY}

    try:
        from backend.models.database import (
            Match, TeamStats, HeadToHead, MatchOdds,
        )
        match = db.query(Match).filter(Match.id == match_id).first()
        if not match:
            return avail

        # canonical_team_identity
        avail["canonical_team_identity"] = bool(
            match.home_canonical_team_id or match.away_canonical_team_id
        )

        # espn_provider_ids
        avail["espn_provider_ids"] = bool(match.sofascore_id)

        # fotmob_provider_ids
        try:
            from backend.models.database import MatchProviderIds
            pid = db.query(MatchProviderIds).filter(
                MatchProviderIds.match_id == str(match_id),
                MatchProviderIds.provider == "fotmob",
            ).first()
            avail["fotmob_provider_ids"] = bool(pid)
        except Exception:
            pass

        # whoscored_provider_ids
        avail["whoscored_provider_ids"] = bool(match.whoscored_url)

        # whoscored_team_statistics
        ts_home = db.query(TeamStats).filter(
            TeamStats.team_name == match.home_team,
            TeamStats.league == match.league,
        ).first()
        ts_away = db.query(TeamStats).filter(
            TeamStats.team_name == match.away_team,
            TeamStats.league == match.league,
        ).first()
        avail["whoscored_team_statistics"] = bool(ts_home or ts_away)

        # whoscored_home_away_condition
        has_venue_split = (
            (ts_home and (ts_home.xg_home_pm is not None or ts_home.xg_away_pm is not None)) or
            (ts_away and (ts_away.xg_home_pm is not None or ts_away.xg_away_pm is not None))
        )
        avail["whoscored_home_away_condition"] = bool(has_venue_split)

        # whoscored_history_context
        h2h_count = db.query(HeadToHead).filter(
            ((HeadToHead.home_team == match.home_team) & (HeadToHead.away_team == match.away_team)) |
            ((HeadToHead.home_team == match.away_team) & (HeadToHead.away_team == match.home_team))
        ).count()
        avail["whoscored_history_context"] = h2h_count > 0

        # fotmob_lineup_graph
        try:
            from backend.models.database import FotMobMatchLineup
            lineup_rows = db.query(FotMobMatchLineup).filter(
                FotMobMatchLineup.match_id == str(match_id)
            ).count()
            avail["fotmob_lineup_graph"] = lineup_rows > 0
        except Exception:
            pass

        # fotmob_player_match_stats_ui
        try:
            from backend.models.database import FotMobMatchPlayerStats
            ps_count = db.query(FotMobMatchPlayerStats).filter(
                FotMobMatchPlayerStats.match_id == str(match_id)
            ).count()
            avail["fotmob_player_match_stats_ui"] = ps_count > 0
        except Exception:
            pass

        # player_stats_season_profile
        try:
            from backend.models.database import FotMobMatchLineupPlayer, PlayerStats
            lp_ids = [
                r.fotmob_player_id for r in
                db.query(FotMobMatchLineupPlayer).filter(
                    FotMobMatchLineupPlayer.match_id == str(match_id)
                ).all()
                if r.fotmob_player_id
            ]
            if lp_ids:
                ps_season = db.query(PlayerStats).filter(
                    PlayerStats.fotmob_player_id.in_(lp_ids)
                ).count()
                avail["player_stats_season_profile"] = ps_season > 0
        except Exception:
            pass

        # manager_context
        try:
            from backend.models.database import MatchManagerAssignment
            mgr_count = db.query(MatchManagerAssignment).filter(
                MatchManagerAssignment.match_id == str(match_id)
            ).count()
            avail["manager_context"] = mgr_count > 0
        except Exception:
            # Fallback: check lineup for manager_name
            avail["manager_context"] = avail.get("fotmob_lineup_graph", False)

        # fifa_ranking
        try:
            from backend.models.database import FifaTeamRanking, FifaRankingSnapshot
            snap = db.query(FifaRankingSnapshot).filter(
                FifaRankingSnapshot.status == "SUCCESS"
            ).first()
            avail["fifa_ranking"] = bool(snap)
        except Exception:
            pass

        # onexbet_odds
        odds_count = db.query(MatchOdds).filter(MatchOdds.match_id == match_id).count()
        avail["onexbet_odds"] = odds_count > 0

        # graph_audit_snapshot — always "available" if match exists (computed on demand)
        avail["graph_audit_snapshot"] = True

        # prediction_readiness — always computed (derived from audit + odds)
        avail["prediction_readiness"] = True

        # llm_signal — available when prediction rows exist with LLM data
        try:
            from backend.models.database import Prediction
            pred_count = db.query(Prediction).filter(Prediction.match_id == match_id).count()
            avail["llm_signal"] = pred_count > 0
        except Exception:
            pass

    except Exception as e:
        logger.debug(f"[DataUsageAudit] availability check failed: {e}")

    return avail


# ── Main report builder ───────────────────────────────────────────────────────
def generate_data_usage_report(db: "Session", match_id: int) -> dict:
    """
    Generate a per-source data usage audit report for a match.

    Returns
    -------
    dict with keys: sources (list), summary (dict), match_id.
    """
    avail = _check_availability(db, match_id)
    sources = []
    for entry in _SOURCE_REGISTRY:
        src = entry["source"]
        sources.append({
            "source": src,
            "available_in_db": avail.get(src, False),
            "used_by_legacy_prediction": entry["used_by_legacy_prediction"],
            "used_by_lambda": entry["used_by_lambda"],
            "used_by_market_selection": entry["used_by_market_selection"],
            "used_by_prompt": entry["used_by_prompt"],
            "used_by_snapshot": entry["used_by_snapshot"],
            "ui_only": entry["ui_only"],
            "risk_flags": entry["risk_flags"],
            "description": entry["description"],
        })

    total = len(sources)
    used_by_pred = sum(1 for s in sources if s["used_by_legacy_prediction"])
    shadow_only = sum(
        1 for s in sources
        if s["available_in_db"] and not s["used_by_legacy_prediction"] and not s["ui_only"]
    )
    not_used = sum(
        1 for s in sources
        if s["available_in_db"] and not s["used_by_legacy_prediction"]
    )

    return {
        "match_id": match_id,
        "sources": sources,
        "summary": {
            "total_sources": total,
            "sources_used_by_prediction": used_by_pred,
            "sources_shadow_only": shadow_only,
            "sources_not_used": not_used,
        },
    }
