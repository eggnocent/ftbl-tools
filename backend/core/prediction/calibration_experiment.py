"""
Offline Calibration Experiment — Phase 26.

Five calibrators for diagnostic use only:
  identity_baseline, temperature_scaling_1x2,
  binary_logit_calibration, histogram_binning_binary.

Rules (hard):
- No artifact saved.
- No sklearn / LightGBM / XGBoost / CatBoost.
- No production writes.
- Fit on train split ONLY.
- Evaluate on validation split.
- production_calibration_allowed = False always.
"""
from __future__ import annotations

import math

_EPS = 1e-9


# ── Math primitives ───────────────────────────────────────────────────────────

def _clamp(p: float) -> float:
    return max(_EPS, min(1.0 - _EPS, float(p)))


def _logit(p: float) -> float:
    p = _clamp(p)
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def _softmax(log_p: list[float]) -> list[float]:
    m = max(log_p)
    exps = [math.exp(v - m) for v in log_p]
    s = sum(exps)
    return [v / s for v in exps]


def binary_logloss(probs: list[float], outcomes: list[int]) -> float:
    n = len(probs)
    if n == 0:
        return float("nan")
    return sum(
        -(math.log(_clamp(p)) if o == 1 else math.log(_clamp(1.0 - p)))
        for p, o in zip(probs, outcomes)
    ) / n


def multiclass_logloss(probs: list[dict], actuals: list[str]) -> float:
    _key = {"H": "home", "D": "draw", "A": "away"}
    n = len(probs)
    if n == 0:
        return float("nan")
    return sum(-math.log(_clamp(p[_key[a]])) for p, a in zip(probs, actuals)) / n


def binary_brier(probs: list[float], outcomes: list[int]) -> float:
    n = len(probs)
    if n == 0:
        return float("nan")
    return sum((p - o) ** 2 for p, o in zip(probs, outcomes)) / n


def multiclass_brier(probs: list[dict], actuals: list[str]) -> float:
    _key = {"H": "home", "D": "draw", "A": "away"}
    n = len(probs)
    if n == 0:
        return float("nan")
    total = 0.0
    for p, a in zip(probs, actuals):
        for k, label in (("home", "H"), ("draw", "D"), ("away", "A")):
            total += (p[k] - (1.0 if a == label else 0.0)) ** 2
    return total / n / 3.0


def ece_binary(probs: list[float], outcomes: list[int], n_bins: int = 10) -> float:
    """Equal-width ECE for binary calibration."""
    bins_p: list[list] = [[] for _ in range(n_bins)]
    bins_o: list[list] = [[] for _ in range(n_bins)]
    n = len(probs)
    if n == 0:
        return float("nan")
    for p, o in zip(probs, outcomes):
        idx = min(int(_clamp(p) * n_bins), n_bins - 1)
        bins_p[idx].append(p)
        bins_o[idx].append(o)
    ece = 0.0
    for bp, bo in zip(bins_p, bins_o):
        if not bp:
            continue
        ece += (len(bp) / n) * abs(sum(bp) / len(bp) - sum(bo) / len(bo))
    return ece


def reliability_bins_binary(probs: list[float], outcomes: list[int],
                              n_bins: int = 10) -> list[dict]:
    """Equal-width reliability bins for binary calibration."""
    bins: list[list] = [[] for _ in range(n_bins)]
    for p, o in zip(probs, outcomes):
        idx = min(int(_clamp(p) * n_bins), n_bins - 1)
        bins[idx].append((float(p), int(o)))
    result = []
    for i, b in enumerate(bins):
        lo, hi = i / n_bins, (i + 1) / n_bins
        if not b:
            result.append({
                "bin_index": i,
                "confidence_min": round(lo, 3),
                "confidence_max": round(hi, 3),
                "count": 0,
                "mean_predicted": None,
                "observed_frequency": None,
                "gap": None,
            })
        else:
            mp = sum(p for p, _ in b) / len(b)
            of = sum(o for _, o in b) / len(b)
            result.append({
                "bin_index": i,
                "confidence_min": round(lo, 3),
                "confidence_max": round(hi, 3),
                "count": len(b),
                "mean_predicted": round(mp, 4),
                "observed_frequency": round(of, 4),
                "gap": round(mp - of, 4),
            })
    return result


# ── Calibrators ───────────────────────────────────────────────────────────────

class IdentityBaseline:
    """No-op baseline: probabilities pass through unchanged."""
    name = "identity_baseline"

    def fit(self, probs, outcomes) -> "IdentityBaseline":
        return self

    def predict_binary(self, probs: list[float]) -> list[float]:
        return [float(p) for p in probs]

    def predict_multiclass(self, probs: list[dict]) -> list[dict]:
        return [dict(p) for p in probs]

    def params(self) -> dict:
        return {"name": self.name}


class TemperatureScaling1x2:
    """Multiclass temperature scaling: softmax(log_probs / T).

    Grid search T ∈ [t_lo, t_hi]; minimises multiclass log-loss on train split.
    """
    name = "temperature_scaling_1x2"

    def __init__(self, t_lo: float = 0.4, t_hi: float = 2.5, t_steps: int = 43):
        self._t_lo = t_lo
        self._t_hi = t_hi
        self._t_steps = t_steps
        self.T: float = 1.0
        self._train_logloss: float | None = None

    def fit(self, probs: list[dict], actuals: list[str]) -> "TemperatureScaling1x2":
        if not probs:
            return self
        best_T, best_ll = 1.0, float("inf")
        step = (self._t_hi - self._t_lo) / max(self._t_steps - 1, 1)
        T = self._t_lo
        while T <= self._t_hi + 1e-9:
            cal = [self._apply(p, T) for p in probs]
            ll = multiclass_logloss(cal, actuals)
            if ll < best_ll:
                best_ll, best_T = ll, T
            T += step
        self.T = best_T
        self._train_logloss = best_ll
        return self

    def _apply(self, p: dict, T: float) -> dict:
        lp = [math.log(_clamp(p["home"])) / T,
              math.log(_clamp(p["draw"])) / T,
              math.log(_clamp(p["away"])) / T]
        ph, pd, pa = _softmax(lp)
        return {"home": ph, "draw": pd, "away": pa}

    def predict_multiclass(self, probs: list[dict]) -> list[dict]:
        return [self._apply(p, self.T) for p in probs]

    def params(self) -> dict:
        d: dict = {"name": self.name, "T": round(self.T, 4)}
        if self._train_logloss is not None:
            d["train_logloss"] = round(self._train_logloss, 6)
        return d


class BinaryLogitCalibration:
    """Grid search (T, b) → sigmoid(T * logit(raw) + b).

    Minimises binary log-loss on train split.
    """
    name = "binary_logit_calibration"

    def __init__(self, t_lo: float = 0.1, t_hi: float = 3.0, t_steps: int = 20,
                 b_lo: float = -2.0, b_hi: float = 2.0, b_steps: int = 21):
        self._t_lo, self._t_hi, self._t_steps = t_lo, t_hi, t_steps
        self._b_lo, self._b_hi, self._b_steps = b_lo, b_hi, b_steps
        self.T: float = 1.0
        self.b: float = 0.0
        self._train_logloss: float | None = None

    def fit(self, probs: list[float], outcomes: list[int]) -> "BinaryLogitCalibration":
        if not probs:
            return self
        best_T, best_b, best_ll = 1.0, 0.0, float("inf")
        t_step = (self._t_hi - self._t_lo) / max(self._t_steps - 1, 1)
        b_step = (self._b_hi - self._b_lo) / max(self._b_steps - 1, 1)
        T = self._t_lo
        while T <= self._t_hi + 1e-9:
            b = self._b_lo
            while b <= self._b_hi + 1e-9:
                cal = [_sigmoid(T * _logit(p) + b) for p in probs]
                ll = binary_logloss(cal, outcomes)
                if ll < best_ll:
                    best_ll, best_T, best_b = ll, T, b
                b += b_step
            T += t_step
        self.T, self.b = best_T, best_b
        self._train_logloss = best_ll
        return self

    def predict_binary(self, probs: list[float]) -> list[float]:
        return [_sigmoid(self.T * _logit(p) + self.b) for p in probs]

    def params(self) -> dict:
        d: dict = {"name": self.name, "T": round(self.T, 4), "b": round(self.b, 4)}
        if self._train_logloss is not None:
            d["train_logloss"] = round(self._train_logloss, 6)
        return d


class HistogramBinningBinary:
    """Equal-width bins; each bin returns mean(outcome) from train split.

    Empty bins fall back to 0.5 (maximum uncertainty).
    """
    name = "histogram_binning_binary"

    def __init__(self, n_bins: int = 10):
        self._n_bins = n_bins
        self._bin_freq: list[float] = [0.5] * n_bins
        self._bin_count: list[int] = [0] * n_bins

    def fit(self, probs: list[float], outcomes: list[int]) -> "HistogramBinningBinary":
        n = self._n_bins
        bins: list[list[int]] = [[] for _ in range(n)]
        for p, o in zip(probs, outcomes):
            idx = min(int(_clamp(p) * n), n - 1)
            bins[idx].append(o)
        self._bin_freq = [(sum(b) / len(b)) if b else 0.5 for b in bins]
        self._bin_count = [len(b) for b in bins]
        return self

    def predict_binary(self, probs: list[float]) -> list[float]:
        n = self._n_bins
        return [self._bin_freq[min(int(_clamp(p) * n), n - 1)] for p in probs]

    def params(self) -> dict:
        return {
            "name": self.name,
            "n_bins": self._n_bins,
            "bin_frequencies": [round(f, 4) for f in self._bin_freq],
            "bin_counts": list(self._bin_count),
        }


# ── Dimension evaluators ──────────────────────────────────────────────────────

def _acceptance_reason(ece_improves: bool, ll_ok: bool, val_n: int) -> str:
    if val_n < 100:
        return "VALIDATION_SAMPLE_TOO_SMALL"
    if ece_improves and ll_ok:
        return "PROMISING_DIAGNOSTIC"
    if not ece_improves:
        return "NO_ECE_IMPROVEMENT"
    return "LOGLOSS_WORSENED"


def evaluate_binary_dimension(
    label: str,
    calibrator,
    train_probs: list[float],
    train_outcomes: list[int],
    val_probs: list[float],
    val_outcomes: list[int],
    n_bins: int = 10,
) -> dict:
    """Fit calibrator on train; evaluate raw vs calibrated on validation."""
    calibrator.fit(train_probs, train_outcomes)
    cal_probs = calibrator.predict_binary(val_probs)

    raw_ece = ece_binary(val_probs, val_outcomes, n_bins)
    cal_ece = ece_binary(cal_probs, val_outcomes, n_bins)
    raw_ll = binary_logloss(val_probs, val_outcomes)
    cal_ll = binary_logloss(cal_probs, val_outcomes)
    raw_br = binary_brier(val_probs, val_outcomes)
    cal_br = binary_brier(cal_probs, val_outcomes)

    ece_improves = cal_ece < raw_ece
    ll_ok = (cal_ll - raw_ll) <= 0.01
    br_ok = (cal_br - raw_br) <= 0.01
    val_n = len(val_probs)

    reason = _acceptance_reason(ece_improves, ll_ok, val_n)
    accepted = reason == "PROMISING_DIAGNOSTIC"

    return {
        "dimension": label,
        "calibrator": calibrator.name,
        "calibrator_params": calibrator.params(),
        "train_sample_count": len(train_probs),
        "validation_sample_count": val_n,
        "raw_validation": {
            "ece": round(raw_ece, 5),
            "brier": round(raw_br, 6),
            "logloss": round(raw_ll, 6),
        },
        "calibrated_validation": {
            "ece": round(cal_ece, 5),
            "brier": round(cal_br, 6),
            "logloss": round(cal_ll, 6),
        },
        "delta": {
            "ece": round(cal_ece - raw_ece, 5),
            "brier": round(cal_br - raw_br, 6),
            "logloss": round(cal_ll - raw_ll, 6),
        },
        "accepted_for_offline_candidate": accepted,
        "reason": reason,
        "validation_reliability_bins": {
            "raw": reliability_bins_binary(val_probs, val_outcomes, n_bins),
            "calibrated": reliability_bins_binary(cal_probs, val_outcomes, n_bins),
        },
    }


def evaluate_1x2_dimension(
    calibrator: TemperatureScaling1x2,
    train_probs: list[dict],
    train_actuals: list[str],
    val_probs: list[dict],
    val_actuals: list[str],
    n_bins: int = 10,
) -> dict:
    """Fit temperature scaling on train; evaluate raw vs calibrated on validation."""
    calibrator.fit(train_probs, train_actuals)
    cal_probs = calibrator.predict_multiclass(val_probs)

    _key = {"H": "home", "D": "draw", "A": "away"}
    raw_conf = [max(p["home"], p["draw"], p["away"]) for p in val_probs]
    cal_conf = [max(p["home"], p["draw"], p["away"]) for p in cal_probs]
    tp_outcomes = [
        1 if max(p["home"], p["draw"], p["away"]) == p[_key[a]] else 0
        for p, a in zip(val_probs, val_actuals)
    ]

    raw_ece = ece_binary(raw_conf, tp_outcomes, n_bins)
    cal_ece = ece_binary(cal_conf, tp_outcomes, n_bins)
    raw_ll = multiclass_logloss(val_probs, val_actuals)
    cal_ll = multiclass_logloss(cal_probs, val_actuals)
    raw_br = multiclass_brier(val_probs, val_actuals)
    cal_br = multiclass_brier(cal_probs, val_actuals)

    ece_improves = cal_ece < raw_ece
    ll_ok = (cal_ll - raw_ll) <= 0.01
    val_n = len(val_probs)

    reason = _acceptance_reason(ece_improves, ll_ok, val_n)
    accepted = reason == "PROMISING_DIAGNOSTIC"

    return {
        "dimension": "one_x_two_temperature",
        "calibrator": calibrator.name,
        "calibrator_params": calibrator.params(),
        "train_sample_count": len(train_probs),
        "validation_sample_count": val_n,
        "raw_validation": {
            "ece_top_pick": round(raw_ece, 5),
            "logloss": round(raw_ll, 6),
            "brier": round(raw_br, 6),
        },
        "calibrated_validation": {
            "ece_top_pick": round(cal_ece, 5),
            "logloss": round(cal_ll, 6),
            "brier": round(cal_br, 6),
        },
        "delta": {
            "ece_top_pick": round(cal_ece - raw_ece, 5),
            "logloss": round(cal_ll - raw_ll, 6),
            "brier": round(cal_br - raw_br, 6),
        },
        "accepted_for_offline_candidate": accepted,
        "reason": reason,
        "validation_reliability_bins": {
            "raw": reliability_bins_binary(raw_conf, tp_outcomes, n_bins),
            "calibrated": reliability_bins_binary(cal_conf, tp_outcomes, n_bins),
        },
    }


# ── Experiment verdict ────────────────────────────────────────────────────────

def experiment_verdict(dimensions: list[dict], val_n: int) -> dict:
    """Aggregate verdict across all dimensions."""
    if val_n < 100:
        status = "INSUFFICIENT_VALIDATION_SAMPLE"
    else:
        promising = [d for d in dimensions if d.get("accepted_for_offline_candidate")]
        status = "PROMISING_DIAGNOSTIC" if promising else "REJECTED"

    recommended = [d["dimension"] for d in dimensions
                   if d.get("reason") == "PROMISING_DIAGNOSTIC"]
    rejected = [d["dimension"] for d in dimensions
                if d.get("reason") not in ("PROMISING_DIAGNOSTIC",
                                            "VALIDATION_SAMPLE_TOO_SMALL")]

    return {
        "status": status,
        "production_calibration_allowed": False,
        "calibration_artifact_written": False,
        "recommended_calibrators": recommended,
        "rejected_calibrators": rejected,
        "reason": "OFFLINE_ONLY_NEEDS_FORWARD_SAMPLE",
        "validation_sample_count": val_n,
        "required_for_production": 100,
        "recommended_next_phase": "FORWARD_SAMPLE_COLLECTION_OR_CLV_TRACKING",
    }
