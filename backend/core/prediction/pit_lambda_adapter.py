"""
Point-In-Time (PIT) Lambda Adapter — Phase 16.

Produces a production-compatible lambda whose goal inputs are provably leak-free:
as-of team goals (matches before kickoff) blended with the Dixon-Coles team
ratings (which are already fit leak-free, cutoff = match_date). Reuses the
production math (`compute_legacy_lambda`) — does NOT modify it.

Non-PIT inputs are dropped, not faked:
  - adj_lambda (opponent-adjusted from season aggregates) → dropped
  - season xG / venue xG → replaced by as-of goals
  - synthetic-xG from season avg_shots → dropped, flagged SYNTHETIC_XG_CUTOFF_UNKNOWN

Shadow-only: no DB writes, no LLM, no production market selection.
"""
from __future__ import annotations

from datetime import datetime


def compute_production_compatible_lambda_pit(
    db,
    match_id: int,
    cutoff_at: datetime | None = None,
    include_trace: bool = True,
    min_matches: int = 5,
) -> dict:
    """PIT-safe production-compatible lambda. No fake values; blocked → explicit."""
    from backend.models.database import Match
    from backend.tools.materialize_shadow_prediction_snapshot import _enrich_stats_for_match
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    from backend.core.prediction.pit_team_stats import (
        build_team_stats_asof, build_team_variance_asof)
    from backend.services.odds_service import get_odds_summary

    def _blocked(reason: str, extra: dict | None = None) -> dict:
        out = {
            "lambda_mode": "production_compatible_pit",
            "match_id": match_id,
            "pit_safe": True,         # blocked-but-safe: no leak, just unavailable
            "available": False,
            "blocked": True,
            "reason": reason,
            "lambda_home": None, "lambda_away": None, "total_lambda": None,
            "trace": [], "feature_cutoffs": {}, "warnings": [reason],
        }
        if extra:
            out.update(extra)
        return out

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return _blocked("MATCH_NOT_FOUND")

    cutoff = cutoff_at or getattr(match, "match_date", None)
    if cutoff is None:
        return _blocked("CUTOFF_AT_MISSING")

    league = match.league
    # Enrichment is used ONLY to read leak-free DC ratings + NT detection.
    enriched_h, enriched_a = _enrich_stats_for_match(db, match)

    asof_h = build_team_stats_asof(db, match.home_team, cutoff, match_id,
                                   min_matches=min_matches)
    asof_a = build_team_stats_asof(db, match.away_team, cutoff, match_id,
                                   min_matches=min_matches)
    var_h = build_team_variance_asof(db, match.home_team, cutoff, match_id)
    var_a = build_team_variance_asof(db, match.away_team, cutoff, match_id)

    warnings: list[str] = ["SYNTHETIC_XG_CUTOFF_UNKNOWN"]  # season avg_shots dropped

    def _pit_side(asof: dict, enriched: dict) -> dict | None:
        """Build a PIT stats dict from as-of goals + leak-free DC ratings."""
        dc_lambda = enriched.get("dc_lambda")
        if not asof.get("available") and dc_lambda is None:
            return None  # no PIT goal basis and no leak-free DC → cannot build
        side = {
            "stats_source": enriched.get("stats_source"),
            "league": league,
            "dc_lambda": dc_lambda,
            "dc_blend_w": enriched.get("dc_blend_w"),
            "dc_source": enriched.get("dc_source"),
        }
        if asof.get("available"):
            gf = asof["goals_for_mean"]
            ga = asof["goals_against_mean"]
            side.update({
                "xg_per_match": gf, "xg_home_pm": gf, "xg_away_pm": gf,
                "avg_goals_for": gf,
                "xga_per_match": ga, "xga_home_pm": ga, "xga_away_pm": ga,
            })
        return side

    pit_h = _pit_side(asof_h, enriched_h)
    pit_a = _pit_side(asof_a, enriched_a)
    if pit_h is None or pit_a is None:
        return _blocked("INSUFFICIENT_PRIOR_MATCHES",
                        {"home_asof": asof_h.get("reason"),
                         "away_asof": asof_a.get("reason")})

    odds = get_odds_summary(match_id, db)
    lam_h, lam_a, meta = compute_legacy_lambda(
        pit_h, pit_a, league, market_odds=odds, include_trace=include_trace)
    warnings.extend(meta.get("warnings", []))

    if not (asof_h.get("available") and asof_a.get("available")):
        warnings.append("ASOF_GOALS_PARTIAL_USING_DC_RATINGS")

    return {
        "lambda_mode": "production_compatible_pit",
        "match_id": match_id,
        "fixture": f"{match.home_team} vs {match.away_team}",
        "league": league,
        "pit_safe": True,
        "available": True,
        "blocked": False,
        "lambda_home": round(lam_h, 4),
        "lambda_away": round(lam_a, 4),
        "total_lambda": round(lam_h + lam_a, 4),
        "trace": meta.get("steps", []) if include_trace else [],
        "feature_cutoffs": {
            "team_stats": cutoff.isoformat(),
            "team_stats_variance": cutoff.isoformat(),
            "dc_ratings": "match_date_leak_free",
            "synthetic_xg": "UNKNOWN",
        },
        "asof_home": {"available": asof_h.get("available"),
                      "n_matches": asof_h.get("n_matches"),
                      "goals_for_mean": asof_h.get("goals_for_mean"),
                      "goals_against_mean": asof_h.get("goals_against_mean")},
        "asof_away": {"available": asof_a.get("available"),
                      "n_matches": asof_a.get("n_matches"),
                      "goals_for_mean": asof_a.get("goals_for_mean"),
                      "goals_against_mean": asof_a.get("goals_against_mean")},
        "variance_home": {"available": var_h.get("variance_available"),
                          "fallback_reason": var_h.get("fallback_reason")},
        "variance_away": {"available": var_a.get("variance_available"),
                          "fallback_reason": var_a.get("fallback_reason")},
        "warnings": sorted(set(warnings)),
    }
