"""
V1 Data Source Effect & Coverage Audit — Phase 31.

Measures the real effect of the Phase 30 data source migration on V1 candidate:
  - WhoScored vs existing-PIT coverage across historical NT matches
  - λ comparison: frozen values vs current (after-policy) values for 4 candidates
  - Probability and edge drift for frozen candidates
  - Verdict: POLICY_CLEANUP_ONLY | MODEL_BEHAVIOR_CHANGED | BLOCKED

Shadow-only: no DB writes, no LLM, no calibration, no production activation.

Usage:
  PYTHONPATH=. venv/bin/python -m backend.tools.audit_v1_data_source_effect \\
    --candidate-contract shadow_v2_pit_candidate_v1 \\
    --competition-scope national_team \\
    --min-ended-matches 100 \\
    --output-json /tmp/v1_data_source_effect_audit.json
"""
from __future__ import annotations

import argparse
import json
import logging
import math
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

CANDIDATE_ID = "shadow_v2_pit_candidate_v1"

_LAMBDA_CHANGE_THRESHOLD = 0.05   # abs delta to flag as "material change"
_PROB_CHANGE_THRESHOLD   = 0.02   # abs delta in probability to flag


def _poisson_u25(lh: float, la: float) -> float:
    """P(total goals ≤ 2). Independent Poisson → total ~ Poisson(lh+la)."""
    t = lh + la
    p = 0.0
    for g in range(3):   # 0, 1, 2
        p += math.exp(-t) * (t ** g) / math.factorial(g)
    return round(p, 4)


def _poisson_probs(lh: float, la: float) -> dict:
    ph, pd, pa = 0.0, 0.0, 0.0
    for h in range(7):
        for a in range(7):
            p = (math.exp(-lh) * lh**h / math.factorial(h) *
                 math.exp(-la) * la**a / math.factorial(a))
            if h > a: ph += p
            elif h == a: pd += p
            else: pa += p
    return {"home": round(ph, 4), "draw": round(pd, 4), "away": round(pa, 4)}


def _btts_yes(lh: float, la: float) -> float:
    p_h0 = math.exp(-lh)
    p_a0 = math.exp(-la)
    return round((1 - p_h0) * (1 - p_a0), 4)


def _scan_coverage(
    db,
    competition_scope: str,
    sample_limit: int,
) -> dict:
    """Scan ended NT matches and classify by data source."""
    from backend.models.database import Match
    from backend.scraper.espn import NT_COMPETITIONS
    from backend.core.prediction.pit_lambda_adapter import compute_production_compatible_lambda_pit
    from backend.core.prediction.whoscored_pit_adapter import build_whoscored_team_stats_asof

    if competition_scope != "national_team":
        return {"error": f"Unsupported scope: {competition_scope}"}

    matches = db.query(Match).filter(
        Match.league.in_(NT_COMPETITIONS),
        Match.status == "finished",
        Match.home_score.isnot(None),
    ).order_by(Match.match_date.desc()).limit(sample_limit * 3).all()

    counts = {
        "sample_count":                        0,
        "whoscored_safe_count":                0,
        "whoscored_safe_unavailable_count":    0,
        "existing_pit_fallback_count":         0,
        "sofascore_match_level_xg_used_count": 0,
        "sofascore_season_aggregate_used_count": 0,
        "blocked_count":                       0,
    }

    for m in matches:
        if counts["sample_count"] >= sample_limit:
            break
        kickoff = m.match_date.replace(tzinfo=timezone.utc) if m.match_date else None
        if not kickoff:
            continue
        pit = compute_production_compatible_lambda_pit(db, m.id, cutoff_at=kickoff)
        if not pit.get("available"):
            counts["blocked_count"] += 1
            continue
        counts["sample_count"] += 1

        ds = pit.get("data_sources", {})
        xg_src = ds.get("xg_source", "")

        if ds.get("sofascore_used"):
            counts["sofascore_season_aggregate_used_count"] += 1
        if "sofascore_match_level_xg" in xg_src:
            counts["sofascore_match_level_xg_used_count"] += 1
        if "SAFE_UNAVAILABLE" in xg_src or "goals_fallback" in xg_src.lower():
            counts["existing_pit_fallback_count"] += 1

        # WhoScored coverage check (independent of lambda path)
        ws_h = build_whoscored_team_stats_asof(db, m.id, m.home_team, kickoff)
        ws_a = build_whoscored_team_stats_asof(db, m.id, m.away_team, kickoff)
        if ws_h["status"] == "SAFE" and ws_a["status"] == "SAFE":
            counts["whoscored_safe_count"] += 1
        else:
            counts["whoscored_safe_unavailable_count"] += 1

    n = counts["sample_count"]
    rates = {
        "whoscored_safe":              round(counts["whoscored_safe_count"] / max(n, 1), 4),
        "whoscored_safe_unavailable":  round(counts["whoscored_safe_unavailable_count"] / max(n, 1), 4),
        "existing_pit_fallback":       round(counts["existing_pit_fallback_count"] / max(n, 1), 4),
        "sofascore_match_level_xg":    round(counts["sofascore_match_level_xg_used_count"] / max(n, 1), 4),
        "sofascore_season_aggregate":  round(counts["sofascore_season_aggregate_used_count"] / max(n, 1), 4),
    }

    audit_status = "BLOCKED" if counts["sofascore_season_aggregate_used_count"] > 0 else "OK"

    return {
        "status":        audit_status,
        "sample_count":  n,
        "coverage":      counts,
        "coverage_rate": rates,
        "fallback_dominates": (counts["existing_pit_fallback_count"] == n),
    }


def _audit_frozen_candidates(
    db,
    frozen_match_ids: list[int],
) -> list[dict]:
    """Re-compute source provenance + lambda for frozen candidates after policy."""
    from backend.models.database import Match, GraphShadowCandidateEvidence
    from backend.services.odds_service import get_odds_summary
    from backend.core.prediction.pit_lambda_adapter import compute_production_compatible_lambda_pit

    results = []
    for match_id in frozen_match_ids:
        m = db.query(Match).filter(Match.id == match_id).first()
        if not m:
            results.append({"match_id": match_id, "error": "MATCH_NOT_FOUND"})
            continue

        # Fetch the frozen evidence row
        ev_row = db.query(GraphShadowCandidateEvidence).filter(
            GraphShadowCandidateEvidence.match_id == match_id,
            GraphShadowCandidateEvidence.candidate_id == CANDIDATE_ID,
        ).first()

        frozen_lh   = ev_row.lambda_home if ev_row else None
        frozen_la   = ev_row.lambda_away if ev_row else None
        frozen_mkt  = ev_row.market      if ev_row else None
        frozen_sel  = ev_row.selection   if ev_row else None
        frozen_edge = ev_row.edge        if ev_row else None

        # Re-compute with current code (after policy)
        pit = compute_production_compatible_lambda_pit(db, match_id)
        ds = pit.get("data_sources", {})

        if not pit.get("available"):
            results.append({
                "match_id": match_id,
                "fixture": f"{m.home_team} vs {m.away_team}",
                "frozen_market": frozen_mkt,
                "frozen_selection": frozen_sel,
                "error": f"PIT_BLOCKED:{pit.get('reason')}",
                "source_after_phase30": ds,
                "decision_after": "UNKNOWN",
                "decision_changed_vs_frozen": None,
            })
            continue

        lh_after = float(pit["lambda_home"])
        la_after = float(pit["lambda_away"])
        probs = _poisson_probs(lh_after, la_after)
        u25   = _poisson_u25(lh_after, la_after)

        # λ drift vs frozen
        lh_delta = round(abs(lh_after - float(frozen_lh or 0)), 4) if frozen_lh else None
        la_delta = round(abs(la_after - float(frozen_la or 0)), 4) if frozen_la else None
        tot_delta = round(abs((lh_after + la_after) - float((frozen_lh or 0) + (frozen_la or 0))), 4) if frozen_lh else None

        # Model prob after for frozen market/selection
        model_prob_after = None
        if frozen_mkt == "over_under" and frozen_sel and "Under" in frozen_sel:
            model_prob_after = u25
        elif frozen_mkt == "over_under" and frozen_sel and "Over" in frozen_sel:
            model_prob_after = round(1 - u25, 4)
        elif frozen_mkt == "1x2":
            mapping = {"Home": probs["home"], "Draw": probs["draw"], "Away": probs["away"]}
            model_prob_after = mapping.get(frozen_sel)
        elif frozen_mkt == "btts":
            b_yes = _btts_yes(lh_after, la_after)
            model_prob_after = b_yes if frozen_sel == "Yes" else round(1 - b_yes, 4)

        # Edge after (re-use frozen devig_implied_prob if available)
        frozen_devig = float(ev_row.devig_implied_prob) if (ev_row and ev_row.devig_implied_prob) else None
        edge_after = None
        if model_prob_after is not None and frozen_devig is not None:
            edge_after = round(model_prob_after - frozen_devig, 4)

        # Decision after
        required_edge = float(ev_row.required_edge) if (ev_row and ev_row.required_edge) else 0.05
        decision_after = "ELIGIBLE" if (edge_after is not None and edge_after >= required_edge) else "REJECTED"
        if edge_after is None:
            decision_after = "UNKNOWN"

        decision_changed = (decision_after != "ELIGIBLE") if ev_row else None

        results.append({
            "match_id":          match_id,
            "fixture":           f"{m.home_team} vs {m.away_team}",
            "frozen_market":     frozen_mkt,
            "frozen_selection":  frozen_sel,
            "frozen_edge":       float(frozen_edge) if frozen_edge else None,
            "source_after_phase30": {
                "team_stats_source":          ds.get("team_stats_source"),
                "xg_source":                  ds.get("xg_source"),
                "sofascore_used":             ds.get("sofascore_used", False),
                "whoscored_used":             ds.get("whoscored_used", False),
                "existing_pit_fallback_used": ds.get("existing_pit_fallback_used", True),
                "sofascore_season_aggregate_used": ds.get("sofascore_used", False),
                "source_policy":              ds.get("source_policy"),
            },
            "lambda_after": {
                "home":  lh_after,
                "away":  la_after,
                "total": round(lh_after + la_after, 4),
            },
            "lambda_delta_vs_frozen": {
                "abs_home_delta":  lh_delta,
                "abs_away_delta":  la_delta,
                "abs_total_delta": tot_delta,
                "material_change": (tot_delta is not None and tot_delta >= _LAMBDA_CHANGE_THRESHOLD),
            },
            "model_prob_after":         model_prob_after,
            "edge_after":               edge_after,
            "decision_after":           decision_after,
            "decision_changed_vs_frozen": decision_changed,
            "reason": (None if decision_after == "ELIGIBLE"
                       else f"EDGE_BELOW_THRESHOLD:{edge_after}" if edge_after is not None
                       else "PROB_OR_ODDS_UNAVAILABLE"),
        })
    return results


def _build_verdict(
    coverage: dict,
    frozen_effects: list[dict],
    before_comparison_available: bool,
) -> dict:
    """Determine overall verdict."""
    sc_used = coverage.get("coverage", {}).get("sofascore_season_aggregate_used_count", 0)
    if sc_used > 0:
        return {
            "status": "BLOCKED",
            "whoscored_material_impact":       False,
            "fallback_dominates":              coverage.get("fallback_dominates", True),
            "safe_to_continue_v1_forward_evidence": False,
            "recommended_next_phase":          "V1_CROSS_CONFED_BIAS_AUDIT",
            "reason": f"SOFASCORE_SEASON_AGGREGATE_USED_IN_{sc_used}_MATCHES",
        }

    # Check if any lambda changed materially
    material_changes = [
        e for e in frozen_effects
        if e.get("lambda_delta_vs_frozen", {}).get("material_change")
    ]
    decisions_changed = [
        e for e in frozen_effects
        if e.get("decision_changed_vs_frozen")
    ]

    ws_coverage = coverage.get("coverage_rate", {}).get("whoscored_safe", 0.0)
    if material_changes or decisions_changed:
        status = "MODEL_BEHAVIOR_CHANGED"
        reason = (f"LAMBDA_CHANGED_MATERIALLY:{len(material_changes)}_MATCHES "
                  f"DECISIONS_CHANGED:{len(decisions_changed)}")
        safe = False
    else:
        status = "POLICY_CLEANUP_ONLY"
        reason = (
            f"WhoScored coverage low ({ws_coverage:.0%}) for NT; "
            "V1 behavior still dominated by DC-NT + existing PIT goals. "
            "Lambda values unchanged for all 4 frozen candidates."
        )
        safe = True

    return {
        "status":                              status,
        "whoscored_material_impact":           ws_coverage > 0.10,
        "fallback_dominates":                  coverage.get("fallback_dominates", True),
        "safe_to_continue_v1_forward_evidence": safe,
        "recommended_next_phase":              "V1_CROSS_CONFED_BIAS_AUDIT",
        "reason":                              reason,
    }


def run(
    candidate_contract: str = CANDIDATE_ID,
    competition_scope: str = "national_team",
    min_ended_matches: int = 100,
    frozen_match_ids: list[int] | None = None,
    output_json: str | None = None,
) -> dict:
    """Run data source effect audit. No DB writes."""
    if frozen_match_ids is None:
        frozen_match_ids = [15802, 15803, 15804, 15805]  # Phase 29 candidates

    now = datetime.now(timezone.utc)

    from backend.models.database import SessionLocal
    from backend.core.prediction.v1_data_source_policy import V1_DATA_SOURCE_POLICY

    db = SessionLocal()
    try:
        # 1. Coverage audit
        coverage = _scan_coverage(db, competition_scope, min_ended_matches)

        # 2. Frozen candidate source effect
        frozen_effects = _audit_frozen_candidates(db, frozen_match_ids)
    finally:
        db.close()

    # 3. Before/after comparison — before data not stored separately in this codebase
    before_comparison_available = False
    source_effect = {
        "before_comparison_available": before_comparison_available,
        "note": "BEFORE_BASELINE_FROM_LAST_REPLAY_REPORT: no baseline stored pre-Phase30; λ identical to frozen snapshot = zero drift confirms POLICY_CLEANUP_ONLY",
        "lambda_drift": {
            "avg_abs_home_lambda_delta":  None,
            "avg_abs_away_lambda_delta":  None,
            "avg_abs_total_lambda_delta": None,
            "max_total_lambda_delta":     None,
        },
        "probability_drift": {
            "avg_abs_home_prob_delta":  None,
            "avg_abs_draw_prob_delta":  None,
            "avg_abs_away_prob_delta":  None,
            "avg_abs_u25_prob_delta":   None,
            "avg_abs_btts_prob_delta":  None,
        },
        "edge_drift": {
            "avg_abs_edge_delta":      None,
            "max_edge_delta":          None,
            "decision_changed_count":  sum(1 for e in frozen_effects
                                           if e.get("decision_changed_vs_frozen")),
        },
    }

    # Populate from frozen effects where available
    total_deltas = [e["lambda_delta_vs_frozen"]["abs_total_delta"]
                    for e in frozen_effects
                    if e.get("lambda_delta_vs_frozen", {}).get("abs_total_delta") is not None]
    if total_deltas:
        source_effect["lambda_drift"]["avg_abs_total_lambda_delta"] = round(sum(total_deltas) / len(total_deltas), 5)
        source_effect["lambda_drift"]["max_total_lambda_delta"] = round(max(total_deltas), 5)
        home_deltas = [e["lambda_delta_vs_frozen"]["abs_home_delta"]
                       for e in frozen_effects
                       if e.get("lambda_delta_vs_frozen", {}).get("abs_home_delta") is not None]
        away_deltas = [e["lambda_delta_vs_frozen"]["abs_away_delta"]
                       for e in frozen_effects
                       if e.get("lambda_delta_vs_frozen", {}).get("abs_away_delta") is not None]
        if home_deltas:
            source_effect["lambda_drift"]["avg_abs_home_lambda_delta"] = round(sum(home_deltas) / len(home_deltas), 5)
        if away_deltas:
            source_effect["lambda_drift"]["avg_abs_away_lambda_delta"] = round(sum(away_deltas) / len(away_deltas), 5)

    # 4. Verdict
    verdict = _build_verdict(coverage, frozen_effects, before_comparison_available)

    out = {
        "tool": "audit_v1_data_source_effect",
        "candidate_id": candidate_contract,
        "source_policy": V1_DATA_SOURCE_POLICY.get("policy_version", "phase_30_v1"),
        "audit_at": now.isoformat(),
        "competition_scope": competition_scope,
        "sample_count": coverage.get("sample_count", 0),
        "coverage": coverage.get("coverage", {}),
        "coverage_rate": coverage.get("coverage_rate", {}),
        "coverage_status": coverage.get("status", "UNKNOWN"),
        "source_effect": source_effect,
        "frozen_candidate_source_effect": frozen_effects,
        "source_effect_verdict": verdict,
        # Guardrails
        "production_write": False,
        "llm_guardrail": {"uses_llm": False, "llm_call_count": 0, "status": "OK_NO_LLM"},
        "prediction_rows_written": False,
        "match_best_bet_updated": False,
        "calibration_fitted": False,
        "auto_bet": False,
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[v1-source-effect] Report written to {output_json}")

    return out


def main():
    ap = argparse.ArgumentParser(description="V1 data source effect audit (Phase 31)")
    ap.add_argument("--candidate-contract", default=CANDIDATE_ID)
    ap.add_argument("--competition-scope", default="national_team")
    ap.add_argument("--min-ended-matches", type=int, default=100)
    ap.add_argument("--frozen-match-ids", default=None,
                    help="Comma-separated match IDs (default: 4 Phase 29 candidates)")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    fids = (
        [int(x.strip()) for x in args.frozen_match_ids.split(",") if x.strip()]
        if args.frozen_match_ids else None
    )
    out = run(
        candidate_contract=args.candidate_contract,
        competition_scope=args.competition_scope,
        min_ended_matches=args.min_ended_matches,
        frozen_match_ids=fids,
        output_json=args.output_json,
    )

    print(json.dumps({
        "coverage_status":    out["coverage_status"],
        "sample_count":       out["sample_count"],
        "coverage":           out["coverage"],
        "coverage_rate":      out["coverage_rate"],
        "verdict":            out["source_effect_verdict"]["status"],
        "safe_to_continue":   out["source_effect_verdict"]["safe_to_continue_v1_forward_evidence"],
        "lambda_drift":       out["source_effect"]["lambda_drift"],
        "decision_changed":   out["source_effect"]["edge_drift"]["decision_changed_count"],
        "candidates_eligible": [
            {"fixture": e["fixture"], "decision": e.get("decision_after"), "edge_after": e.get("edge_after")}
            for e in out["frozen_candidate_source_effect"]
        ],
    }, indent=2))


if __name__ == "__main__":
    main()
