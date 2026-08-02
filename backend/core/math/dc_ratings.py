"""
Dixon-Coles team ratings — opponent-adjusted λ via MLE penuh (DC 1997 core).

Model: λ_home = exp(μ + att_h − def_a + γ),  λ_away = exp(μ + att_a − def_h)
dengan att/def per tim + home advantage γ di-fit SIMULTAN se-liga (Poisson MLE,
time-decay eksponensial w = exp(−ξ·days), ridge kecil untuk identifiability).

Beda dari λ existing (rata-rata xG venue): rating ini mengoreksi KEKUATAN LAWAN
yang dihadapi — tim yang jadwalnya berat tidak lagi terlihat "jelek".

Properti kunci: fit HANYA pada match `date < cutoff` (cutoff = match_date)
→ leak-free BY CONSTRUCTION, aturan sama untuk produksi (match depan: cutoff
di masa depan = semua info yang ada) dan backtest (point-in-time otomatis).

Dipakai: prediction_service mengisi home_stats["dc_lambda"]/away_stats["dc_lambda"]
(liga domestik saja), llm_service mem-blend post-momentum dengan bobot
DC_RATINGS_WEIGHT (env / runtime toggle via POST /api/eval/toggle).
"""
import logging
import math
import os
from datetime import datetime

import numpy as np

logger = logging.getLogger(__name__)

# Bobot blend λ_dc vs λ existing (0 = off). Runtime-settable untuk sweep.
# Default 0.5 dari PIT sweep 835 match (2026-06-10): w=0.5 menang di semua
# threshold edge (≥5%: +5.0pp, LB 51.6%>implied 49.3%) vs w=0 (+3.2pp, tak sig)
# dan w=1.0 (+4.5pp). Blend = koreksi lawan + tetap pertahankan info venue/momentum.
DC_RATINGS_WEIGHT: float = float(os.getenv("DC_RATINGS_WEIGHT", "0.5"))
# legacy = no guard, shadow = calculate diagnostics but keep legacy λ,
# on = use guarded λ. First rollout stays shadow until PIT acceptance passes.
DC_LEAGUE_GUARD_MODE: str = os.getenv("DC_LEAGUE_GUARD_MODE", "shadow").lower()
if DC_LEAGUE_GUARD_MODE not in {"legacy", "shadow", "on"}:
    DC_LEAGUE_GUARD_MODE = "shadow"

# Time-decay per hari. 0.004 → half-life ~173 hari (cukup dalam satu musim).
DC_XI: float = float(os.getenv("DC_XI", "0.004"))

_MIN_MATCHES = 40        # minimal match liga sebelum fit dianggap layak
_MIN_TEAM_APPS = 4       # minimal penampilan per tim yang diprediksi
_RIDGE = 5e-3

# Guard produksi untuk mencegah rating opponent-adjusted ber-sample kecil
# menguasai λ O/U. Retrieval legacy tetap memakai gate 4 agar shadow dapat
# mengukur kandidat guarded vs legacy secara PIT.
_DC_GUARD_MIN_APPS = 8
_DC_GUARD_RATIO_MIN = 0.5
_DC_GUARD_RATIO_MAX = 2.0
_DC_GUARD_TOTAL_MAX = 5.0

_cache: dict = {}        # {(league, cutoff_date_iso): fit_result | None}
_CACHE_MAX = 256


def guard_dc_lambdas(
    base_home: float,
    base_away: float,
    dc_home: float,
    dc_away: float,
    apps_home: int,
    apps_away: int,
    weight: float,
) -> tuple[float, float, dict]:
    """Return guarded DC blend plus auditable guard metadata.

    The legacy DC fit remains available for shadow comparison. A guarded
    candidate requires eight appearances, limits each DC/base ratio to 0.5–2,
    ramps the configured weight from four to twelve appearances, and caps the
    resulting total λ at five goals.
    """
    base_home = max(0.05, float(base_home))
    base_away = max(0.05, float(base_away))
    apps_min = min(int(apps_home or 0), int(apps_away or 0))
    metadata = {
        "applied": False,
        "reason": "MIN_APPS" if apps_min < _DC_GUARD_MIN_APPS else "OK",
        "apps_min": apps_min,
        "weight_configured": float(weight),
        "weight_effective": 0.0,
        "ratio_clamped": False,
        "total_capped": False,
    }
    if apps_min < _DC_GUARD_MIN_APPS:
        return round(base_home, 3), round(base_away, 3), metadata

    try:
        dc_home = max(0.05, float(dc_home))
        dc_away = max(0.05, float(dc_away))
    except (TypeError, ValueError):
        metadata["reason"] = "INVALID_DC"
        return round(base_home, 3), round(base_away, 3), metadata

    def _clamp(value: float, base: float) -> float:
        ratio = value / base
        clipped = min(_DC_GUARD_RATIO_MAX, max(_DC_GUARD_RATIO_MIN, ratio))
        if clipped != ratio:
            metadata["ratio_clamped"] = True
        return base * clipped

    dc_home = _clamp(dc_home, base_home)
    dc_away = _clamp(dc_away, base_away)
    reliability = min(1.0, max(0.0, (apps_min - 4) / 8.0))
    effective_weight = min(1.0, max(0.0, float(weight))) * reliability
    metadata["weight_effective"] = round(effective_weight, 4)

    guarded_home = (1.0 - effective_weight) * base_home + effective_weight * dc_home
    guarded_away = (1.0 - effective_weight) * base_away + effective_weight * dc_away
    total = guarded_home + guarded_away
    if total > _DC_GUARD_TOTAL_MAX:
        scale = _DC_GUARD_TOTAL_MAX / total
        guarded_home *= scale
        guarded_away *= scale
        metadata["total_capped"] = True

    metadata["applied"] = True
    return round(guarded_home, 3), round(guarded_away, 3), metadata


def fit_dc_ratings(rows: list[tuple], xi: float = DC_XI,
                   ref_date: datetime | None = None) -> dict | None:
    """Fit ratings dari rows [(home, away, hs, as, date), ...].

    Return {"teams": {name: (att, def)}, "mu": float, "home_adv": float,
            "n_matches": int} atau None bila gagal/data kurang.
    """
    from scipy.optimize import minimize

    if len(rows) < _MIN_MATCHES:
        return None
    teams = sorted({r[0] for r in rows} | {r[1] for r in rows})
    idx = {t: i for i, t in enumerate(teams)}
    n = len(teams)
    if ref_date is None:
        ref_date = max(r[4] for r in rows)

    hi = np.array([idx[r[0]] for r in rows])
    ai = np.array([idx[r[1]] for r in rows])
    hs = np.array([float(r[2]) for r in rows])
    as_ = np.array([float(r[3]) for r in rows])
    days = np.array([max(0.0, (ref_date - r[4]).total_seconds() / 86400.0) for r in rows])
    w = np.exp(-xi * days)

    # params: [mu, gamma, att_0..att_{n-1}, def_0..def_{n-1}]
    def unpack(p):
        return p[0], p[1], p[2:2 + n], p[2 + n:2 + 2 * n]

    def nll_grad(p):
        mu, gam, att, dfn = unpack(p)
        log_lh = mu + att[hi] - dfn[ai] + gam
        log_la = mu + att[ai] - dfn[hi]
        lh = np.exp(np.clip(log_lh, -7, 4))
        la = np.exp(np.clip(log_la, -7, 4))
        nll = float(np.sum(w * ((lh - hs * log_lh) + (la - as_ * log_la)))
                    + _RIDGE * (np.sum(att ** 2) + np.sum(dfn ** 2)))
        rh = w * (lh - hs)    # ∂/∂log_lh
        ra = w * (la - as_)   # ∂/∂log_la
        g = np.zeros_like(p)
        g[0] = float(np.sum(rh + ra))
        g[1] = float(np.sum(rh))
        g_att = np.bincount(hi, weights=rh, minlength=n) + np.bincount(ai, weights=ra, minlength=n)
        g_def = -(np.bincount(ai, weights=rh, minlength=n) + np.bincount(hi, weights=ra, minlength=n))
        g[2:2 + n] = g_att + 2 * _RIDGE * att
        g[2 + n:] = g_def + 2 * _RIDGE * dfn
        return nll, g

    x0 = np.zeros(2 + 2 * n)
    x0[0] = math.log(max(0.5, float(np.average((hs + as_) / 2.0, weights=w))))
    x0[1] = 0.25
    res = minimize(nll_grad, x0, jac=True, method="L-BFGS-B",
                   options={"maxiter": 200, "ftol": 1e-7})
    if not res.success and res.status != 1:  # status 1 = maxiter (hasil tetap usable)
        logger.warning(f"[DCR] fit not converged: {res.message}")

    mu, gam, att, dfn = unpack(res.x)
    # center att/def → absorb ke mu (λ identik, rating interpretable)
    a_mean, d_mean = float(att.mean()), float(dfn.mean())
    mu = float(mu + a_mean - d_mean)
    att = att - a_mean
    dfn = dfn - d_mean
    return {
        "teams": {t: (float(att[idx[t]]), float(dfn[idx[t]])) for t in teams},
        "mu": mu, "home_adv": float(gam), "n_matches": len(rows),
    }


def lambdas_from_ratings(fit: dict, home: str, away: str) -> tuple[float, float] | None:
    th, ta = fit["teams"].get(home), fit["teams"].get(away)
    if th is None or ta is None:
        return None
    lh = math.exp(fit["mu"] + th[0] - ta[1] + fit["home_adv"])
    la = math.exp(fit["mu"] + ta[0] - th[1])
    return round(lh, 3), round(la, 3)


def _season_window(league: str, cutoff: datetime):
    """Window musim yang MEMUAT cutoff (bukan musim hari ini — penting backtest)."""
    try:
        from backend.scraper.espn import _CALENDAR_YEAR_LEAGUES
        calendar = league in _CALENDAR_YEAR_LEAGUES
    except Exception:
        calendar = False
    y = cutoff.year
    if calendar:
        return datetime(y, 1, 1), datetime(y, 12, 31, 23, 59, 59)
    if cutoff.month >= 7:
        return datetime(y, 7, 1), datetime(y + 1, 6, 30, 23, 59, 59)
    return datetime(y - 1, 7, 1), datetime(y, 6, 30, 23, 59, 59)


def get_dc_lambdas(db, league: str, home: str, away: str,
                   cutoff: datetime) -> tuple[float, float, dict] | None:
    """λ opponent-adjusted untuk satu match. Fit di-cache per (league, cutoff-date).

    Return (λ_home, λ_away, meta) atau None bila data kurang / tim tak cukup tampil.
    """
    from backend.models.database import Match

    key = (league, cutoff.strftime("%Y-%m-%d"))
    if key in _cache:
        fit = _cache[key]
    else:
        lo, _ = _season_window(league, cutoff)
        ms = db.query(Match).filter(
            Match.league == league, Match.status == "finished",
            Match.home_score.isnot(None), Match.away_score.isnot(None),
            Match.match_date < cutoff, Match.match_date >= lo,
        ).all()
        rows = []
        for m in ms:
            try:
                rows.append((m.home_team, m.away_team, int(m.home_score), int(m.away_score), m.match_date))
            except (TypeError, ValueError):
                continue
        fit = fit_dc_ratings(rows, ref_date=cutoff) if len(rows) >= _MIN_MATCHES else None
        if len(_cache) >= _CACHE_MAX:
            _cache.pop(next(iter(_cache)))
        _cache[key] = fit

    if not fit:
        return None
    apps = {}
    for t in (home, away):
        if t not in fit["teams"]:
            return None
    # appearance gate: hitung dari fit (att/def ter-shrink ridge kalau minim data,
    # tapi tetap gate eksplisit biar tim baru/promosi tidak dipaksakan)
    from backend.models.database import Match as _M
    lo, _ = _season_window(league, cutoff)
    for t in (home, away):
        c = db.query(_M).filter(
            _M.league == league, _M.status == "finished", _M.home_score.isnot(None),
            _M.match_date < cutoff, _M.match_date >= lo,
            (_M.home_team == t) | (_M.away_team == t),
        ).count()
        apps[t] = c
        if c < _MIN_TEAM_APPS:
            return None

    lam = lambdas_from_ratings(fit, home, away)
    if not lam:
        return None
    meta = {"n_matches": fit["n_matches"], "home_adv": round(fit["home_adv"], 3),
            "mu": round(fit["mu"], 3), "apps": apps}
    return lam[0], lam[1], meta
