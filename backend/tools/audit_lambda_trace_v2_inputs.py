"""
audit_lambda_trace_v2_inputs.py — Phase 7.6 diagnostic.

For each match, checks what data is actually available vs what each v2 component
reads, and reports per-component readiness + wiring issues.

Output JSON per match:
  {
    "match_id": int,
    "fixture": str,
    "inputs": {
      "team_stats_db": { "home": {...}, "away": {...} },  # from _enrich_stats_for_match
      "gf_team_strength": { "home": {...}, "away": {...} }, # from build_prediction_features
      "odds_summary": { "available": bool, "implied_home": float|null, ... },
      "player_context": { "heuristic_coverage": float|null, "home_avg_rating": float|null },
      "manager_context": { "home_name": str|null, "away_name": str|null },
      "national_team_context": { "is_nt": bool, "fifa_rank_home": int|null, ... },
    },
    "component_readiness": {
      "team_strength_v2":            { "ready": bool, "via": str, "issue": str|null },
      "venue_condition_v2":          { "ready": bool, "via": str, "issue": str|null },
      "fifa_ranking_v2":             { "ready": bool, "via": str, "issue": str|null },
      "player_starter_aggregate_v2": { "ready": bool, "via": str, "issue": str|null },
      "manager_context_v2":          { "ready": bool, "via": str, "issue": str|null },
      "odds_sanity_1xbet_v2":        { "ready": bool, "via": str, "issue": str|null },
    },
    "wiring_issues": [ str, ... ],
  }

used_for_final_prediction=False — diagnostic only.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


def _is_real(val) -> bool:
    """Return True if val is a non-None, non-zero numeric value."""
    try:
        return val is not None and float(val) != 0.0
    except (TypeError, ValueError):
        return False


def _readiness_team_strength(home_ts: dict, away_ts: dict, gf_home: dict, gf_away: dict) -> dict:
    """Check team_strength_v2 data readiness."""
    issues = []
    via = []

    h_mp  = home_ts.get("matches_played") or 0
    a_mp  = away_ts.get("matches_played") or 0
    h_xg  = home_ts.get("xg_per_match")
    a_xg  = away_ts.get("xg_per_match")
    h_gf  = home_ts.get("avg_goals_for")
    a_gf  = away_ts.get("avg_goals_for")
    h_sh  = home_ts.get("avg_shots")
    a_sh  = away_ts.get("avg_shots")

    # Check gf section vs DB
    gf_h_mp  = (gf_home or {}).get("apps") or (gf_home or {}).get("matches_played") or 0
    gf_h_xg  = (gf_home or {}).get("xg_per_match")
    if gf_h_mp == 0 and h_mp > 0:
        issues.append(f"gf[team_strength][home][apps]=0 but DB has mp={h_mp} — wiring bug (was using gf, now fixed to DB)")
    if gf_h_xg is None and h_xg is not None:
        issues.append(f"gf[team_strength][home][xg_per_match]=null but DB has xg={h_xg:.3f}")

    min_mp = min(int(h_mp), int(a_mp))
    if min_mp == 0:
        return {
            "ready": False,
            "via": "DB_TEAMSTATS",
            "issue": f"min_apps=0 (home={h_mp}, away={a_mp})",
            "db_home_mp": h_mp, "db_away_mp": a_mp,
            "wiring_issues": issues,
        }

    if h_xg is not None and a_xg is not None:
        via.append(f"XG home={h_xg:.3f} away={a_xg:.3f}")
    elif h_gf is not None and a_gf is not None:
        via.append(f"GOALS_FALLBACK gf_home={h_gf:.2f} gf_away={a_gf:.2f}")
    elif h_sh is not None and a_sh is not None:
        via.append(f"SHOTS_ONLY sh_home={h_sh:.1f} sh_away={a_sh:.1f}")
    else:
        return {
            "ready": False, "via": "DB_TEAMSTATS",
            "issue": "No xg/goals/shots in DB",
            "db_home_mp": h_mp, "db_away_mp": a_mp,
            "wiring_issues": issues,
        }

    return {
        "ready": True, "via": f"DB_TEAMSTATS ({'; '.join(via)})",
        "issue": None,
        "db_home_mp": h_mp, "db_away_mp": a_mp,
        "wiring_issues": issues,
    }


def _readiness_venue(home_ts: dict, away_ts: dict, is_neutral: bool) -> dict:
    if is_neutral:
        return {"ready": True, "via": "NEUTRAL_VENUE (adj=0)", "issue": None}
    h_xg_home = home_ts.get("xg_home_pm")
    a_xg_away = away_ts.get("xg_away_pm")
    if h_xg_home is not None or a_xg_away is not None:
        return {
            "ready": True,
            "via": f"VENUE_SPLIT h_xg_home={h_xg_home} a_xg_away={a_xg_away}",
            "issue": None,
        }
    return {
        "ready": False, "via": "DB_TEAMSTATS",
        "issue": "xg_home_pm / xg_away_pm both null — venue split unavailable",
    }


def _readiness_fifa(nt_ctx: dict, is_nt: bool) -> dict:
    if not is_nt:
        return {"ready": False, "via": "N/A", "issue": "Not a national team match"}
    pts_h = nt_ctx.get("home_fifa_points")
    pts_a = nt_ctx.get("away_fifa_points")
    rank_h = nt_ctx.get("home_fifa_rank")
    rank_a = nt_ctx.get("away_fifa_rank")
    if pts_h is not None and pts_a is not None:
        return {
            "ready": True,
            "via": f"FIFA_POINTS gap={float(pts_h)-float(pts_a):.0f}",
            "issue": None,
        }
    if rank_h is not None and rank_a is not None:
        return {
            "ready": True,
            "via": f"FIFA_RANK_FALLBACK gap={int(rank_h)-int(rank_a)}",
            "issue": None,
        }
    return {"ready": False, "via": "NT_CONTEXT", "issue": "FIFA points and rank both null"}


def _readiness_player(pc: dict) -> dict:
    pred = (pc.get("prediction_stats") or {})
    cov   = float(pred.get("heuristic_coverage") or 0.0)
    exact = float(pred.get("provider_exact_coverage") or 0.0)
    h_rat = pc.get("home_avg_rating")
    a_rat = pc.get("away_avg_rating")
    issues = []
    if cov >= 0.50:
        if h_rat is None or a_rat is None:
            issues.append(f"coverage={cov:.2f} OK but home_avg_rating={h_rat} / away_avg_rating={a_rat} → adj=0 (trace-only)")
        return {
            "ready": True,
            "via": f"PLAYER_CONTEXT coverage={cov:.2f} exact={exact:.2f}",
            "issue": "; ".join(issues) if issues else None,
            "has_ratings": h_rat is not None and a_rat is not None,
        }
    return {
        "ready": False, "via": "PLAYER_CONTEXT",
        "issue": f"heuristic_coverage={cov:.2f} < 0.50 threshold",
        "has_ratings": False,
    }


def _readiness_manager(mc: dict) -> dict:
    home_m = (mc.get("home") or {}).get("manager_name")
    away_m = (mc.get("away") or {}).get("manager_name")
    h_wr   = (mc.get("home") or {}).get("win_rate")
    a_wr   = (mc.get("away") or {}).get("win_rate")
    return {
        "ready": True,  # always trace-active (adj=0 without win_rate, that's expected)
        "via": f"MANAGER_CONTEXT home={home_m} away={away_m}",
        "issue": "No win_rate — trace-only (adj=0)" if (h_wr is None or a_wr is None) else None,
        "has_win_rate": h_wr is not None and a_wr is not None,
    }


def _readiness_odds(odds_summary: dict | None) -> dict:
    if not odds_summary:
        return {"ready": False, "via": "1XBET", "issue": "No odds in DB"}
    h2h = odds_summary.get("h2h") or {}
    impl_h = h2h.get("implied_home")
    if impl_h is not None:
        return {
            "ready": True,
            "via": f"1XBET implied_home={impl_h:.4f}",
            "issue": None,
        }
    return {"ready": False, "via": "1XBET", "issue": "Odds row exists but implied_home=null"}


def audit_match(db, match_id: int) -> dict:
    """Run full input audit for one match."""
    from backend.models.database import Match

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {"match_id": match_id, "error": "match_not_found",
                "used_for_final_prediction": False}

    try:
        from backend.core.prediction.feature_builder import build_prediction_features
        from backend.tools.materialize_shadow_prediction_snapshot import _enrich_stats_for_match
        from backend.services.odds_service import get_odds_summary

        gf = build_prediction_features(db, match_id, mode="snapshot")

        # Real TeamStats from DB
        enriched = _enrich_stats_for_match(db, match)
        if isinstance(enriched, tuple) and len(enriched) == 2:
            home_ts, away_ts = enriched
        else:
            home_ts, away_ts = {}, {}

        # Graph features team_strength section (for comparison)
        ts_sec  = gf.get("team_strength", {})
        gf_home = ts_sec.get("home") or {}
        gf_away = ts_sec.get("away") or {}

        # Context
        nt_ctx    = gf.get("national_team_context", {}) or {}
        mgr_ctx   = gf.get("manager_context", {}) or {}
        plr_ctx   = gf.get("player_context", {}) or {}
        match_ctx = gf.get("match", {}) or {}

        is_nt      = bool(nt_ctx.get("is_national_team_match"))
        is_neutral = bool(match_ctx.get("is_neutral_or_tournament_context"))

        # Odds
        odds_summary = get_odds_summary(match_id, db)
        h2h_odds = (odds_summary or {}).get("h2h") or {}

        # Build readiness per component
        cr_team   = _readiness_team_strength(home_ts, away_ts, gf_home, gf_away)
        cr_venue  = _readiness_venue(home_ts, away_ts, is_neutral)
        cr_fifa   = _readiness_fifa(nt_ctx, is_nt)
        cr_player = _readiness_player(plr_ctx)
        cr_mgr    = _readiness_manager(mgr_ctx)
        cr_odds   = _readiness_odds(odds_summary)

        # Aggregate wiring issues
        wiring_issues: list[str] = []
        for comp_name, cr in [
            ("team_strength_v2", cr_team),
            ("venue_condition_v2", cr_venue),
            ("fifa_ranking_v2", cr_fifa),
            ("player_starter_aggregate_v2", cr_player),
            ("manager_context_v2", cr_mgr),
            ("odds_sanity_1xbet_v2", cr_odds),
        ]:
            issue = cr.get("issue")
            if issue and "wiring" in issue.lower():
                wiring_issues.append(f"{comp_name}: {issue}")
            elif issue and not cr.get("ready"):
                # non-ready without wiring error = data genuinely missing
                pass
            # Include explicit wiring_issues from sub-dict
            for wi in cr.get("wiring_issues", []):
                wiring_issues.append(f"{comp_name}: {wi}")

        return {
            "match_id":   match_id,
            "fixture":    f"{match.home_team} vs {match.away_team}",
            "league":     match.league,
            "is_nt":      is_nt,
            "is_neutral": is_neutral,
            "used_for_final_prediction": False,
            "inputs": {
                "team_stats_db": {
                    "home": {k: v for k, v in home_ts.items()
                             if k in ("matches_played", "xg_per_match", "xga_per_match",
                                      "avg_goals_for", "avg_goals_against",
                                      "avg_shots", "xg_home_pm", "xg_away_pm",
                                      "xga_home_pm", "xga_away_pm")
                             and v is not None},
                    "away": {k: v for k, v in away_ts.items()
                             if k in ("matches_played", "xg_per_match", "xga_per_match",
                                      "avg_goals_for", "avg_goals_against",
                                      "avg_shots", "xg_home_pm", "xg_away_pm",
                                      "xga_home_pm", "xga_away_pm")
                             and v is not None},
                },
                "gf_team_strength": {
                    "home_apps":      gf_home.get("apps"),
                    "home_xg":        gf_home.get("xg_per_match"),
                    "away_apps":      gf_away.get("apps"),
                    "away_xg":        gf_away.get("xg_per_match"),
                    "note": "all-null for NT/WC if WhoScored data not available",
                },
                "odds": {
                    "available":     cr_odds["ready"],
                    "implied_home":  h2h_odds.get("implied_home"),
                    "implied_draw":  h2h_odds.get("implied_draw"),
                    "implied_away":  h2h_odds.get("implied_away"),
                    "source":        (odds_summary or {}).get("source"),
                },
                "player_context": {
                    "heuristic_coverage":    (plr_ctx.get("prediction_stats") or {}).get("heuristic_coverage"),
                    "provider_exact_coverage": (plr_ctx.get("prediction_stats") or {}).get("provider_exact_coverage"),
                    "home_avg_rating":       plr_ctx.get("home_avg_rating"),
                    "away_avg_rating":       plr_ctx.get("away_avg_rating"),
                    "joined_season_stats":   (plr_ctx.get("prediction_stats") or {}).get("joined_season_stats"),
                },
                "manager_context": {
                    "home_name":     (mgr_ctx.get("home") or {}).get("manager_name"),
                    "away_name":     (mgr_ctx.get("away") or {}).get("manager_name"),
                    "home_win_rate": (mgr_ctx.get("home") or {}).get("win_rate"),
                    "away_win_rate": (mgr_ctx.get("away") or {}).get("win_rate"),
                },
                "national_team_context": {
                    "is_nt":            is_nt,
                    "home_fifa_rank":   nt_ctx.get("home_fifa_rank"),
                    "away_fifa_rank":   nt_ctx.get("away_fifa_rank"),
                    "home_fifa_points": nt_ctx.get("home_fifa_points"),
                    "away_fifa_points": nt_ctx.get("away_fifa_points"),
                    "rank_snapshot_date": nt_ctx.get("ranking_snapshot_date"),
                },
            },
            "component_readiness": {
                "team_strength_v2":            cr_team,
                "venue_condition_v2":           cr_venue,
                "fifa_ranking_v2":              cr_fifa,
                "player_starter_aggregate_v2":  cr_player,
                "manager_context_v2":           cr_mgr,
                "odds_sanity_1xbet_v2":         cr_odds,
            },
            "wiring_issues": wiring_issues,
        }

    except Exception as e:
        logger.error(f"audit_match {match_id} failed: {e}", exc_info=True)
        return {
            "match_id": match_id,
            "error": str(e),
            "used_for_final_prediction": False,
        }


def run(match_ids: list[int], output_json: str | None = None) -> dict:
    from backend.models.database import SessionLocal

    db = SessionLocal()
    results = []
    try:
        for mid in match_ids:
            r = audit_match(db, mid)
            results.append(r)
            fixture = r.get("fixture", str(mid))
            issues  = r.get("wiring_issues", [])
            cr      = r.get("component_readiness", {})
            ready   = [k for k, v in cr.items() if v.get("ready")]
            not_ready = [k for k, v in cr.items() if not v.get("ready")]
            logger.info(f"  {fixture}: ready={len(ready)} not_ready={len(not_ready)} wiring_issues={len(issues)}")
    finally:
        db.close()

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "used_for_final_prediction": False,
        "match_count": len(match_ids),
        "results": results,
        "summary": {
            "matches_with_wiring_issues": sum(1 for r in results if r.get("wiring_issues")),
            "component_ready_counts": {
                comp: sum(1 for r in results
                          if (r.get("component_readiness") or {}).get(comp, {}).get("ready"))
                for comp in (
                    "team_strength_v2", "venue_condition_v2", "fifa_ranking_v2",
                    "player_starter_aggregate_v2", "manager_context_v2", "odds_sanity_1xbet_v2"
                )
            },
        },
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[AuditV2Inputs] Report written to {output_json}")

    return report


def _print_report(report: dict) -> None:
    print(f"\n{'='*65}")
    print(f"Lambda Trace v2 Input Audit — {report['generated_at'][:10]}")
    print(f"used_for_final_prediction=False")
    print(f"{'='*65}\n")

    for r in report["results"]:
        if "error" in r:
            print(f"  {r.get('match_id')}: ERROR — {r['error']}")
            continue

        print(f"Match {r['match_id']}: {r['fixture']} ({r['league']})  NT={r['is_nt']}  neutral={r['is_neutral']}")

        # DB vs gf comparison
        inp = r.get("inputs", {})
        db_ts = inp.get("team_stats_db", {})
        gf_ts = inp.get("gf_team_strength", {})
        print(f"  DB TeamStats: home_mp={db_ts.get('home',{}).get('matches_played')} "
              f"home_xg={db_ts.get('home',{}).get('xg_per_match')} "
              f"away_mp={db_ts.get('away',{}).get('matches_played')} "
              f"away_xg={db_ts.get('away',{}).get('xg_per_match')}")
        print(f"  gf[team_strength]: home_apps={gf_ts.get('home_apps')} "
              f"home_xg={gf_ts.get('home_xg')} away_apps={gf_ts.get('away_apps')}")

        odds_inp = inp.get("odds", {})
        print(f"  Odds: available={odds_inp.get('available')} "
              f"impl_home={odds_inp.get('implied_home')}")

        plr_inp = inp.get("player_context", {})
        print(f"  Player: coverage={plr_inp.get('heuristic_coverage')} "
              f"home_rating={plr_inp.get('home_avg_rating')}")

        mc_inp = inp.get("manager_context", {})
        print(f"  Manager: {mc_inp.get('home_name')} vs {mc_inp.get('away_name')} "
              f"win_rates={mc_inp.get('home_win_rate')}/{mc_inp.get('away_win_rate')}")

        # Component readiness
        cr = r.get("component_readiness", {})
        print("  Component readiness:")
        for comp, v in cr.items():
            status = "✓" if v.get("ready") else "✗"
            print(f"    {status} {comp:<35} {v.get('via','')}")
            if v.get("issue"):
                print(f"         issue: {v['issue']}")

        # Wiring issues
        wi = r.get("wiring_issues", [])
        if wi:
            print(f"  ⚡ WIRING ISSUES ({len(wi)}):")
            for w in wi:
                print(f"    - {w}")
        else:
            print("  ✓ No wiring issues")
        print()

    s = report.get("summary", {})
    print(f"Summary: {s.get('matches_with_wiring_issues', 0)} match(es) with wiring issues")
    crc = s.get("component_ready_counts", {})
    print("Component ready counts:")
    for comp, n in crc.items():
        print(f"  {comp}: {n}/{report['match_count']}")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Lambda trace v2 input audit — Phase 7.6")
    grp = ap.add_mutually_exclusive_group(required=True)
    grp.add_argument("--match-ids", help="Comma-separated match IDs")
    grp.add_argument("--scope", choices=["ready-matches"],
                     help="Scope: 'ready-matches' = scheduled + odds available")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    if args.scope == "ready-matches":
        from backend.models.database import SessionLocal, Match, MatchOdds
        from sqlalchemy import exists
        db = SessionLocal()
        try:
            rows = (db.query(Match.id)
                      .filter(Match.status == "scheduled")
                      .filter(exists().where(MatchOdds.match_id == Match.id))
                      .order_by(Match.match_date)
                      .all())
            ids = [r[0] for r in rows]
        finally:
            db.close()
        logger.info(f"[scope=ready-matches] Found {len(ids)} matches")
    else:
        ids = [int(x.strip()) for x in args.match_ids.split(",") if x.strip()]

    report = run(ids, output_json=args.output_json)
    if not args.quiet:
        _print_report(report)


if __name__ == "__main__":
    main()
