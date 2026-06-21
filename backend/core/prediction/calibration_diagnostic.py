"""
Calibration Diagnostic — Phase 25.

Measures whether predicted probabilities from the shadow candidate are calibrated.
Diagnostic-only: no calibration fitting, no artifact writing, no production activation.

Key concepts:
  ECE (Expected Calibration Error): weighted average of |confidence − accuracy| per bin.
  MCE (Maximum Calibration Error): max |confidence − accuracy| over all bins.
  Reliability bin: bucket of predictions with similar confidence; checks if observed
    frequency matches mean predicted probability.

References:
  Niculescu-Mizil & Caruana (2005) — Predicting good probabilities with SVMs.
  Guo et al. (2017) — On calibration of modern neural networks.
"""
from __future__ import annotations

import math
from typing import Sequence


# ── Bin builder ───────────────────────────────────────────────────────────────

def build_reliability_bins(
    predictions: Sequence[float],
    outcomes: Sequence[int],
    n_bins: int = 10,
    strategy: str = "quantile",
) -> list[dict]:
    """
    Build reliability diagram bins.

    Args:
        predictions: predicted probabilities in [0, 1].
        outcomes: binary outcomes (1=correct/occurred, 0=not).
        n_bins: number of bins.
        strategy: "quantile" (equal-count bins) or "uniform" (equal-width bins).

    Returns list of bin dicts with:
        bin_index, count, confidence_min, confidence_max,
        mean_predicted, observed_frequency, gap.
    """
    if len(predictions) != len(outcomes):
        raise ValueError(
            f"len(predictions)={len(predictions)} != len(outcomes)={len(outcomes)}"
        )
    if n_bins < 2:
        raise ValueError(f"n_bins must be >= 2, got {n_bins}")

    pairs = sorted(zip(predictions, outcomes), key=lambda x: x[0])
    n = len(pairs)

    if n == 0:
        return []

    # Build bin edges
    if strategy == "quantile":
        # Equal-count: split sorted pairs into n_bins chunks
        bin_size = max(1, n // n_bins)
        bins_raw: list[list] = []
        for i in range(0, n, bin_size):
            chunk = pairs[i: i + bin_size]
            if chunk:
                bins_raw.append(chunk)
        # Merge last small bin into previous if needed
        if len(bins_raw) > n_bins:
            last = bins_raw.pop()
            bins_raw[-1].extend(last)
    else:  # uniform
        edges = [i / n_bins for i in range(n_bins + 1)]
        bins_raw = [[] for _ in range(n_bins)]
        for p, o in pairs:
            idx = min(int(p * n_bins), n_bins - 1)
            bins_raw[idx].append((p, o))

    result = []
    for i, bucket in enumerate(bins_raw):
        if not bucket:
            result.append({
                "bin_index": i,
                "count": 0,
                "confidence_min": None,
                "confidence_max": None,
                "mean_predicted": None,
                "observed_frequency": None,
                "gap": None,
            })
            continue
        ps = [x[0] for x in bucket]
        os = [x[1] for x in bucket]
        mean_p = sum(ps) / len(ps)
        obs_f = sum(os) / len(os)
        result.append({
            "bin_index": i,
            "count": len(bucket),
            "confidence_min": round(min(ps), 4),
            "confidence_max": round(max(ps), 4),
            "mean_predicted": round(mean_p, 4),
            "observed_frequency": round(obs_f, 4),
            "gap": round(mean_p - obs_f, 4),
        })
    return result


# ── ECE / MCE ────────────────────────────────────────────────────────────────

def compute_ece_mce(bins: list[dict], total_n: int | None = None) -> dict:
    """
    Compute ECE and MCE from reliability bins.

    ECE = Σ (|bin| / N) × |mean_predicted − observed_frequency|
    MCE = max over bins of |gap|
    """
    filled = [b for b in bins if b.get("count", 0) > 0
              and b.get("observed_frequency") is not None]
    if not filled:
        return {"ece": None, "mce": None, "status": "INSUFFICIENT_SAMPLE"}

    n = total_n or sum(b["count"] for b in filled)
    ece = sum(b["count"] / n * abs(b["gap"]) for b in filled)
    mce = max(abs(b["gap"]) for b in filled)
    return {
        "ece": round(ece, 6),
        "mce": round(mce, 6),
        "status": "OK",
    }


# ── Binary calibration report ─────────────────────────────────────────────────

def compute_binary_calibration_report(
    predictions: Sequence[float],
    outcomes: Sequence[int],
    n_bins: int = 10,
    label: str = "",
) -> dict:
    """
    Full binary calibration report: bins + ECE/MCE + Brier + log-loss.
    """
    n = len(predictions)
    if n < 20:
        return {
            "label": label,
            "status": "INSUFFICIENT_SAMPLE",
            "sample_count": n,
            "required_sample": 20,
            "ece": None, "mce": None, "brier": None, "logloss": None,
            "average_confidence": None, "observed_frequency": None,
            "calibration_gap": None, "bins": [],
        }

    preds = [float(p) for p in predictions]
    outs = [int(o) for o in outcomes]

    bins = build_reliability_bins(preds, outs, n_bins=n_bins)
    ece_mce = compute_ece_mce(bins, total_n=n)

    avg_conf = sum(preds) / n
    obs_freq = sum(outs) / n
    brier = sum((p - o) ** 2 for p, o in zip(preds, outs)) / n
    logloss = -sum(
        o * math.log(max(p, 1e-9)) + (1 - o) * math.log(max(1 - p, 1e-9))
        for p, o in zip(preds, outs)
    ) / n

    return {
        "label": label,
        "status": "OK",
        "sample_count": n,
        "ece": ece_mce.get("ece"),
        "mce": ece_mce.get("mce"),
        "brier": round(brier, 6),
        "logloss": round(logloss, 6),
        "average_confidence": round(avg_conf, 4),
        "observed_frequency": round(obs_freq, 4),
        "calibration_gap": round(avg_conf - obs_freq, 4),
        "bins": bins,
    }


# ── Multiclass top-pick calibration ──────────────────────────────────────────

def compute_multiclass_top_pick_calibration(
    probs: Sequence[dict],
    actual_results: Sequence[str],
    n_bins: int = 10,
) -> dict:
    """
    1X2 top-pick calibration: confidence = max(home, draw, away) for each match.
    Outcome = 1 if top pick matches actual result, else 0.

    probs: list of {"home": float, "draw": float, "away": float}
    actual_results: list of "H", "D", or "A"
    """
    if len(probs) != len(actual_results):
        raise ValueError("probs and actual_results must have same length")

    _key = {"H": "home", "D": "draw", "A": "away"}
    confidences: list[float] = []
    outcomes: list[int] = []

    for p, act in zip(probs, actual_results):
        top_class = max(("home", "draw", "away"), key=lambda k: p.get(k, 0))
        top_conf = float(p.get(top_class, 0))
        top_key = {"home": "H", "draw": "D", "away": "A"}[top_class]
        confidences.append(top_conf)
        outcomes.append(1 if top_key == act else 0)

    report = compute_binary_calibration_report(
        confidences, outcomes, n_bins=n_bins, label="1x2_top_pick"
    )
    report["top_pick_accuracy"] = (
        round(sum(outcomes) / len(outcomes), 4) if outcomes else None
    )
    return report


# ── Calibration verdict ───────────────────────────────────────────────────────

def calibration_verdict(
    ece_1x2: float | None,
    ece_u25: float | None,
    ece_btts: float | None,
    sample_count: int,
    min_sample: int = 100,
) -> dict:
    """
    Produce a calibration verdict based on ECE thresholds.

    ECE <= 0.05: ACCEPTABLE_DIAGNOSTIC
    ECE 0.05-0.08: WATCH
    ECE > 0.08: NEEDS_CALIBRATION
    sample < min_sample: INSUFFICIENT_SAMPLE
    production_calibration_allowed always False.
    """
    if sample_count < min_sample:
        return {
            "status": "INSUFFICIENT_SAMPLE",
            "production_calibration_allowed": False,
            "reason": f"SAMPLE_{sample_count}_LT_{min_sample}",
            "recommended_next_phase": "FORWARD_SAMPLE_COLLECTION",
            "ece_1x2": ece_1x2, "ece_u25": ece_u25, "ece_btts": ece_btts,
        }

    eces = [e for e in (ece_1x2, ece_u25, ece_btts) if e is not None]
    if not eces:
        return {
            "status": "INSUFFICIENT_SAMPLE",
            "production_calibration_allowed": False,
            "reason": "NO_ECE_AVAILABLE",
            "recommended_next_phase": "FORWARD_SAMPLE_COLLECTION",
            "ece_1x2": None, "ece_u25": None, "ece_btts": None,
        }

    worst_ece = max(eces)
    if worst_ece <= 0.05:
        status = "ACCEPTABLE_DIAGNOSTIC"
        rec = "FORWARD_SAMPLE_COLLECTION"
    elif worst_ece <= 0.08:
        status = "WATCH"
        rec = "CALIBRATION_CANDIDATE_EXPERIMENT"
    else:
        status = "NEEDS_CALIBRATION"
        rec = "CALIBRATION_CANDIDATE_EXPERIMENT"

    return {
        "status": status,
        "production_calibration_allowed": False,
        "reason": "DIAGNOSTIC_ONLY_NO_FORWARD_SAMPLE",
        "recommended_next_phase": rec,
        "worst_ece": round(worst_ece, 6),
        "ece_1x2": ece_1x2, "ece_u25": ece_u25, "ece_btts": ece_btts,
    }
