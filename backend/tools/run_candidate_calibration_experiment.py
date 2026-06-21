"""
Offline Calibration Experiment Tool — Phase 26.

Runs calibration experiment for shadow_v2_pit_candidate_v1:
  - Replays ended NT matches (poisson_independent engine).
  - Chronological split: train = earliest 70%, validation = latest 30%.
  - Fits calibrators on train only.
  - Evaluates raw vs calibrated on validation.

Guardrails (hard):
  - No artifact saved.
  - No LLM call.
  - No DB writes.
  - No production activation.
  - production_calibration_allowed = False always.
  - calibration_artifact_written = False always.

Usage:
  PYTHONPATH=. venv/bin/python -m backend.tools.run_candidate_calibration_experiment \\
    --candidate-contract shadow_v2_pit_candidate_v1 \\
    --competition-scope national_team \\
    --min-ended-matches 100 \\
    --train-ratio 0.70 \\
    --bins 10 \\
    --output-json /tmp/shadow_candidate_v1_calibration_experiment.json

Lambda: compute_production_compatible_lambda_pit (canonical PIT adapter, Phase 21).
"""
from __future__ import annotations

import argparse
import json
import logging
import math
from pathlib import Path

logger = logging.getLogger(__name__)

_CANDIDATE_ID = "shadow_v2_pit_candidate_v1"


# ── Poisson helpers ───────────────────────────────────────────────────────────

def _poisson_pmf(k: int, lam: float) -> float:
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _probs_from_poisson(lh: float, la: float, dim: int = 7) -> dict:
    ph = sum(_poisson_pmf(h, lh) * _poisson_pmf(a, la)
             for h in range(dim) for a in range(dim) if h > a)
    pd = sum(_poisson_pmf(i, lh) * _poisson_pmf(i, la) for i in range(dim))
    pa = sum(_poisson_pmf(h, lh) * _poisson_pmf(a, la)
             for h in range(dim) for a in range(dim) if a > h)
    return {"home": round(ph, 4), "draw": round(pd, 4), "away": round(pa, 4)}


def _poisson_u25(lh: float, la: float) -> float:
    t = lh + la
    return math.exp(-t) * (1 + t + t * t / 2)


def _poisson_btts_yes(lh: float, la: float) -> float:
    return (1.0 - math.exp(-lh)) * (1.0 - math.exp(-la))


# ── Chronological split ───────────────────────────────────────────────────────

def _chronological_split(rows: list[dict], train_ratio: float = 0.70) -> dict:
    """Sort by match_date, split into train (earliest) and validation (latest)."""
    sorted_rows = sorted(rows, key=lambda r: r.get("match_date", ""))
    n = len(sorted_rows)
    cut = max(1, int(n * train_ratio))
    return {
        "all": sorted_rows,
        "train": sorted_rows[:cut],
        "validation": sorted_rows[cut:],
    }


# ── Replay ────────────────────────────────────────────────────────────────────

def _replay_matches(
    db,
    competition_scope: str,
    min_ended_matches: int,
) -> list[dict]:
    """Replay ended NT matches using canonical PIT lambda (poisson_independent)."""
    from backend.tools.replay_pit_safe_model_core import (
        _ended_matches, _production_pit_lambda, _aware)

    matches = _ended_matches(
        db, competition_scope,
        scan_limit=max(min_ended_matches * 2, min_ended_matches + 25))

    rows: list[dict] = []
    for m in matches:
        kickoff = _aware(m.match_date)
        if kickoff is None:
            continue
        try:
            hs = int(m.home_score)
            as_ = int(m.away_score)
        except (TypeError, ValueError):
            continue

        pit = _production_pit_lambda(db, m.id, kickoff,
                                      use_pit_synthetic_xg=True, match=m)
        if not pit.get("available"):
            continue

        lh = float(pit["lambda_home"])
        la = float(pit["lambda_away"])

        probs_1x2 = _probs_from_poisson(lh, la)
        actual_1x2 = "H" if hs > as_ else ("D" if hs == as_ else "A")
        actual_total = hs + as_
        actual_btts = 1 if hs >= 1 and as_ >= 1 else 0

        rows.append({
            "match_id": int(m.id),
            "match_date": kickoff.isoformat(),
            "lambda_home": lh,
            "lambda_away": la,
            "probs_1x2": probs_1x2,
            "under_2_5": round(_poisson_u25(lh, la), 4),
            "btts_yes": round(_poisson_btts_yes(lh, la), 4),
            "actual_1x2": actual_1x2,
            "actual_u25": 1 if actual_total <= 2 else 0,
            "actual_btts": actual_btts,
        })
        if len(rows) >= min_ended_matches:
            break

    return rows


# ── Experiment runner ─────────────────────────────────────────────────────────

def run(
    candidate_contract: str = _CANDIDATE_ID,
    competition_scope: str = "national_team",
    min_ended_matches: int = 100,
    train_ratio: float = 0.70,
    n_bins: int = 10,
    output_json: str | None = None,
) -> dict:
    """Run offline calibration experiment. No artifact saved. No DB writes."""
    from backend.core.prediction.shadow_candidate_contract import (
        get_candidate_contract, validate_shadow_candidate_contract)
    from backend.core.prediction.calibration_experiment import (
        IdentityBaseline, TemperatureScaling1x2,
        BinaryLogitCalibration, HistogramBinningBinary,
        evaluate_binary_dimension, evaluate_1x2_dimension,
        experiment_verdict,
    )

    # 1. Load + validate contract
    contract = get_candidate_contract(candidate_contract)
    validation = validate_shadow_candidate_contract(contract)

    if contract.get("bookmaker") != "1xBet":
        raise ValueError(f"Only 1xBet supported; got {contract.get('bookmaker')!r}")

    # 2. Replay
    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        rows = _replay_matches(db, competition_scope, min_ended_matches)
    finally:
        db.close()

    # 3. Chronological split (compute_production_compatible_lambda_pit used above)
    splits = _chronological_split(rows, train_ratio=train_ratio)
    train = splits["train"]
    val = splits["validation"]
    val_n = len(val)

    logger.info(f"[calib-exp] n_all={len(rows)} train={len(train)} val={val_n}")

    # 4. Extract per-dimension arrays
    # 1X2
    tr_probs_1x2 = [r["probs_1x2"] for r in train]
    tr_act_1x2 = [r["actual_1x2"] for r in train]
    vl_probs_1x2 = [r["probs_1x2"] for r in val]
    vl_act_1x2 = [r["actual_1x2"] for r in val]

    # U2.5
    tr_u25 = [r["under_2_5"] for r in train]
    tr_out_u25 = [r["actual_u25"] for r in train]
    vl_u25 = [r["under_2_5"] for r in val]
    vl_out_u25 = [r["actual_u25"] for r in val]

    # BTTS Yes
    tr_btts = [r["btts_yes"] for r in train]
    tr_out_btts = [r["actual_btts"] for r in train]
    vl_btts = [r["btts_yes"] for r in val]
    vl_out_btts = [r["actual_btts"] for r in val]

    # 5. Fit + evaluate all dimensions
    dim_1x2 = evaluate_1x2_dimension(
        calibrator=TemperatureScaling1x2(),
        train_probs=tr_probs_1x2, train_actuals=tr_act_1x2,
        val_probs=vl_probs_1x2, val_actuals=vl_act_1x2,
        n_bins=n_bins,
    )

    dim_u25_logit = evaluate_binary_dimension(
        label="under_2_5",
        calibrator=BinaryLogitCalibration(),
        train_probs=tr_u25, train_outcomes=tr_out_u25,
        val_probs=vl_u25, val_outcomes=vl_out_u25,
        n_bins=n_bins,
    )
    dim_u25_hist = evaluate_binary_dimension(
        label="under_2_5_hist",
        calibrator=HistogramBinningBinary(n_bins=n_bins),
        train_probs=tr_u25, train_outcomes=tr_out_u25,
        val_probs=vl_u25, val_outcomes=vl_out_u25,
        n_bins=n_bins,
    )
    dim_u25_identity = evaluate_binary_dimension(
        label="under_2_5_identity",
        calibrator=IdentityBaseline(),
        train_probs=tr_u25, train_outcomes=tr_out_u25,
        val_probs=vl_u25, val_outcomes=vl_out_u25,
        n_bins=n_bins,
    )

    dim_btts_logit = evaluate_binary_dimension(
        label="btts_yes",
        calibrator=BinaryLogitCalibration(),
        train_probs=tr_btts, train_outcomes=tr_out_btts,
        val_probs=vl_btts, val_outcomes=vl_out_btts,
        n_bins=n_bins,
    )
    dim_btts_identity = evaluate_binary_dimension(
        label="btts_yes_identity",
        calibrator=IdentityBaseline(),
        train_probs=tr_btts, train_outcomes=tr_out_btts,
        val_probs=vl_btts, val_outcomes=vl_out_btts,
        n_bins=n_bins,
    )

    all_dims = [dim_1x2, dim_u25_logit, dim_u25_hist,
                dim_u25_identity, dim_btts_logit, dim_btts_identity]

    # 6. Verdict
    verdict = experiment_verdict(all_dims, val_n)

    out = {
        "tool": "run_candidate_calibration_experiment",
        "candidate_id": candidate_contract,
        "contract_valid": validation["valid"],
        "contract_errors": validation["errors"],
        "bookmaker": contract.get("bookmaker"),
        "configuration": {
            "probability_engine": contract.get("probability_engine"),
            "lambda_source": contract.get("lambda_source"),
            "uses_llm": contract.get("uses_llm"),
            "calibration": contract.get("calibration"),
            "production_allowed": contract.get("production_allowed"),
        },
        "sample_counts": {
            "all": len(rows),
            "train": len(train),
            "validation": val_n,
            "train_ratio_requested": train_ratio,
            "train_ratio_actual": round(len(train) / max(len(rows), 1), 3),
        },
        "dimensions": all_dims,
        "calibration_experiment_verdict": verdict,
        "llm_guardrail": {
            "uses_llm": False,
            "llm_call_count": 0,
            "status": "OK_NO_LLM",
        },
        "production_calibration_allowed": False,
        "calibration_artifact_written": False,
        "used_for_final_prediction": False,
        "production_write": False,
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[calib-exp] Report written to {output_json}")

    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*72}")
    print(f"Offline Calibration Experiment — {out.get('candidate_id')}")
    print(f"{'='*72}")
    sc = out.get("sample_counts", {})
    print(f"  n_all={sc.get('all')} train={sc.get('train')} val={sc.get('validation')}")
    print()
    for d in out.get("dimensions", []):
        cal_v = d.get("calibrated_validation", {})
        raw_v = d.get("raw_validation", {})
        delta = d.get("delta", {})
        reason = d.get("reason", "?")
        dim = d.get("dimension", "?")
        cal_name = d.get("calibrator", "?")
        raw_ece = raw_v.get("ece") or raw_v.get("ece_top_pick")
        cal_ece = cal_v.get("ece") or cal_v.get("ece_top_pick")
        d_ece = delta.get("ece") or delta.get("ece_top_pick")
        raw_ll = raw_v.get("logloss")
        cal_ll = cal_v.get("logloss")
        print(f"  [{dim}] {cal_name}")
        print(f"    ECE  raw={raw_ece}  cal={cal_ece}  Δ={d_ece}")
        print(f"    LL   raw={raw_ll}  cal={cal_ll}  reason={reason}")
    print()
    v = out.get("calibration_experiment_verdict", {})
    print(f"  Verdict: {v.get('status')}")
    print(f"  recommended_calibrators: {v.get('recommended_calibrators')}")
    print(f"  production_calibration_allowed: {v.get('production_calibration_allowed')}")
    print(f"  calibration_artifact_written: {v.get('calibration_artifact_written')}")
    print('='*72 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(
        description="Offline Calibration Experiment (Phase 26)")
    ap.add_argument("--candidate-contract", default=_CANDIDATE_ID)
    ap.add_argument("--competition-scope", default="national_team")
    ap.add_argument("--min-ended-matches", type=int, default=100)
    ap.add_argument("--train-ratio", type=float, default=0.70)
    ap.add_argument("--bins", type=int, default=10)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(
        candidate_contract=args.candidate_contract,
        competition_scope=args.competition_scope,
        min_ended_matches=args.min_ended_matches,
        train_ratio=args.train_ratio,
        n_bins=args.bins,
        output_json=args.output_json,
    )
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
