"""
Phase 4 — Graph prediction feature dataset builder.

Builds a comprehensive flat feature dict per match from DB for corpus
collection, shadow model development, and future ablation studies.

Usage:
    venv/bin/python -m backend.tools.build_graph_prediction_dataset \\
        --match-ids 15796,15789,15786,15787 \\
        --output-json /tmp/graph_prediction_features.json

Rules:
  - Missing fields → null (never fake 0)
  - Manager context in dataset but NOT in λ adjustment
  - FIFA fields only populated for national team matches
  - Bookmaker: 1xBet only (no sharp/consensus wording)
  - No LightGBM or ML dependencies
  - No DB writes
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


def _safe(val):
    """Return val if truthy-or-zero, else None. Prevents fake 0 for missing data."""
    if val is None:
        return None
    if isinstance(val, (int, float)) and val == 0:
        return 0  # 0 is a valid stat
    return val or None


def _round(val, n=4):
    if val is None:
        return None
    try:
        return round(float(val), n)
    except (TypeError, ValueError):
        return None


def build_match_features(db, match_id: int) -> dict:
    """Build flat feature dict for one match. Read-only, no DB writes."""
    from backend.models.database import (
        Match, TeamStats, MatchLineup, MatchOdds, HeadToHead,
        PlayerStats, MatchStatistics, Standing,
    )
    from backend.services.odds_service import get_odds_summary
    from backend.core.prediction.feature_builder import build_prediction_features

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {"match_id": match_id, "error": "match_not_found"}

    # ── Match identity ──────────────────────────────────────────────────────
    from backend.core.config import _NT_COMPETITIONS
    from backend.services.prediction_service import _CUP_LEAGUES
    is_nt = match.league in (_NT_COMPETITIONS or set())
    is_cup = match.league in (_CUP_LEAGUES or set())
    _FULLY_NEUTRAL = {
        "FIFA World Cup", "Copa America", "EURO",
        "Africa Cup of Nations", "AFC Asian Cup", "FIFA Friendlies",
    }
    is_neutral = match.league in _FULLY_NEUTRAL

    identity = {
        "match_id": match_id,
        "league": match.league,
        "home_team": match.home_team,
        "away_team": match.away_team,
        "kickoff_utc": str(match.match_date),
        "status": match.status,
        "is_national_team": is_nt,
        "is_cup": is_cup,
        "is_neutral_venue": is_neutral,
        "home_score": match.home_score,
        "away_score": match.away_score,
        "finished": match.status == "finished",
    }

    # ── Team stats ──────────────────────────────────────────────────────────
    from backend.services.prediction_service import PredictionService
    svc = PredictionService(db=db)
    home_stats_raw = svc._apply_goals_fallback(svc._get_enriched_stats(match.home_team, match.league))
    away_stats_raw = svc._apply_goals_fallback(svc._get_enriched_stats(match.away_team, match.league))

    def _extract_team_stats(s: dict, side: str) -> dict:
        venue_k = "home" if side == "home" else "away"
        return {
            f"{side}_xg_per_match":      _round(s.get("xg_per_match")),
            f"{side}_xga_per_match":     _round(s.get("xga_per_match")),
            f"{side}_xg_last5":          _round(s.get("xg_last5")),
            f"{side}_xga_last5":         _round(s.get("xga_last5")),
            f"{side}_xg_{venue_k}_pm":   _round(s.get(f"xg_{venue_k}_pm")),
            f"{side}_xga_{venue_k}_pm":  _round(s.get(f"xga_{venue_k}_pm")),
            f"{side}_xg_{venue_k}_l5":   _round(s.get(f"xg_{venue_k}_last5")),
            f"{side}_xga_{venue_k}_l5":  _round(s.get(f"xga_{venue_k}_last5")),
            f"{side}_avg_goals_for":     _round(s.get("avg_goals_for")),
            f"{side}_avg_goals_against": _round(s.get("avg_goals_against")),
            f"{side}_matches_played":    _safe(s.get("matches_played")),
            f"{side}_ppda":              _round(s.get("ppda")),
            f"{side}_avg_shots":         _round(s.get("avg_shots")),
            f"{side}_sc_possession_pm":  _round(s.get("sc_possession_pm")),
            f"{side}_sc_shots_pm":       _round(s.get("sc_shots_pm")),
            f"{side}_sc_big_chances_pm": _round(s.get("sc_big_chances_pm")),
            f"{side}_sc_passes_pm":      _round(s.get("sc_passes_pm")),
            f"{side}_adj_lambda":        _round(s.get("adj_lambda")),
            f"{side}_dc_lambda":         _round(s.get("dc_lambda")),
            f"{side}_dc_source":         s.get("dc_source"),
        }

    home_team_stats = _extract_team_stats(home_stats_raw, "home")
    away_team_stats = _extract_team_stats(away_stats_raw, "away")

    # Venue delta (condition: home vs overall / away vs overall)
    home_xg = home_stats_raw.get("xg_per_match")
    home_xg_home = home_stats_raw.get("xg_home_pm")
    away_xg = away_stats_raw.get("xg_per_match")
    away_xg_away = away_stats_raw.get("xg_away_pm")
    venue_deltas = {
        "home_venue_xg_delta": _round((home_xg_home - home_xg) if home_xg_home and home_xg else None),
        "away_venue_xg_delta": _round((away_xg_away - away_xg) if away_xg_away and away_xg else None),
    }

    # ── History context ─────────────────────────────────────────────────────
    from backend.services.form_calculator import (
        calculate_form, calculate_record, calculate_goal_streaks, calculate_venue_form,
    )
    home_form = calculate_form(match.home_team, match.league, db)
    away_form = calculate_form(match.away_team, match.league, db)
    home_rec = calculate_record(match.home_team, match.league, db)
    away_rec = calculate_record(match.away_team, match.league, db)

    history = {
        "home_form_string": home_form,
        "away_form_string": away_form,
        "home_form_home": calculate_venue_form(match.home_team, match.league, db, venue="home"),
        "away_form_away": calculate_venue_form(match.away_team, match.league, db, venue="away"),
        "home_record_w": _safe(home_rec.get("W")),
        "home_record_d": _safe(home_rec.get("D")),
        "home_record_l": _safe(home_rec.get("L")),
        "away_record_w": _safe(away_rec.get("W")),
        "away_record_d": _safe(away_rec.get("D")),
        "away_record_l": _safe(away_rec.get("L")),
    }

    # H2H
    h2h_rows = (
        db.query(HeadToHead)
        .filter(
            ((HeadToHead.home_team == match.home_team) & (HeadToHead.away_team == match.away_team)) |
            ((HeadToHead.home_team == match.away_team) & (HeadToHead.away_team == match.home_team))
        )
        .all()
    )
    history["h2h_count"] = len(h2h_rows)
    if h2h_rows:
        home_wins = sum(1 for r in h2h_rows
                        if ((r.home_team == match.home_team and r.home_score > r.away_score) or
                            (r.away_team == match.home_team and r.away_score > r.home_score))
                        if r.home_score is not None)
        history["h2h_home_wins"] = home_wins
    else:
        history["h2h_home_wins"] = None

    # ── Lineup / player ─────────────────────────────────────────────────────
    lineup_row = (
        db.query(MatchLineup)
        .filter(MatchLineup.match_id == match_id)
        .first()
    ) if True else None  # guard: MatchLineup may not exist

    lineup_available = lineup_row is not None

    try:
        from backend.models.database import FotMobMatchLineup, FotMobMatchLineupPlayer
        fotmob_lineup = (
            db.query(FotMobMatchLineup)
            .filter(FotMobMatchLineup.match_id == match_id)
            .first()
        )
        home_players = []
        away_players = []
        if fotmob_lineup:
            home_players = (
                db.query(FotMobMatchLineupPlayer)
                .filter(FotMobMatchLineupPlayer.lineup_id == fotmob_lineup.id,
                        FotMobMatchLineupPlayer.side == "home",
                        FotMobMatchLineupPlayer.is_starter.is_(True))
                .all()
            )
            away_players = (
                db.query(FotMobMatchLineupPlayer)
                .filter(FotMobMatchLineupPlayer.lineup_id == fotmob_lineup.id,
                        FotMobMatchLineupPlayer.side == "away",
                        FotMobMatchLineupPlayer.is_starter.is_(True))
                .all()
            )
    except Exception:
        fotmob_lineup = None
        home_players = []
        away_players = []

    lineup = {
        "sofascore_lineup_available": lineup_available,
        "fotmob_lineup_available": fotmob_lineup is not None,
        "home_starter_count": len(home_players) or None,
        "away_starter_count": len(away_players) or None,
    }

    # Player stats coverage
    try:
        from backend.models.database import PlayerStats as PS
        home_ps_count = db.query(PS).filter(
            PS.player_id.in_([p.player_id for p in home_players if p.player_id])
        ).count() if home_players else None
        away_ps_count = db.query(PS).filter(
            PS.player_id.in_([p.player_id for p in away_players if p.player_id])
        ).count() if away_players else None
    except Exception:
        home_ps_count = away_ps_count = None

    lineup["home_player_stats_coverage"] = home_ps_count
    lineup["away_player_stats_coverage"] = away_ps_count

    # ── Manager context (trace-only, no λ adjustment) ───────────────────────
    manager = {
        "home_manager_id": None,
        "away_manager_id": None,
        "home_manager_name": None,
        "away_manager_name": None,
        "home_manager_available": False,
        "away_manager_available": False,
        "manager_context_source": "not_implemented",
        "manager_lambda_adjustment": False,
    }
    # Try graph features for manager info
    try:
        gf = build_prediction_features(db, match_id, mode="snapshot")
        mgr_ctx = gf.get("manager_context", {})
        if mgr_ctx.get("home", {}).get("manager_name"):
            manager["home_manager_name"] = mgr_ctx["home"]["manager_name"]
            manager["home_manager_available"] = bool(mgr_ctx["home"].get("profile_available"))
        if mgr_ctx.get("away", {}).get("manager_name"):
            manager["away_manager_name"] = mgr_ctx["away"]["manager_name"]
            manager["away_manager_available"] = bool(mgr_ctx["away"].get("profile_available"))
        manager["manager_context_source"] = "graph_features_v1"
    except Exception:
        gf = {}

    # ── FIFA ranking (national team only) ───────────────────────────────────
    if is_nt:
        try:
            nt_ctx = gf.get("national_team_context", {})
            fifa = {
                "home_fifa_rank":   _safe(nt_ctx.get("home_fifa_rank")),
                "away_fifa_rank":   _safe(nt_ctx.get("away_fifa_rank")),
                "fifa_rank_gap":    _safe(nt_ctx.get("fifa_rank_gap")),
                "home_fifa_tier":   nt_ctx.get("home_fifa_tier"),
                "away_fifa_tier":   nt_ctx.get("away_fifa_tier"),
                "home_fifa_points": None,
                "away_fifa_points": None,
                "fifa_points_gap":  None,
                "fifa_signal_pct":  None,
            }
            # Try to get FIFA ranking signal pct from lambda trace (if available)
            lt = gf.get("lambda_trace_v1") or {}
            for comp in lt.get("components", []):
                if comp.get("name") == "fifa_ranking_signal":
                    fifa["fifa_signal_pct"] = _round(comp.get("home_adjustment_pct", 0) * 100)
        except Exception:
            fifa = {k: None for k in ["home_fifa_rank", "away_fifa_rank", "fifa_rank_gap",
                                       "home_fifa_tier", "away_fifa_tier", "home_fifa_points",
                                       "away_fifa_points", "fifa_points_gap", "fifa_signal_pct"]}
    else:
        fifa = {k: None for k in ["home_fifa_rank", "away_fifa_rank", "fifa_rank_gap",
                                   "home_fifa_tier", "away_fifa_tier", "home_fifa_points",
                                   "away_fifa_points", "fifa_points_gap", "fifa_signal_pct"]}
        fifa["note"] = "FIFA fields not populated for club matches"

    # ── Odds (1xBet, read-only) ─────────────────────────────────────────────
    odds_summary = get_odds_summary(match_id, db)
    if odds_summary:
        h2h_odds = odds_summary.get("h2h") or {}
        totals = odds_summary.get("totals") or {}
        btts = odds_summary.get("btts") or {}
        _fetched = odds_summary.get("fetched_at")
        _age_min = None
        if _fetched:
            try:
                from datetime import datetime as _dt, timezone as _tz
                _ft = _dt.fromisoformat(str(_fetched)) if isinstance(_fetched, str) else _fetched
                if _ft.tzinfo is None:
                    from datetime import timezone as _tz
                    _ft = _ft.replace(tzinfo=_tz.utc)
                _now = _dt.now(_tz.utc)
                _age_min = round((_now - _ft).total_seconds() / 60)
            except Exception:
                pass
        odds_ctx = {
            "odds_available": True,
            "bookmaker": "1xBet",
            "odds_snapshot_at": str(_fetched) if _fetched else None,
            "odds_snapshot_age_minutes": _age_min,
            "implied_home": _round(h2h_odds.get("implied_home")),
            "implied_draw": _round(h2h_odds.get("implied_draw")),
            "implied_away": _round(h2h_odds.get("implied_away")),
            "implied_over_2_5": _round(totals.get("implied_over")),
            "implied_under_2_5": _round(totals.get("implied_under")),
            "implied_btts_yes": _round(btts.get("implied_yes")),
            "implied_btts_no": _round(btts.get("implied_no")),
            "overround_1x2": _round(h2h_odds.get("vig_pct")),
            "market_count": _safe(odds_summary.get("bookmaker_count")),
        }
    else:
        odds_ctx = {
            "odds_available": False,
            "bookmaker": "1xBet",
            "odds_snapshot_at": None,
            "odds_snapshot_age_minutes": None,
            "implied_home": None, "implied_draw": None, "implied_away": None,
            "implied_over_2_5": None, "implied_under_2_5": None,
            "implied_btts_yes": None, "implied_btts_no": None,
            "overround_1x2": None, "market_count": None,
        }

    # ── Graph audit / readiness ─────────────────────────────────────────────
    audit_ctx = {}
    try:
        from backend.core.prediction.snapshot_builder import build_feature_snapshot
        snap = gf  # already built above
        audit = snap.get("graph_audit") or {}
        dq = snap.get("data_quality") or {}
        audit_ctx = {
            "graph_audit_result": audit.get("status"),
            "ready_for_ui": audit.get("ready_for_ui"),
            "ready_for_prematch_analysis": audit.get("ready_for_prematch_analysis"),
            "ready_for_prediction_data_layer": audit.get("ready_for_prediction_data_layer"),
            "hard_failure_count": _safe(audit.get("hard_failures")),
            "warning_count": _safe(audit.get("warnings")),
            "data_quality_tier": dq.get("tier"),
            "lambda_source_home": dq.get("lambda_source_home"),
            "lambda_source_away": dq.get("lambda_source_away"),
            "has_odds": dq.get("has_odds"),
            "has_xg": dq.get("has_xg"),
        }
    except Exception:
        audit_ctx = {
            "graph_audit_result": None,
            "ready_for_ui": None,
            "ready_for_prematch_analysis": None,
            "ready_for_prediction_data_layer": None,
            "hard_failure_count": None,
            "warning_count": None,
        }

    return {
        **identity,
        **home_team_stats,
        **away_team_stats,
        **venue_deltas,
        "history": history,
        "lineup": lineup,
        "manager": manager,
        "fifa": fifa,
        "odds": odds_ctx,
        "audit": audit_ctx,
        "feature_schema_version": "graph_v1",
        "dataset_built_at": datetime.now(timezone.utc).isoformat(),
    }


def run(match_ids: list[int], output_json: str | None = None) -> dict:
    from backend.models.database import SessionLocal
    db = SessionLocal()
    records = []
    errors = 0
    try:
        for mid in match_ids:
            try:
                row = build_match_features(db, mid)
                records.append(row)
                if "error" not in row:
                    logger.info(f"  ✓ {mid}: {row.get('home_team')} vs {row.get('away_team')}")
                else:
                    logger.error(f"  ✗ {mid}: {row.get('error')}")
                    errors += 1
            except Exception as e:
                logger.error(f"  ✗ {mid}: {e}", exc_info=True)
                records.append({"match_id": mid, "error": str(e)})
                errors += 1
    finally:
        db.close()

    report = {
        "schema_version": "graph_v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "match_count": len(records),
        "error_count": errors,
        "records": records,
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[DatasetBuilder] Written to {output_json}")

    return report


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Graph prediction feature dataset builder (Phase 4)")
    ap.add_argument("--match-ids", required=True)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    ids = [int(x.strip()) for x in args.match_ids.split(",")]
    report = run(ids, output_json=args.output_json)
    if not args.quiet:
        print(f"\n[DatasetBuilder] {report['match_count'] - report['error_count']}/"
              f"{report['match_count']} OK")
        for r in report["records"]:
            if "error" not in r:
                print(f"  ✓ {r['match_id']}: {r['home_team']} vs {r['away_team']} "
                      f"| odds={r['odds']['odds_available']}"
                      f"| nt={r['is_national_team']}")
    if report["error_count"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
