"""
Calibration per-regime (#3, review eksternal 2026-06-14).

Review eksternal: "evaluasi probabilistik harus periksa CALIBRATION & DISAGREEMENT,
bukan cuma pick akhir" + "reliability per-rezim: neutral vs non-neutral, x-confed vs
intra, guard on/off, totals-disagree on/off". Modul ini split AccuracyLog per rezim,
hitung log-loss + ignorance score (Wheatcroft 2019: ign mengungguli RPS/Brier utk
football) + Brier + reliability bins.

Ini LAYER PENGUKURAN buat measure-before-mutate: validasi #2 (totals-disagree haircut),
guard #1 (sebelum & sesudah refactor), dan player-module sebelum percaya efeknya.

Regime di-derive dari data yg SUDAH ada (reasoning tags + Match/konfederasi) — tak perlu
kolom baru. Confidence = P(pick benar) yg dilaporkan; was_correct = outcome biner.
"""
from __future__ import annotations

import math
import re

_EPS = 1e-6
_SHADOW_RE = re.compile(r"\[fwb_delta=([+\-][\d.]+)\]")
_SHADOW_FLOOR, _SHADOW_CAP = 0.52, 0.78


def _clamp01(p: float) -> float:
    return max(_EPS, min(1.0 - _EPS, p))


def _metrics(samples: list[tuple[float, int]], n_bins: int = 6) -> dict:
    """samples = [(confidence, was_correct 0/1)]. Confidence = P(pick benar)."""
    n = len(samples)
    if n == 0:
        return {"n": 0}
    acc = sum(c for _, c in samples) / n
    mean_conf = sum(p for p, _ in samples) / n
    brier = sum((p - c) ** 2 for p, c in samples) / n
    # log-loss (nats) + ignorance (bits) — prob yg di-assign ke outcome REALIZED
    ll = 0.0
    ign = 0.0
    for p, c in samples:
        pc = _clamp01(p) if c == 1 else _clamp01(1.0 - p)
        ll += -math.log(pc)
        ign += -math.log2(pc)
    ll /= n
    ign /= n
    # reliability bins (rentang conf realistis 0.50–0.80 → bin sempit lebih informatif)
    bins: list[list[int]] = [[] for _ in range(n_bins)]
    lo, hi = 0.50, 0.80
    for p, c in samples:
        idx = min(int((p - lo) / (hi - lo) * n_bins), n_bins - 1) if p >= lo else 0
        idx = max(0, idx)
        bins[idx].append(c)
    rel = []
    for i, b in enumerate(bins):
        if not b:
            continue
        center = lo + (i + 0.5) / n_bins * (hi - lo)
        rel.append({"bin": round(center, 3), "actual": round(sum(b) / len(b), 3), "n": len(b)})
    # calibration error: |mean_conf − acc| (over/under-confidence keseluruhan)
    return {
        "n": n,
        "accuracy": round(acc, 4),
        "mean_conf": round(mean_conf, 4),
        "calib_gap": round(mean_conf - acc, 4),   # >0 = overconfident
        "brier": round(brier, 4),
        "logloss": round(ll, 4),
        "ignorance_bits": round(ign, 4),
        "reliability": rel,
    }


def _derive_regimes(reasoning: str, league: str | None,
                    home: str | None, away: str | None) -> dict:
    """Regime flags dari data yg ada (reasoning tags + konfederasi/neutral)."""
    r = reasoning or ""
    guard = ("NT-XConf" in r) or ("NT-MKT-ANCHOR" in r) or ("Guard FIRED" in r)
    totals_dis = "Totals-Disagree" in r
    x_confed = False
    neutral = False
    try:
        from backend.core.math.dc_ratings_nt import (
            _NT_LEAGUES, _NEUTRAL_LEAGUES, confederation_of)
        if league:
            neutral = league in _NEUTRAL_LEAGUES
            if league in _NT_LEAGUES and home and away:
                hc, ac = confederation_of(home), confederation_of(away)
                x_confed = bool(hc and ac and hc != ac)
    except Exception:
        pass
    return {"guard_fired": guard, "totals_disagree": totals_dis,
            "x_confed": x_confed, "neutral_venue": neutral}


def calibration_by_regime(db, cutoff_date=None, lookback_days: int | None = None) -> dict:
    """Split kalibrasi per rezim. Return overall + by_regime + by_market.

    cutoff_date: hanya match SEBELUM tanggal ini (train-only / hindari kontaminasi).
    lookback_days: hanya N hari terakhir (None = semua).
    """
    from datetime import datetime, timedelta
    from backend.models.database import AccuracyLog, Prediction, Match

    q = (
        db.query(Prediction.prediction_type, Prediction.confidence, Prediction.reasoning,
                 AccuracyLog.was_correct, Match.league, Match.home_team, Match.away_team)
        .join(AccuracyLog, AccuracyLog.prediction_id == Prediction.id)
        .join(Match, Prediction.match_id == Match.id)
        .filter(AccuracyLog.was_correct.isnot(None),
                Prediction.confidence.isnot(None),
                Match.match_date.isnot(None))
    )
    if cutoff_date is not None:
        q = q.filter(Match.match_date < cutoff_date)
    if lookback_days is not None:
        q = q.filter(Match.match_date >= datetime.utcnow() - timedelta(days=lookback_days))

    rows = q.all()

    overall_samples: list[tuple[float, int]] = []
    by_market: dict[str, list] = {}
    # dimensi rezim biner → {True:[samples], False:[samples]}
    dims = ["guard_fired", "totals_disagree", "x_confed", "neutral_venue"]
    by_dim: dict[str, dict[str, list]] = {d: {"on": [], "off": []} for d in dims}
    # shadow LLM-boost: 1x2 dgn tag [shadow1x2=] → bandingkan produksi vs shadow
    llm_prod: list[tuple[float, int]] = []
    llm_shadow: list[tuple[float, int]] = []

    for ptype, conf, reasoning, correct, league, home, away in rows:
        s = (float(conf), int(correct))
        overall_samples.append(s)
        by_market.setdefault(ptype, []).append(s)
        reg = _derive_regimes(reasoning, league, home, away)
        for d in dims:
            by_dim[d]["on" if reg[d] else "off"].append(s)
        if ptype == "1x2":
            _m = _SHADOW_RE.search(reasoning or "")
            if _m:
                # shadow = conf produksi FINAL + delta FwB (rekonstruksi, clamp)
                _sc = max(_SHADOW_FLOOR, min(_SHADOW_CAP, float(conf) + float(_m.group(1))))
                llm_prod.append(s)
                llm_shadow.append((_sc, int(correct)))

    return {
        "n_total": len(overall_samples),
        "overall": _metrics(overall_samples),
        "by_market": {m: _metrics(s) for m, s in sorted(by_market.items())},
        "by_regime": {
            d: {"on": _metrics(by_dim[d]["on"]), "off": _metrics(by_dim[d]["off"])}
            for d in dims
        },
        "llm_boost_shadow": {
            "production": _metrics(llm_prod), "shadow": _metrics(llm_shadow),
            "note": ("1x2 di mana FwB modifier ±0.03 BEDA dari produksi. Bandingkan "
                     "logloss/ignorance: shadow < production → boost layak di-produksi-kan; "
                     "shadow ≥ production → boost tak nambah skill, tetap shadow."),
        },
        "note": ("calib_gap>0=overconfident. ignorance_bits (Wheatcroft) lower=better. "
                 "Bandingkan on-vs-off per rezim: kalau 'on' jauh lebih buruk kalibrasinya, "
                 "haircut/guard di rezim itu PUNYA dasar."),
    }
