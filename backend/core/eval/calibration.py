"""
Platt Scaling untuk confidence calibration per market.

Platt scaling: fit logistic regression P(correct) = sigmoid(a × raw_conf + b)
on AccuracyLog data. Returns calibrated probability given raw model confidence.

Usage:
  fit_platt_scaling(db) → saves platt_coefficients.json
  apply_platt(raw_conf, market) → calibrated probability (0.0–1.0)

Requires: ≥30 evaluated predictions per market.
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path

logger = logging.getLogger(__name__)

_PLATT_PATH = Path(__file__).resolve().parents[3] / "platt_coefficients.json"
_MIN_SAMPLES = 30


def _sigmoid(x: float) -> float:
    x = max(-20.0, min(20.0, x))
    return 1.0 / (1.0 + math.exp(-x))


def load_platt_coeffs() -> dict:
    """Load Platt coefficients per market. Returns {} if not fitted yet."""
    if _PLATT_PATH.exists():
        try:
            return json.loads(_PLATT_PATH.read_text())
        except Exception as e:
            logger.warning(f"[Platt] Could not load {_PLATT_PATH}: {e}")
    return {}


def apply_platt(raw_conf: float, market: str) -> float:
    """
    Transform raw model confidence to calibrated probability via Platt scaling.
    Falls back to raw_conf if coefficients not available for this market.
    """
    coeffs = load_platt_coeffs()
    if market not in coeffs:
        return raw_conf
    a = coeffs[market].get("a", 1.0)
    b = coeffs[market].get("b", 0.0)
    return round(_sigmoid(a * raw_conf + b), 3)


def fit_platt_scaling(db, cutoff_date=None, markets=None, merge=True,
                      fix_slope=None) -> dict:
    """
    Fit Platt scaling coefficients from AccuracyLog data.

    cutoff_date: if provided, only use predictions BEFORE this date (train set).
    markets: batasi fit ke market tertentu (None = semua). Dipakai saat hanya SATU
        market perlu dikalibrasi dan market lain SENGAJA tak boleh ikut ter-refit —
        mis. 2026-07-29: `double_chance` belum punya koefisien (reliability 0.031,
        bias −11pp) sementara AH/OU justru sehat dengan koefisien 2026-06-09, dan
        `eu_handicap` sudah melewati DUA cutover sehingga refit-nya butuh keputusan
        terpisah.
    merge: gabungkan hasil ke koefisien yang sudah ada (default) alih-alih menimpa
        seluruh file. Perilaku lama (overwrite total) menyimpan jebakan: market yang
        turun di bawah `_MIN_SAMPLES` di korpus baru akan HILANG koefisiennya diam-
        diam, dan setiap refit satu-market akan membuang fit market lain.
        merge=False memulihkan perilaku lama.
    fix_slope: bila diberi (mis. 1.0), `a` DIKUNCI dan hanya intersep `b` yang
        di-fit → pergeseran level murni yang secara matematis TAK BISA membalik
        urutan confidence. Dibutuhkan saat fit 2-parameter degenerate: pada
        `double_chance` (2026-07-29) confidence justru ber-korelasi NEGATIF dengan
        menang (r=−0.15; hit 0.963→0.771→0.655 saat conf 0.58→0.62→0.67), sehingga
        fit bebas menghasilkan slope NEGATIF (a=−6.08 di n=183) — itu akan
        MEMBALIK confidence di produksi, bukan mengkalibrasinya. Validasi OOS
        (fit train n=41 → uji test n=142) menolak fit bebas (ECE 0.170→0.414,
        Brier 0.207→0.394) tapi menerima intercept-only (ECE 0.170→0.032,
        Brier 0.207→0.178, bias −13.2pp→−3.2pp).

    Returns dict of {market: {a, b, n_samples, accuracy_before, accuracy_after}}
    — hanya market yang benar-benar di-fit pada pemanggilan ini.
    """
    try:
        from scipy.optimize import minimize
        import numpy as np
    except ImportError:
        logger.error("[Platt] scipy/numpy not installed")
        return {"error": "scipy/numpy not installed"}

    from datetime import datetime
    from sqlalchemy import func, or_
    from backend.models.database import AccuracyLog, Prediction, Match

    # Anti-circularity: fit di RAW confidence (pre-Platt), bukan `confidence`
    # terkalibrasi. Korpus lama (pre 2026-06-09, sebelum Platt di-wire) menyimpan
    # raw langsung di `confidence` → boleh dipakai. Window 2026-06-09 s/d fix
    # dobel-Platt (2026-06-12) menyimpan confidence terkalibrasi (bahkan dobel)
    # TANPA raw → wajib di-exclude dari fit.
    _PLATT_WIRED_AT = datetime(2026, 6, 9)
    query = (
        db.query(
            Prediction.prediction_type,
            func.coalesce(Prediction.raw_confidence, Prediction.confidence),
            AccuracyLog.was_correct,
            Match.match_date,
        )
        .join(AccuracyLog, AccuracyLog.prediction_id == Prediction.id)
        .join(Match, Prediction.match_id == Match.id)
        .filter(
            AccuracyLog.was_correct.isnot(None),
            Prediction.confidence.isnot(None),
            Match.match_date.isnot(None),
            or_(
                Prediction.raw_confidence.isnot(None),
                Prediction.created_at < _PLATT_WIRED_AT,
                Prediction.created_at.is_(None),  # baris lama tanpa created_at = era pre-Platt
            ),
        )
    )
    if cutoff_date is not None:
        query = query.filter(Match.match_date < cutoff_date)

    rows = query.all()
    logger.info(f"[Platt] {len(rows)} evaluated predictions found (raw-confidence basis)")

    # Group by market
    by_market: dict[str, list] = {}
    for ptype, conf, correct, _ in rows:
        by_market.setdefault(ptype, []).append((float(conf), int(correct)))

    if markets:
        _want = set(markets)
        _absent = _want - set(by_market)
        if _absent:
            logger.warning(f"[Platt] market diminta tapi tak ada datanya: {sorted(_absent)}")
        by_market = {k: v for k, v in by_market.items() if k in _want}

    result = {}
    for market, samples in by_market.items():
        if len(samples) < _MIN_SAMPLES:
            logger.warning(f"[Platt] {market}: only {len(samples)} samples (< {_MIN_SAMPLES}), skipping")
            continue

        X = np.array([s[0] for s in samples])
        y = np.array([s[1] for s in samples], dtype=float)

        # Accuracy before calibration (using 0.5 threshold on raw conf)
        acc_before = float(np.mean((X >= 0.5) == y.astype(bool)))

        def _nll(params):
            a, b = params
            z = a * X + b
            z = np.clip(z, -20, 20)
            p = 1.0 / (1.0 + np.exp(-z))
            eps = 1e-10
            return -np.mean(y * np.log(p + eps) + (1 - y) * np.log(1 - p + eps))

        if fix_slope is None:
            res = minimize(_nll, x0=[1.0, 0.0], method="Nelder-Mead",
                           options={"maxiter": 5000, "xatol": 1e-6, "fatol": 1e-6})
            a_fit, b_fit = float(res.x[0]), float(res.x[1])
        else:
            a_fit = float(fix_slope)
            res = minimize(lambda p: _nll([a_fit, p[0]]), x0=[0.0], method="Nelder-Mead",
                           options={"maxiter": 5000, "xatol": 1e-6, "fatol": 1e-6})
            b_fit = float(res.x[0])

        # Accuracy after calibration
        z_fit = a_fit * X + b_fit
        p_fit = 1.0 / (1.0 + np.exp(-np.clip(z_fit, -20, 20)))
        acc_after = float(np.mean((p_fit >= 0.5) == y.astype(bool)))

        result[market] = {
            "a": round(a_fit, 4),
            "b": round(b_fit, 4),
            "n_samples": len(samples),
            "accuracy_before": round(acc_before, 3),
            "accuracy_after": round(acc_after, 3),
        }
        logger.info(
            f"[Platt] {market}: a={a_fit:.4f} b={b_fit:.4f} "
            f"acc {acc_before:.1%} → {acc_after:.1%} (n={len(samples)})"
        )

    if result:
        if merge:
            existing = load_platt_coeffs()
            payload = {**existing, **result}
            _kept = sorted(set(existing) - set(result))
            if _kept:
                logger.info(f"[Platt] koefisien dipertahankan (tak ikut di-fit): {_kept}")
        else:
            payload = result
        _PLATT_PATH.write_text(json.dumps(payload, indent=2))
        logger.info(f"[Platt] Saved to {_PLATT_PATH} (fit: {sorted(result)})")
    else:
        logger.warning("[Platt] No markets had sufficient data for calibration")

    return result


def reliability_diagram(db, cutoff_date=None, n_bins: int = 10) -> dict:
    """
    Compute reliability diagram data (binned confidence vs actual win rate).
    Useful for quick visual validation without full Platt scaling.

    Returns per-market list of {bin_center, predicted_rate, actual_rate, count}.
    """
    from backend.models.database import AccuracyLog, Prediction, Match

    query = (
        db.query(Prediction.prediction_type, Prediction.confidence, AccuracyLog.was_correct)
        .join(AccuracyLog, AccuracyLog.prediction_id == Prediction.id)
        .join(Match, Prediction.match_id == Match.id)
        .filter(
            AccuracyLog.was_correct.isnot(None),
            Prediction.confidence.isnot(None),
            Match.match_date.isnot(None),
        )
    )
    if cutoff_date is not None:
        query = query.filter(Match.match_date < cutoff_date)

    rows = query.all()

    by_market: dict[str, list] = {}
    for ptype, conf, correct in rows:
        by_market.setdefault(ptype, []).append((float(conf), int(correct)))

    diagram = {}
    for market, samples in by_market.items():
        bins = [[] for _ in range(n_bins)]
        for conf, correct in samples:
            idx = min(int(conf * n_bins), n_bins - 1)
            bins[idx].append(correct)

        market_bins = []
        for i, bucket in enumerate(bins):
            if not bucket:
                continue
            bin_center = (i + 0.5) / n_bins
            actual_rate = sum(bucket) / len(bucket)
            market_bins.append({
                "bin_center":   round(bin_center, 2),
                "predicted_rate": round(bin_center, 2),
                "actual_rate":  round(actual_rate, 3),
                "count":        len(bucket),
            })
        diagram[market] = market_bins

    return diagram


def compute_brier_score(samples: list[tuple[float, int]]) -> dict:
    """Brier score + Murphy (1973) decomposition.

    Args:
        samples: list of (confidence, was_correct) tuples.
                 confidence in 0-1 scale, was_correct = 0 or 1.

    Returns:
        {"brier", "reliability", "resolution", "uncertainty", "n"}

    Brier = reliability - resolution + uncertainty.
    Perfect calibration: reliability=0. Good discrimination: resolution high.
    """
    if not samples:
        return {"brier": None, "reliability": None, "resolution": None, "uncertainty": None, "n": 0}

    n = len(samples)
    confs = [s[0] for s in samples]
    actuals = [s[1] for s in samples]

    brier = sum((c - a) ** 2 for c, a in zip(confs, actuals)) / n

    # Murphy decomposition: 10 equal-width bins
    p_bar = sum(actuals) / n
    uncertainty = p_bar * (1.0 - p_bar)

    n_bins = 10
    bins: list[list[tuple[float, int]]] = [[] for _ in range(n_bins)]
    for c, a in samples:
        idx = min(int(c * n_bins), n_bins - 1)
        bins[idx].append((c, a))

    reliability = 0.0
    resolution = 0.0
    for bucket in bins:
        if not bucket:
            continue
        nk = len(bucket)
        avg_conf = sum(c for c, _ in bucket) / nk
        avg_actual = sum(a for _, a in bucket) / nk
        reliability += nk * (avg_conf - avg_actual) ** 2
        resolution += nk * (avg_actual - p_bar) ** 2

    reliability /= n
    resolution /= n

    return {
        "brier": round(brier, 4),
        "reliability": round(reliability, 4),
        "resolution": round(resolution, 4),
        "uncertainty": round(uncertainty, 4),
        "n": n,
    }
