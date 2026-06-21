"""
Candidate Calibration Diagnostic Report — Phase 25.

Replays ended NT matches using the frozen shadow_v2_pit_candidate_v1 contract,
computes calibration metrics (ECE, MCE, Brier, log-loss) for 1X2/U2.5/BTTS,
and produces a chronological split diagnostic.

Diagnostic-only: no calibration fitting, no artifact writing, no production activation.
Lambda: compute_production_compatible_lambda_pit (canonical PIT adapter).
"""
from __future__ import annotations

import argparse
import json
import logging
import math
from pathlib import Path

logger = logging.getLogger(__name__)

_MIN_SAMPLE = 100


def _poisson_pmf(k: int, lam: float) -> float:
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _u25_poisson(lh: float, la: float) -> float:
    t = float(lh) + float(la)
    return math.exp(-t) * (1 + t + t * t / 2)


def _btts_poisson(lh: float, la: float) -> float:
    return (1 - math.exp(-lh)) * (1 - math.exp(-la))


def _probs_poisson(lh: float, la: float, dim: int = 7) -> dict:
    ph = sum(_poisson_pmf(h, lh) * _poisson_pmf(a, la)
             for h in range(dim) for a in range(dim) if h > a)
    pd = sum(_poisson_pmf(i, lh) * _poisson_pmf(i, la) for i in range(dim))
    pa = sum(_poisson_pmf(h, lh) * _poisson_pmf(a, la)
             for h in range(dim) for a in range(dim) if a > h)
    return {"home": round(ph, 4), "draw": round(pd, 4), "away": round(pa, 4)}


def _chronological_split(rows: list[dict]) -> dict[str, list[dict]]:
    """Split rows chronologically; rows assumed sorted ascending by date."""
    n = len(rows)
    if n == 0:
        return {"all": [], "early_70_percent": [], "latest_30_percent": []}
    cut = max(1, int(n * 0.70))
    return {
        "all": rows,
        "early_70_percent": rows[:cut],
        "latest_30_percent": rows[cut:],
    }


def _calibration_for_rows(rows: list[dict], n_bins: int = 10) -> dict:
    from backend.core.prediction.calibration_diagnostic import (
        compute_binary_calibration_report,
        compute_multiclass_top_pick_calibration,
        calibration_verdict,
    )
    if not rows:
        return {"status": "INSUFFICIENT_SAMPLE", "sample_count": 0}

    probs_1x2 = [{"home": r["home"], "draw": r["draw"], "away": r["away"]} for r in rows]
    actual_1x2 = [r["actual_1x2"] for r in rows]

    top_pick = compute_multiclass_top_pick_calibration(probs_1x2, actual_1x2, n_bins=n_bins)

    home_ovr = compute_binary_calibration_report(
        [r["home"] for r in rows],
        [1 if r["actual_1x2"] == "H" else 0 for r in rows],
        n_bins=n_bins, label="home_ovr")
    draw_ovr = compute_binary_calibration_report(
        [r["draw"] for r in rows],
        [1 if r["actual_1x2"] == "D" else 0 for r in rows],
        n_bins=n_bins, label="draw_ovr")
    away_ovr = compute_binary_calibration_report(
        [r["away"] for r in rows],
        [1 if r["actual_1x2"] == "A" else 0 for r in rows],
        n_bins=n_bins, label="away_ovr")

    u25_rep = compute_binary_calibration_report(
        [r["under_2_5"] for r in rows],
        [1 if r["actual_total"] <= 2 else 0 for r in rows],
        n_bins=n_bins, label="under_2_5")
    o25_rep = compute_binary_calibration_report(
        [1 - r["under_2_5"] for r in rows],
        [1 if r["actual_total"] > 2 else 0 for r in rows],
        n_bins=n_bins, label="over_2_5")
    btts_yes = compute_binary_calibration_report(
        [r["btts_yes"] for r in rows],
        [1 if r["actual_btts"] else 0 for r in rows],
        n_bins=n_bins, label="btts_yes")
    btts_no = compute_binary_calibration_report(
        [1 - r["btts_yes"] for r in rows],
        [0 if r["actual_btts"] else 1 for r in rows],
        n_bins=n_bins, label="btts_no")

    ece_1x2 = top_pick.get("ece")
    ece_u25 = u25_rep.get("ece")
    ece_btts = btts_yes.get("ece")
    verdict = calibration_verdict(ece_1x2, ece_u25, ece_btts, len(rows), _MIN_SAMPLE)

    return {
        "sample_count": len(rows),
        "one_x_two_top_pick": top_pick,
        "one_x_two_one_vs_rest": {
            "home": home_ovr, "draw": draw_ovr, "away": away_ovr,
        },
        "under_2_5": u25_rep,
        "over_2_5": o25_rep,
        "btts_yes": btts_yes,
        "btts_no": btts_no,
        "calibration_verdict": verdict,
    }


def run(
    candidate_contract: str = "shadow_v2_pit_candidate_v1",
    competition_scope: str = "national_team",
    min_ended_matches: int = 100,
    n_bins: int = 10,
    output_json: str | None = None,
) -> dict:
    from backend.core.prediction.shadow_candidate_contract import (
        get_candidate_contract, validate_shadow_candidate_contract)

    contract = get_candidate_contract(candidate_contract)
    validation = validate_shadow_candidate_contract(contract)
    if not validation["valid"]:
        raise ValueError(f"Invalid contract {candidate_contract}: {validation['errors']}")
    if contract["bookmaker"] != "1xBet":
        raise ValueError(f"Only 1xBet, got {contract['bookmaker']!r}")

    from backend.models.database import SessionLocal
    from backend.tools.replay_pit_safe_model_core import (
        _ended_matches, _production_pit_lambda, _aware)

    db = SessionLocal()
    rows: list[dict] = []
    try:
        matches = _ended_matches(db, competition_scope,
                                 scan_limit=max(min_ended_matches * 2, min_ended_matches + 25))
        for m in sorted(matches, key=lambda x: x.match_date or ""):
            kickoff = _aware(m.match_date)
            if kickoff is None:
                continue
            pit = _production_pit_lambda(db, m.id, kickoff,
                                         use_pit_synthetic_xg=True, match=m)
            if not pit.get("available"):
                continue
            lh = float(pit["lambda_home"]); la = float(pit["lambda_away"])
            probs = _probs_poisson(lh, la)
            actual_1x2 = (
                "H" if int(m.home_score) > int(m.away_score) else
                ("D" if int(m.home_score) == int(m.away_score) else "A")
            )
            actual_total = int(m.home_score) + int(m.away_score)
            actual_btts = int(m.home_score) >= 1 and int(m.away_score) >= 1
            rows.append({
                "match_id": int(m.id),
                "match_date": str(m.match_date),
                "home": probs["home"], "draw": probs["draw"], "away": probs["away"],
                "under_2_5": round(_u25_poisson(lh, la), 4),
                "btts_yes": round(_btts_poisson(lh, la), 4),
                "actual_1x2": actual_1x2,
                "actual_total": actual_total,
                "actual_btts": actual_btts,
            })
            if len(rows) >= min_ended_matches:
                break
    finally:
        db.close()

    splits = _chronological_split(rows)
    calibration_by_split: dict[str, dict] = {}
    for split_name, split_rows in splits.items():
        calibration_by_split[split_name] = _calibration_for_rows(split_rows, n_bins=n_bins)

    all_cal = calibration_by_split.get("all", {})
    top_verdict = all_cal.get("calibration_verdict", {})

    out = {
        "tool": "report_candidate_calibration_diagnostic",
        "candidate_id": candidate_contract,
        "contract_valid": True,
        "configuration": {
            "probability_engine": contract["probability_engine"],
            "lambda_source": contract["lambda_source"],
            "uses_llm": contract["uses_llm"],
            "calibration": contract["calibration"],
            "production_allowed": contract["production_allowed"],
        },
        "sample_count": len(rows),
        "sample_status": "ADEQUATE" if len(rows) >= _MIN_SAMPLE else "INSUFFICIENT",
        "n_bins": n_bins,
        "calibration": {
            "all": all_cal,
        },
        "splits": calibration_by_split,
        "calibration_verdict": top_verdict,
        "calibration_diagnostic": {
            "status": top_verdict.get("status", "INSUFFICIENT_SAMPLE"),
            "ece_1x2_top_pick": (all_cal.get("one_x_two_top_pick") or {}).get("ece"),
            "ece_under_2_5": (all_cal.get("under_2_5") or {}).get("ece"),
            "ece_btts_yes": (all_cal.get("btts_yes") or {}).get("ece"),
            "production_calibration_allowed": False,
        },
        "used_for_final_prediction": False,
        "production_write": False,
        "llm_guardrail": {
            "uses_llm": False,
            "llm_call_count": 0,
            "status": "OK_NO_LLM",
        },
        "notes": [
            "Diagnostic only — no calibration transform applied.",
            "ECE <= 0.05: ACCEPTABLE, 0.05-0.08: WATCH, > 0.08: NEEDS_CALIBRATION.",
            "production_calibration_allowed always False — no forward sample yet.",
            "Lambda: compute_production_compatible_lambda_pit (canonical PIT adapter).",
        ],
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[calibration-diag] Written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*72}")
    print(f"Calibration Diagnostic — {out.get('candidate_id')} (n={out.get('sample_count')})")
    print(f"{'='*72}")
    cd = out.get("calibration_diagnostic", {})
    print(f"  status:          {cd.get('status')}")
    print(f"  ECE 1X2:         {cd.get('ece_1x2_top_pick')}")
    print(f"  ECE U2.5:        {cd.get('ece_under_2_5')}")
    print(f"  ECE BTTS:        {cd.get('ece_btts_yes')}")
    print(f"  prod_cal_allowed: {cd.get('production_calibration_allowed')}")
    v = out.get("calibration_verdict", {})
    print(f"  recommended:     {v.get('recommended_next_phase')}")
    sp = out.get("splits", {})
    for name in ("early_70_percent", "latest_30_percent"):
        s = sp.get(name, {})
        sv = (s.get("calibration_verdict") or {}).get("status", "?")
        print(f"  [{name}] status={sv}  n={s.get('sample_count')}")
    print('='*72 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Candidate Calibration Diagnostic (Phase 25)")
    ap.add_argument("--candidate-contract", default="shadow_v2_pit_candidate_v1")
    ap.add_argument("--competition-scope", default="national_team")
    ap.add_argument("--min-ended-matches", type=int, default=100)
    ap.add_argument("--bins", type=int, default=10)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(candidate_contract=args.candidate_contract,
              competition_scope=args.competition_scope,
              min_ended_matches=args.min_ended_matches,
              n_bins=args.bins,
              output_json=args.output_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
