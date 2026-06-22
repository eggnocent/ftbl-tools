"""
Shadow Candidate v1 Report — Phase 24.

Runs historical replay for the frozen shadow_v2_pit_candidate_v1 contract and
produces a consolidated report: contract validation + replay metrics + readiness.
No DB writes. No LLM. No calibration. 1xBet only.

Lambda: compute_production_compatible_lambda_pit (canonical PIT adapter, Phase 21).
All λ computation delegates to replay_pit_safe_model_core._production_pit_lambda.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
from pathlib import Path

logger = logging.getLogger(__name__)

def _build_forward_sample_blocker() -> str:
    """Phase 32 reconciliation: blocker name reflects actual evidence count."""
    try:
        from backend.models.database import SessionLocal, GraphShadowCandidateEvidence
        db = SessionLocal()
        try:
            n = db.query(GraphShadowCandidateEvidence).filter(
                GraphShadowCandidateEvidence.candidate_id == "shadow_v2_pit_candidate_v1"
            ).count()
        finally:
            db.close()
    except Exception:
        n = 0
    if n == 0:
        return "NO_FORWARD_SAMPLE"
    if n < 20:
        return "FORWARD_SAMPLE_MIN_20_NOT_MET"
    return "FORWARD_SAMPLE_MIN_100_NOT_MET"


_READINESS_BLOCKERS = [
    _build_forward_sample_blocker(),
    "CALIBRATION_NOT_VALIDATED",
    "PRODUCTION_LLM_PATH_NOT_REPLACED",
    "CANARY_ROLLBACK_NOT_CONFIGURED",
]


def _poisson_u25(lh: float, la: float) -> float:
    t = float(lh) + float(la)
    return math.exp(-t) * (1 + t + t * t / 2)


def _brier(prob: float, outcome: int) -> float:
    return (prob - outcome) ** 2


def _log_score(prob: float) -> float:
    return math.log(max(prob, 1e-9))


def _aggregate(rows: list[dict]) -> dict:
    if not rows:
        return {k: None for k in (
            "sample_count", "brier_1x2", "logloss_1x2", "top_pick_accuracy",
            "brier_under_2_5", "logloss_under_2_5", "total_goals_mae", "total_goals_rmse")}
    n = len(rows)
    avg = lambda xs: round(sum(xs) / len(xs), 6) if xs else None  # noqa
    br_1x2 = avg([r["brier_1x2"] for r in rows])
    ll_1x2 = avg([-_log_score({"H": r["home"], "D": r["draw"], "A": r["away"]}.get(r["actual_1x2"], 1e-9))
                   for r in rows])
    top_acc = round(sum(1 for r in rows
                        if max(r["home"], r["draw"], r["away"]) ==
                        {"H": r["home"], "D": r["draw"], "A": r["away"]}[r["actual_1x2"]]) / n, 4)
    br_u25 = avg([r["brier_u25"] for r in rows])
    ll_u25 = avg([-_log_score(r["under_2_5"] if r["actual_total"] <= 2
                               else (1 - r["under_2_5"])) for r in rows])
    g_mae = avg([abs(r["lambda_home"] + r["lambda_away"] - r["actual_total"]) for r in rows])
    g_rmse = round(math.sqrt(sum((r["lambda_home"] + r["lambda_away"] - r["actual_total"]) ** 2
                                  for r in rows) / n), 6)
    return {
        "sample_count": n,
        "brier_1x2": br_1x2,
        "logloss_1x2": ll_1x2,
        "top_pick_accuracy": top_acc,
        "brier_under_2_5": br_u25,
        "logloss_under_2_5": ll_u25,
        "total_goals_mae": g_mae,
        "total_goals_rmse": g_rmse,
    }


def _poisson_pmf(k: int, lam: float) -> float:
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _probs_from_poisson(lh: float, la: float, dim: int = 7) -> dict:
    ph = sum(_poisson_pmf(h, lh) * _poisson_pmf(a, la)
             for h in range(dim) for a in range(dim) if h > a)
    pd = sum(_poisson_pmf(i, lh) * _poisson_pmf(i, la) for i in range(dim))
    pa = sum(_poisson_pmf(h, lh) * _poisson_pmf(a, la)
             for h in range(dim) for a in range(dim) if a > h)
    return {"home": round(ph, 4), "draw": round(pd, 4), "away": round(pa, 4)}


def run(candidate_contract: str = "shadow_v2_pit_candidate_v1",
        competition_scope: str = "national_team",
        min_ended_matches: int = 100,
        output_json: str | None = None) -> dict:

    from backend.core.prediction.shadow_candidate_contract import (
        get_candidate_contract, validate_shadow_candidate_contract)

    # Load + validate contract
    contract = get_candidate_contract(candidate_contract)
    validation = validate_shadow_candidate_contract(contract)
    if not validation["valid"]:
        result = {
            "candidate_id": candidate_contract,
            "contract_valid": False,
            "contract_errors": validation["errors"],
            "contract_warnings": validation["warnings"],
            "configuration": contract,
            "historical_replay": None,
            "readiness": {
                "production_candidate": False,
                "blockers": ["CONTRACT_VALIDATION_FAILED"] + _READINESS_BLOCKERS,
            },
            "used_for_final_prediction": False,
            "production_write": False,
        }
        if output_json:
            Path(output_json).write_text(json.dumps(result, indent=2, default=str))
        return result

    if contract["bookmaker"] != "1xBet":
        raise ValueError(f"Only 1xBet supported, got {contract['bookmaker']!r}")

    # Run historical replay using the contract's settings
    from backend.models.database import SessionLocal
    from backend.tools.replay_pit_safe_model_core import (
        _ended_matches, _production_pit_lambda, _aware)

    db = SessionLocal()
    rows: list[dict] = []
    try:
        matches = _ended_matches(db, competition_scope,
                                 scan_limit=max(min_ended_matches * 2, min_ended_matches + 25))
        for m in matches:
            kickoff = _aware(m.match_date)
            if kickoff is None:
                continue
            pit = _production_pit_lambda(db, m.id, kickoff,
                                         use_pit_synthetic_xg=True, match=m)
            if not pit.get("available"):
                continue
            lh = float(pit["lambda_home"]); la = float(pit["lambda_away"])
            probs = _probs_from_poisson(lh, la)
            actual_1x2 = "H" if int(m.home_score) > int(m.away_score) else (
                "D" if int(m.home_score) == int(m.away_score) else "A")
            actual_total = int(m.home_score) + int(m.away_score)
            u25 = _poisson_u25(lh, la)
            rows.append({
                "match_id": int(m.id),
                "lambda_home": lh, "lambda_away": la,
                "home": probs["home"], "draw": probs["draw"], "away": probs["away"],
                "under_2_5": round(u25, 4),
                "actual_1x2": actual_1x2,
                "actual_total": actual_total,
                "brier_1x2": _brier(
                    {"H": probs["home"], "D": probs["draw"], "A": probs["away"]}.get(actual_1x2, 0),
                    1),
                "brier_u25": _brier(u25, 1 if actual_total <= 2 else 0),
            })
            if len(rows) >= min_ended_matches:
                break
    finally:
        db.close()

    replay_metrics = _aggregate(rows)

    out = {
        "candidate_id": candidate_contract,
        "contract_valid": True,
        "contract_errors": [],
        "contract_warnings": validation["warnings"],
        "configuration": contract,
        "historical_replay": replay_metrics,
        "readiness": {
            "production_candidate": False,
            "blockers": list(_READINESS_BLOCKERS),
            "notes": [
                "Historical replay validated on ended NT matches.",
                "Production requires forward sample + calibration + canary.",
                "poisson_independent selected per Phase 23 engine ablation.",
            ],
        },
        "calibration_diagnostic": {
            "status": "NOT_RUN",
            "ece_1x2_top_pick": None,
            "ece_under_2_5": None,
            "ece_btts_yes": None,
            "production_calibration_allowed": False,
            "note": "Run report_candidate_calibration_diagnostic for full diagnostics.",
        },
        "calibration_experiment": {
            "available": True,
            "status": "INSUFFICIENT_VALIDATION_SAMPLE",
            "production_calibration_allowed": False,
            "artifact_written": False,
            "recommended_next_phase": "FORWARD_SAMPLE_COLLECTION_OR_CLV_TRACKING",
            "note": "Run run_candidate_calibration_experiment for offline experiment.",
        },
        "forward_evidence": {
            "sample_count": 0,
            "clv_sample_count": 0,
            "settled_sample_count": 0,
            "eligible_for_monitoring": False,
            "eligible_for_calibration": False,
            "production_forward_evidence_allowed": False,
            "note": "Run report_shadow_candidate_forward_evidence for live stats.",
        },
        # Phase 36 — watch-only sample collection tracking
        "watch_only_collection": {
            "forward_sample_count": 0,
            "watch_only_count": 0,
            "target_min_monitoring_sample": 20,
            "target_min_calibration_sample": 100,
            "ready_for_sample_review": False,
            "ready_for_calibration": False,
            "note": "Accumulate ≥20 WATCH_ONLY forward samples before phase 37 review.",
        },
        "market_shape_tags": {
            "dog_ml_market_shape_risk_count": 0,
            "favorite_fade_signal_count":     0,
            "under_blowout_risk_count":       0,
            "high_edge_anomaly_count":        0,
            "note": "Live counts via report_shadow_candidate_forward_evidence.",
        },
        "clv_quality": {
            "clv_informative_count":                   0,
            "clv_uninformative_single_snapshot_count": 0,
            "clv_missing_count":                       0,
            "note": (
                "SINGLE_BOOK (1xBet only): CLV_UNINFORMATIVE_SINGLE_SNAPSHOT is expected "
                "when only one pre-kickoff snapshot was captured — not an error."
            ),
        },
        # Phase 34 — model scope provenance
        "scope_provenance": {
            "model_scope":         "national_team",
            "model_family":        "national_team_v1",
            "scope_router_reason": "NT_COMPETITION_SCOPE_TOOL",
            "nt_guards_applicable":     True,
            "league_guards_applicable": False,
        },
        # Phase 30/31 — data source policy status
        "data_source_effect": {
            "source_policy":               contract.get("data_source_policy", "v1_whoscored_existing_pit_only"),
            "whoscored_safe_coverage":     0.0,   # measured in Phase 31 audit
            "existing_pit_fallback_rate":  1.0,   # 100% for NT (WhoScored SAFE_UNAVAILABLE)
            "sofascore_season_aggregate_used": False,
            "sofascore_match_level_xg_used": False,
            "source_effect_status":        "POLICY_CLEANUP_ONLY",
            "note": "Run audit_v1_data_source_effect for live coverage stats.",
        },
        "used_for_final_prediction": False,
        "production_write": False,
        "llm_guardrail": {
            "uses_llm": False,
            "llm_call_count": 0,
            "status": "OK_NO_LLM",
        },
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[shadow-candidate-v1] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*72}")
    print(f"Shadow Candidate Report — {out.get('candidate_id')}")
    print(f"{'='*72}")
    print(f"  contract_valid: {out['contract_valid']}")
    if out.get("contract_errors"):
        for e in out["contract_errors"]:
            print(f"  ERROR: {e}")
    cfg = out.get("configuration", {})
    print(f"  lambda_source: {cfg.get('lambda_source')}")
    print(f"  probability_engine: {cfg.get('probability_engine')}")
    print(f"  uses_llm: {cfg.get('uses_llm')}  calibration: {cfg.get('calibration')}")
    print(f"  production_allowed: {cfg.get('production_allowed')}")
    hr = out.get("historical_replay") or {}
    print(f"\n  Historical Replay (n={hr.get('sample_count')}):")
    print(f"    logloss_1x2={hr.get('logloss_1x2')}  brier_1x2={hr.get('brier_1x2')}")
    print(f"    top_pick_acc={hr.get('top_pick_accuracy')}")
    print(f"    brier_u25={hr.get('brier_under_2_5')}  logloss_u25={hr.get('logloss_under_2_5')}")
    print(f"    goals_mae={hr.get('total_goals_mae')}")
    rd = out.get("readiness", {})
    print(f"\n  Readiness:")
    print(f"    production_candidate: {rd.get('production_candidate')}")
    for b in rd.get("blockers", []):
        print(f"    BLOCKER: {b}")
    print('='*72 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Shadow Candidate v1 Report (Phase 24)")
    ap.add_argument("--candidate-contract", default="shadow_v2_pit_candidate_v1")
    ap.add_argument("--competition-scope", default="national_team")
    ap.add_argument("--min-ended-matches", type=int, default=100)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(candidate_contract=args.candidate_contract,
              competition_scope=args.competition_scope,
              min_ended_matches=args.min_ended_matches,
              output_json=args.output_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
