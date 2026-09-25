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
# Plafon rasio dc/base. Diketatkan 2.0 → 1.5 (audit 2026-09-25): pada w=0.5,
# cap 2.0 menyisakan lompatan blended ≤1.5×base yang di match 49006 jatuh di
# sisi salah (λ away 1.201→1.802 → 1X2 bergeser ke Away, Ulsan kalah 1-2).
# Cap 1.5 memangkas ceiling blended ke 1.25×base.
_DC_GUARD_RATIO_MIN = float(os.getenv("DC_GUARD_RATIO_MIN", "0.5"))
_DC_GUARD_RATIO_MAX = float(os.getenv("DC_GUARD_RATIO_MAX", "1.5"))
_DC_GUARD_TOTAL_MAX = 5.0

# ── Gate kewajaran fit (audit 2026-09-25) ─────────────────────────────────────
# Fit DC pada sampel tidak-lengkap/bias menghasilkan rating & home_adv palsu.
# Kasus nyata K League 1 2026: 97 laga vs ~180 (standings), |home−away| per tim
# sampai 7 (musim lengkap ≤2), home_adv −0.13 (musim normal positif) → λ away
# 2.732 → 1X2 bergeser ke Away yang kalah. Fit yang gagal gate → λ legacy.
DC_MAX_SCHEDULE_IMBALANCE: int = int(os.getenv("DC_MAX_SCHEDULE_IMBALANCE", "3"))
DC_HOME_ADV_MIN: float = float(os.getenv("DC_HOME_ADV_MIN", "-0.10"))
DC_HOME_ADV_MAX: float = float(os.getenv("DC_HOME_ADV_MAX", "0.80"))
DC_MIN_COMPLETENESS: float = float(os.getenv("DC_MIN_COMPLETENESS", "0.70"))
# Gate HA hanya bermakna bila sampel cukup: pada window kecil (mis. Eredivisie awal
# musim 53 laga/18 tim ≈ 3/tim) estimasi home_adv noisy → jangan tolak fit karenanya.
DC_HOME_ADV_MIN_PER_TEAM: float = float(os.getenv("DC_HOME_ADV_MIN_PER_TEAM", "8"))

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
    candidate requires eight appearances, limits each DC/base ratio to
    `DC_GUARD_RATIO_MIN`–`DC_GUARD_RATIO_MAX` (default 0.5–1.5), ramps the
    configured weight from four to twelve appearances, and caps the resulting
    total λ at five goals.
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


def schedule_imbalance(rows: list[tuple]) -> int:
    """Max |home_apps − away_apps| across teams (0 = perfectly balanced).

    Double round-robin lengkap → ≤2. Nilai besar = fixtures hilang / misassign,
    yang membingungkan parameter home_adv liga-wide (fit melihat "home" dari
    jadwal yang timpang, bukan dari keunggulan tuan rumah).
    """
    from collections import Counter
    home, away = Counter(), Counter()
    for r in rows:
        home[r[0]] += 1
        away[r[1]] += 1
    devs = [abs(home[t] - away[t]) for t in set(home) | set(away)]
    return max(devs) if devs else 0


def validate_dc_fit(
    fit: dict | None,
    rows: list[tuple],
    *,
    expected_matches: float | None = None,
) -> tuple[bool, str]:
    """Guard kewajaran fit DC. Return (ok, reason); ok=False → pakai λ legacy.

    Tiga gerbang independen (audit 2026-09-25), mana pun gagal → tolak:
      1. keseimbangan jadwal  → SCHEDULE_IMBALANCE
      2. home_adv di rentang   → HOME_ADV_OUT_OF_RANGE
      3. kelengkapan musim     → INCOMPLETE (bila `expected_matches` tersedia)
    """
    if fit is None:
        return False, "NO_FIT"
    dev = schedule_imbalance(rows)
    if dev > DC_MAX_SCHEDULE_IMBALANCE:
        return False, f"SCHEDULE_IMBALANCE(max|H-A|={dev}>{DC_MAX_SCHEDULE_IMBALANCE})"
    ha = float(fit["home_adv"])
    n_teams = max(1, len(fit.get("teams") or {}))
    per_team = fit["n_matches"] / n_teams
    if per_team >= DC_HOME_ADV_MIN_PER_TEAM and not (DC_HOME_ADV_MIN <= ha <= DC_HOME_ADV_MAX):
        return False, (
            f"HOME_ADV_OUT_OF_RANGE({ha:+.3f} not in "
            f"[{DC_HOME_ADV_MIN},{DC_HOME_ADV_MAX}])"
        )
    if expected_matches and expected_matches > 0:
        ratio = fit["n_matches"] / float(expected_matches)
        if ratio < DC_MIN_COMPLETENESS:
            return False, (
                f"INCOMPLETE({fit['n_matches']}/{expected_matches:.0f}="
                f"{ratio:.2f}<{DC_MIN_COMPLETENESS})"
            )
    return True, "OK"


def _expected_season_matches(
    db, league: str, n_teams: int, cutoff: datetime, lo: datetime | None = None,
) -> float | None:
    """Perkiraan total laga musim dari standings PIT (lo <= updated_at <= cutoff).

    `lo` = awal window musim. WAJIB dibatasi ke window agar snapshot musim LALU
    (mis. La Liga 2025-2026 matches_played=38) tak tercampur dan memicu
    INCOMPLETE palsu saat musim baru baru berjalan. Median (robust) × n_teams / 2.
    None bila tak ada snapshot dalam window → gate kelengkapan dilewati.
    """
    from backend.models.database import Standing
    q = db.query(Standing.matches_played).filter(
        Standing.league == league,
        Standing.updated_at <= cutoff,
        Standing.matches_played.isnot(None),
    )
    if lo is not None:
        q = q.filter(Standing.updated_at >= lo)
    rows = q.all()
    mps = sorted(int(r[0]) for r in rows if r[0])
    if not mps:
        return None
    median = mps[len(mps) // 2]
    return median * n_teams / 2.0 if median > 0 else None


def _team_tokens(name: str) -> frozenset:
    from backend.services.team_identity_service import normalize_team_name
    return frozenset(normalize_team_name(name).split())


def build_identity_merge(names) -> dict[str, str]:
    """Map raw team name → canonical identity key, menyatukan varian dalam satu liga.

    Dua sinyal deterministik (tanpa skor fuzzy):
      1. normalized-equality — aksen/tanda baca/kapital (mis. 'FK Crvena zvezda'
         vs 'FK Crvena Zvezda', 'Bournemouth' vs 'AFC Bournemouth').
      2. token-subset containment — himpunan token yang lebih pendek ⊆ yang
         lebih panjang (mis. {1,fc,heidenheim} ⊆ {1,fc,heidenheim,1846},
         {werder,bremen} ⊆ {sv,werder,bremen}); menyatukan "1. FC Heidenheim"
         vs "1. FC Heidenheim 1846", "SV Werder Bremen" vs "Werder Bremen".

    Varian yang TAK bisa disatukan string-wise (mis. 'Bayern Munich' vs
    'FC Bayern München', '1. FC Köln' vs 'FC Cologne') butuh DATA alias — itu
    merge identitas, bukan normalisasi string; gate fit (`validate_dc_fit`)
    tetap menolak liga seperti itu supaya fit tak dibangun di atas identitas
    terbelah. Key = nama ter-normalisasi dari representatif terpendek.
    """
    from backend.services.team_identity_service import normalize_team_name
    uniq = sorted({n for n in names if n}, key=lambda n: (len(_team_tokens(n)) or 999, n))
    parent = {n: n for n in uniq}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(uniq):
        ta = _team_tokens(a)
        if not ta:
            continue
        for b in uniq[i + 1:]:
            tb = _team_tokens(b)
            if tb and (ta <= tb or tb <= ta):
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[rb] = ra
    return {n: normalize_team_name(find(n)) for n in uniq}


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


def _resolve_key(db, lookup: dict, nm_map: dict, name: str) -> str:
    """Nama tim → key fit. Prioritas: key dari window, lalu canonical-id (identity
    service), lalu nama ter-normalisasi."""
    k = lookup.get(name)
    if k is not None:
        return k
    try:
        from backend.services.team_identity_service import TeamIdentityService
        cid = TeamIdentityService(db).best_canonical_id_for_name(name)
        if cid:
            return f"cid:{cid}"
    except Exception:
        pass
    from backend.services.team_identity_service import normalize_team_name
    return f"nm:{nm_map.get(name, normalize_team_name(name))}"


def get_dc_lambdas(db, league: str, home: str, away: str,
                   cutoff: datetime) -> tuple[float, float, dict] | None:
    """λ opponent-adjusted untuk satu match. Fit di-cache per (league, cutoff-date).

    Tim di-key lewat `canonical_team_id` match (identitas kanonik), fallback ke
    normalisasi nama (`build_identity_merge`) untuk baris tanpa id. Ini menyatukan
    varian identitas (mis. 'FC Bayern München' vs 'Bayern Munich') setelah migrasi
    merge canonical. Return (λ_home, λ_away, meta) atau None bila data kurang /
    tim tak cukup tampil / fit gagal gate kewajaran.
    """
    from backend.models.database import Match
    from backend.services.team_identity_service import normalize_team_name

    key = (league, cutoff.strftime("%Y-%m-%d"))
    cached = _cache.get(key)
    if cached is not None:
        fit, lookup, nm_map, apps_by_key = cached
    else:
        lo, _ = _season_window(league, cutoff)
        ms = db.query(Match).filter(
            Match.league == league, Match.status == "finished",
            Match.home_score.isnot(None), Match.away_score.isnot(None),
            Match.match_date < cutoff, Match.match_date >= lo,
        ).all()
        nm_map = build_identity_merge(
            [m.home_team for m in ms] + [m.away_team for m in ms]
        )

        def _row_key(name: str, cid) -> str:
            if cid:
                return f"cid:{cid}"
            return f"nm:{nm_map.get(name, normalize_team_name(name))}"

        rows: list[tuple] = []
        seen: set = set()
        apps_by_key: dict[str, int] = {}
        lookup: dict[str, str] = {}
        for m in ms:
            try:
                hs, as_ = int(m.home_score), int(m.away_score)
            except (TypeError, ValueError):
                continue
            kh = _row_key(m.home_team, m.home_canonical_team_id)
            ka = _row_key(m.away_team, m.away_canonical_team_id)
            lookup[m.home_team] = kh
            lookup[m.away_team] = ka
            apps_by_key[kh] = apps_by_key.get(kh, 0) + 1
            apps_by_key[ka] = apps_by_key.get(ka, 0) + 1
            # dedupe fixture yang sama setelah normalisasi/penyatuan identitas.
            fp = (kh, ka, m.match_date.date() if m.match_date else None)
            if fp in seen:
                continue
            seen.add(fp)
            rows.append((kh, ka, hs, as_, m.match_date))
        fit = fit_dc_ratings(rows, ref_date=cutoff) if len(rows) >= _MIN_MATCHES else None
        if fit is not None:
            _expected = _expected_season_matches(db, league, len(fit["teams"]), cutoff, lo)
            _ok, _reason = validate_dc_fit(fit, rows, expected_matches=_expected)
            if not _ok:
                logger.warning(
                    "[DCR] fit %s @%s DITOLAK: %s → λ legacy (DC off utk match ini)",
                    league, cutoff.date(), _reason,
                )
                fit = None
        if len(_cache) >= _CACHE_MAX:
            _cache.pop(next(iter(_cache)))
        _cache[key] = (fit, lookup, nm_map, apps_by_key)

    if not fit:
        return None

    kh = _resolve_key(db, lookup, nm_map, home)
    ka = _resolve_key(db, lookup, nm_map, away)
    if kh not in fit["teams"] or ka not in fit["teams"]:
        return None
    # appearance gate: hitung dari baris window (bukan dari fit) — tim baru/promosi
    # dengan sedikit penampilan tak dipaksakan.
    apps = {home: apps_by_key.get(kh, 0), away: apps_by_key.get(ka, 0)}
    if apps[home] < _MIN_TEAM_APPS or apps[away] < _MIN_TEAM_APPS:
        return None

    lam = lambdas_from_ratings(fit, kh, ka)
    if not lam:
        return None
    meta = {"n_matches": fit["n_matches"], "home_adv": round(fit["home_adv"], 3),
            "mu": round(fit["mu"], 3), "apps": apps}
    return lam[0], lam[1], meta
