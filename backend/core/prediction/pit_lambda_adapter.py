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
    use_pit_synthetic_xg: bool = True,
) -> dict:
    """PIT-safe production-compatible lambda. No fake values; blocked → explicit.

    With use_pit_synthetic_xg=True the lambda prefers leak-free match-level xG
    (prior matches before cutoff); when that xG is unavailable it falls back to
    as-of goals (still PIT-safe) and reports synthetic_xg_status=SAFE_UNAVAILABLE.
    """
    from backend.models.database import Match
    from backend.tools.materialize_shadow_prediction_snapshot import _enrich_stats_for_match
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    from backend.core.prediction.pit_team_stats import (
        build_team_stats_asof, build_team_variance_asof)
    from backend.core.prediction.pit_xg_adapter import build_synthetic_xg_asof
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
    xg_h = (build_synthetic_xg_asof(db, match.home_team, cutoff, match_id,
                                    min_matches=min_matches)
            if use_pit_synthetic_xg else {"xg_available": False})
    xg_a = (build_synthetic_xg_asof(db, match.away_team, cutoff, match_id,
                                    min_matches=min_matches)
            if use_pit_synthetic_xg else {"xg_available": False})

    warnings: list[str] = []
    xg_sources: list[str] = []

    def _pit_side(asof: dict, xg_asof: dict, enriched: dict) -> dict | None:
        """Build a PIT stats dict from leak-free xG (preferred) or as-of goals."""
        dc_lambda = enriched.get("dc_lambda")
        if not asof.get("available") and not xg_asof.get("xg_available") and dc_lambda is None:
            return None  # no PIT goal/xG basis and no leak-free DC → cannot build
        side = {
            "stats_source": enriched.get("stats_source"),
            "league": league,
            "dc_lambda": dc_lambda,
            "dc_blend_w": enriched.get("dc_blend_w"),
            "dc_source": enriched.get("dc_source"),
        }
        if use_pit_synthetic_xg and xg_asof.get("xg_available"):
            xgf = xg_asof["xg_for_mean"]; xga = xg_asof["xg_against_mean"]
            side.update({
                "xg_per_match": xgf, "xg_home_pm": xgf, "xg_away_pm": xgf,
                "xga_per_match": xga, "xga_home_pm": xga, "xga_away_pm": xga,
            })
            # Real as-of goals feed the OffEff correction (goals/xG), if available.
            if asof.get("available"):
                side["avg_goals_for"] = asof["goals_for_mean"]
            xg_sources.append("pit_match_level_xg")
        elif asof.get("available"):
            gf = asof["goals_for_mean"]; ga = asof["goals_against_mean"]
            side.update({
                "xg_per_match": gf, "xg_home_pm": gf, "xg_away_pm": gf,
                "avg_goals_for": gf,
                "xga_per_match": ga, "xga_home_pm": ga, "xga_away_pm": ga,
            })
            xg_sources.append("goals_fallback")
        else:
            xg_sources.append("dc_only")
        return side

    pit_h = _pit_side(asof_h, xg_h, enriched_h)
    pit_a = _pit_side(asof_a, xg_a, enriched_a)
    if pit_h is None or pit_a is None:
        return _blocked("INSUFFICIENT_PRIOR_MATCHES",
                        {"home_asof": asof_h.get("reason"),
                         "away_asof": asof_a.get("reason")})

    # Leak-free DC opponent-adjustment applied iff either side carries a dc_lambda.
    dc_applied = bool(enriched_h.get("dc_lambda") is not None
                      or enriched_a.get("dc_lambda") is not None)

    # Synthetic-xG status: SAFE if both sides used leak-free xG; SAFE_UNAVAILABLE
    # if any side fell back to as-of goals.
    both_xg = all(s == "pit_match_level_xg" for s in xg_sources)
    synthetic_xg_status = "SAFE" if both_xg else "SAFE_UNAVAILABLE"
    if not both_xg:
        warnings.append("PIT_SYNTHETIC_XG_UNAVAILABLE_FALLBACK_GOALS")

    odds = get_odds_summary(match_id, db)
    lam_h, lam_a, meta = compute_legacy_lambda(
        pit_h, pit_a, league, market_odds=odds, include_trace=include_trace)
    warnings.extend(meta.get("warnings", []))

    if not (asof_h.get("available") and asof_a.get("available")):
        warnings.append("ASOF_GOALS_PARTIAL_USING_DC_RATINGS")

    # Phase 30 — source provenance.
    # sc_* Sofascore season aggregates are NOT present in pit_h/pit_a — _pit_side()
    # builds the stats dict from scratch using only PIT goals / MatchStatistics xG.
    # Per-match MatchStatistics.home_xg (Sofascore-scraped) is PIT-safe with cutoff
    # and is labelled "sofascore_match_level_xg" so callers can audit the source.
    _xg_src_tag = "sofascore_match_level_xg" if both_xg else "SAFE_UNAVAILABLE_GOALS_PROXY"
    _source_provenance = {
        "team_stats_source":           "EXISTING_PIT_TEAM_STATS",
        "xg_source":                   _xg_src_tag,
        "sofascore_used":              False,
        "whoscored_used":              False,
        "whoscored_fallback_explicit": True,
        "existing_pit_fallback_used":  (not both_xg),
        "fallback_reason":             ("PIT_SYNTHETIC_XG_UNAVAILABLE" if not both_xg else None),
        "source_policy":               "phase_30_v1",
    }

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
        "lambda_source": "compute_production_compatible_lambda_pit",
        "dc_applied": dc_applied,
        "opponent_adjustment_applied": dc_applied,
        "trace": meta.get("steps", []) if include_trace else [],
        "synthetic_xg_status": synthetic_xg_status,
        "synthetic_xg_home": {"available": xg_h.get("xg_available"),
                              "n_matches": xg_h.get("n_matches"),
                              "xg_for_mean": xg_h.get("xg_for_mean"),
                              "source": xg_h.get("source")},
        "synthetic_xg_away": {"available": xg_a.get("xg_available"),
                              "n_matches": xg_a.get("n_matches"),
                              "xg_for_mean": xg_a.get("xg_for_mean"),
                              "source": xg_a.get("source")},
        "feature_cutoffs": {
            "team_stats": cutoff.isoformat(),
            "team_stats_variance": cutoff.isoformat(),
            "dc_ratings": "match_date_leak_free",
            "synthetic_xg": (cutoff.isoformat() if both_xg
                             else "GOALS_FALLBACK_SAFE_UNAVAILABLE"),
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
        "data_sources": _source_provenance,
    }
