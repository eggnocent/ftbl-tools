"""
Materialize real legacy lambda for shadow evaluation.

Runs prediction_service preprocessing (stats enrichment, cup blend,
DC ratings) + lambda_computer (NT shrinkage, OffEff, L5, DC blend)
to compute the SAME lambda the prediction pipeline would use — without
calling the LLM and without writing to the Prediction table.

Exports per-match snapshots to JSON for use by evaluate_graph_shadow_lambda.

Usage:
    venv/bin/python -m backend.tools.materialize_shadow_prediction_snapshot \\
        --match-ids 15796,15789,15786,15787 \\
        --mode shadow_only \\
        --no-production-write \\
        --output-json /tmp/shadow_prediction_snapshots.json

Output per match:
    {
        "match_id": 15796,
        "fixture": "Brazil vs Haiti",
        "legacy_lambda_source": "legacy_prediction_pipeline",
        "legacy_lambda": {"home": 1.40, "away": 0.90},
        "graph_shadow_lambda": {"home": 1.454, "away": 0.865},
        "lambda_trace_version": "lambda_trace_v1",
        "used_for_final_prediction": false,
        "production_write": false
    }
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys

logger = logging.getLogger(__name__)


def _enrich_stats_for_match(db, match):
    """Replicate prediction_service team stats enrichment (NO LLM, NO DB writes)."""
    from backend.services.prediction_service import PredictionService, _CUP_LEAGUES, _NT_COMPETITIONS
    from backend.core.math import dc_ratings as _dcr
    from backend.core.math import dc_ratings_nt as _dcnt

    svc = PredictionService(db=db)
    home_stats = svc._apply_goals_fallback(svc._get_enriched_stats(match.home_team, match.league))
    away_stats = svc._apply_goals_fallback(svc._get_enriched_stats(match.away_team, match.league))

    # Cup venue blend (prediction_service lines 224-257)
    if match.league in _CUP_LEAGUES:
        _FULLY_NEUTRAL = {
            "FIFA World Cup", "Copa America", "EURO",
            "Africa Cup of Nations", "AFC Asian Cup", "FIFA Friendlies",
        }
        _UEFA_CLUB = {"Champions League", "Europa League", "Conference League"}
        if match.league in _FULLY_NEUTRAL:
            _blend = 1.0
        elif match.league in _UEFA_CLUB:
            _month = (match.match_date.month
                      if hasattr(match.match_date, "month")
                      else int(str(match.match_date)[5:7]))
            _blend = 0.20 if (_month >= 9 or _month <= 1) else 0.40
        else:
            _blend = 0.50
        for _s in (home_stats, away_stats):
            _ovr_xg = _s.get("xg_per_match") or 0
            if _ovr_xg:
                for _k in ("xg_home_pm", "xg_away_pm", "xg_home_last5", "xg_away_last5"):
                    if _s.get(_k) is not None:
                        _s[_k] = round(_s[_k] * (1 - _blend) + _ovr_xg * _blend, 3)
            _ovr_xga = _s.get("xga_per_match") or 0
            if _ovr_xga:
                for _k in ("xga_home_pm", "xga_away_pm"):
                    if _s.get(_k) is not None:
                        _s[_k] = round(_s[_k] * (1 - _blend) + _ovr_xga * _blend, 3)

    # HA calibration + LeagueEff (prediction_service lines 262-307)
    if match.league not in _CUP_LEAGUES:
        _ha_ratio = svc._compute_league_ha_ratio(match.league)
        if _ha_ratio is not None:
            if _ha_ratio < 1.05:
                _ha_blend = 0.40
            elif _ha_ratio < 1.15:
                _ha_blend = 0.25
            elif _ha_ratio < 1.25:
                _ha_blend = 0.10
            else:
                _ha_blend = 0.0
            if _ha_blend > 0:
                for _s in (home_stats, away_stats):
                    _ovr = _s.get("xg_per_match") or 0
                    if _ovr:
                        for _k in ("xg_home_pm", "xg_away_pm", "xg_home_last5", "xg_away_last5"):
                            if _s.get(_k) is not None:
                                _s[_k] = round(_s[_k] * (1 - _ha_blend) + _ovr * _ha_blend, 3)
            # LeagueEff
            if _ha_ratio < 1.10:
                _lg_eff = svc._compute_league_xg_efficiency(match.league)
                if _lg_eff is not None:
                    for _s in (home_stats, away_stats):
                        for _k in ("xg_per_match", "xg_home_pm", "xg_away_pm",
                                   "xg_home_last5", "xg_away_last5", "xg_last5"):
                            if _s.get(_k) is not None:
                                _s[_k] = round(float(_s[_k]) * _lg_eff, 3)

    # Opponent-adjusted lambda (prediction_service lines 372-383)
    adj_h, adj_a = svc._compute_adjusted_lambdas(home_stats, away_stats, match.league)
    if adj_h is not None:
        home_stats["adj_lambda"] = adj_h
        away_stats["adj_lambda"] = adj_a

    # DC league ratings (prediction_service lines 388-408)
    try:
        _eff_dc_w = _dcr.DC_RATINGS_WEIGHT
        if _eff_dc_w > 0 and match.match_date and match.league not in _CUP_LEAGUES:
            _dcres = _dcr.get_dc_lambdas(
                db, match.league, match.home_team, match.away_team, match.match_date
            )
            if _dcres:
                home_stats["dc_lambda"] = _dcres[0]
                away_stats["dc_lambda"] = _dcres[1]
                home_stats["dc_blend_w"] = away_stats["dc_blend_w"] = _eff_dc_w
                home_stats["dc_source"] = "league"
    except Exception:
        pass

    # DC NT ratings (prediction_service lines 410-445)
    try:
        _eff_nt_w = _dcnt.DC_NT_WEIGHT
        if (_eff_nt_w > 0 and match.match_date
                and match.league in _NT_COMPETITIONS
                and not home_stats.get("dc_lambda")):
            _ntres = _dcnt.get_nt_lambdas(
                db, match.home_team, match.away_team, match.match_date, match.league
            )
            if _ntres:
                home_stats["dc_lambda"] = _ntres[0]
                away_stats["dc_lambda"] = _ntres[1]
                home_stats["dc_blend_w"] = away_stats["dc_blend_w"] = _eff_nt_w
                home_stats["dc_source"] = "nt"
    except Exception:
        pass

    return home_stats, away_stats


def materialize_match(db, match_id: int) -> dict:
    """Compute real legacy λ + shadow trace for one match. No DB writes."""
    from backend.models.database import Match
    from backend.services.odds_service import get_odds_summary
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    from backend.core.prediction.lambda_trace import build_lambda_trace
    from backend.core.prediction.feature_builder import build_prediction_features

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {"match_id": match_id, "error": "match_not_found", "production_write": False}

    try:
        # 1. Enrich stats (NO LLM, NO DB write)
        home_stats, away_stats = _enrich_stats_for_match(db, match)

        # 2. Get odds (read-only)
        market_odds = get_odds_summary(match_id, db)

        # 3. Compute real legacy λ
        lam_h, lam_a, lam_meta = compute_legacy_lambda(
            home_stats, away_stats, match.league, market_odds=market_odds
        )

        # 4. Build graph features
        graph_features = build_prediction_features(db, match_id, mode="snapshot")

        # 5. Build lambda trace with REAL legacy λ
        trace = build_lambda_trace(
            match_id=match_id,
            legacy_lambda_home=lam_h,
            legacy_lambda_away=lam_a,
            graph_features=graph_features,
            mode="shadow",
            include_shadow_probabilities=True,
        )

        shadow = trace.get("graph_shadow", {})
        return {
            "match_id": match_id,
            "fixture": f"{match.home_team} vs {match.away_team}",
            "league": match.league,
            "kickoff": str(match.match_date),
            "legacy_lambda_source": lam_meta.get("lambda_source", "legacy_prediction_pipeline"),
            "legacy_lambda": {
                "home": lam_h,
                "away": lam_a,
            },
            "lambda_computation_steps": lam_meta.get("steps", []),
            "lambda_warnings": lam_meta.get("warnings", []),
            "graph_shadow_lambda": {
                "home": shadow.get("lambda_home"),
                "away": shadow.get("lambda_away"),
            },
            "lambda_trace_version": "lambda_trace_v1",
            "used_for_final_prediction": False,
            "production_write": False,
            "lambda_trace": trace,
        }
    except Exception as e:
        logger.error(f"✗ match {match_id} failed: {e}", exc_info=True)
        return {
            "match_id": match_id,
            "error": str(e),
            "used_for_final_prediction": False,
            "production_write": False,
            "legacy_lambda_source": "error",
        }


def _resolve_ready_match_ids(db) -> list[int]:
    """Scheduled matches with no hard graph audit failure (best-effort: uses status only)."""
    from backend.models.database import Match
    rows = db.query(Match.id).filter(Match.status == "scheduled").order_by(Match.match_date).all()
    return [r[0] for r in rows]


def run(
    match_ids: list[int],
    mode: str = "shadow_only",
    no_production_write: bool = True,
    output_json: str | None = None,
) -> dict:
    from backend.models.database import SessionLocal

    db = SessionLocal()
    results = []
    errors = 0
    try:
        for mid in match_ids:
            logger.info(f"  materializing match {mid}...")
            r = materialize_match(db, mid)
            if "error" in r:
                errors += 1
                logger.error(f"  ✗ {mid}: {r['error']}")
            else:
                lh = r["legacy_lambda"]["home"]
                la = r["legacy_lambda"]["away"]
                sh = (r["graph_shadow_lambda"] or {}).get("home")
                sa = (r["graph_shadow_lambda"] or {}).get("away")
                warnings = r.get("lambda_warnings", [])
                warn_str = f"  ⚠ {warnings}" if warnings else ""
                logger.info(
                    f"  ✓ {r['fixture']}: λ legacy={lh:.3f}/{la:.3f}  "
                    f"shadow={sh:.3f}/{sa:.3f}{warn_str}"
                )
            results.append(r)
    finally:
        db.close()

    report = {
        "match_count": len(match_ids),
        "success_count": len(match_ids) - errors,
        "error_count": errors,
        "mode": mode,
        "production_write": False,
        "used_for_final_prediction": False,
        "results": results,
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[Materialize] Snapshots written to {output_json}")

    return report


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)-8s %(message)s")
    ap = argparse.ArgumentParser(description="Materialize shadow prediction snapshots.")
    grp = ap.add_mutually_exclusive_group(required=True)
    grp.add_argument("--match-ids", help="Comma-separated match IDs")
    grp.add_argument("--scope", choices=["ready-matches"],
                     help="Scope: 'ready-matches' = all scheduled matches")
    ap.add_argument("--mode", default="shadow_only", choices=["shadow_only"])
    ap.add_argument("--no-production-write", action="store_true", default=True)
    ap.add_argument("--output-json", help="Write full report to JSON path")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    if args.scope == "ready-matches":
        from backend.models.database import SessionLocal
        db = SessionLocal()
        try:
            ids = _resolve_ready_match_ids(db)
        finally:
            db.close()
        logger.info(f"[scope=ready-matches] Found {len(ids)} scheduled matches")
    else:
        ids = [int(x.strip()) for x in args.match_ids.split(",")]

    report = run(ids, mode=args.mode, no_production_write=True, output_json=args.output_json)
    if not args.quiet:
        print(f"\n[Materialize] {report['success_count']}/{report['match_count']} matches OK | "
              f"errors={report['error_count']} | production_write=False")
        for r in report["results"]:
            if "error" in r:
                print(f"  ✗ {r['match_id']}: {r['error']}")
            else:
                lh = r["legacy_lambda"]["home"]
                la = r["legacy_lambda"]["away"]
                sw = r.get("lambda_warnings", [])
                warn = f"  ⚠ {sw}" if sw else ""
                print(f"  ✓ {r['fixture']}: λ={lh:.3f}/{la:.3f}{warn}")


if __name__ == "__main__":
    main()
