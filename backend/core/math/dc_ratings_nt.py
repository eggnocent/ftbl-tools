"""
FASE 1 — Data layer untuk rating opponent-adjusted National Team.

Masalah yang dipecahkan (lihat audit match 15768 Canada vs Bosnia): λ NT sekarang
= rata-rata gol mentah tanpa koreksi kekuatan lawan. Tim dari konfederasi kuat
(UEFA) keliatan unggul lawan tim konfederasi lemah (CONCACAF) hanya karena gol
mentah-nya lebih tinggi — padahal lawan-nya beda kelas. Strength-of-schedule
absen (Marttinen 2001).

Modul ini TIDAK mem-fit rating (itu Fase 2). Tugasnya menyusun POOL match NT
lintas-kompetisi & lintas-konfederasi jadi rows bersih siap-MLE, plus metadata
yang dibutuhkan MLE NT-aware: bobot kompetisi, flag neutral-venue, konfederasi
tiap tim. Konektivitas graf sudah diverifikasi (265 jembatan lintas-konfederasi,
10/10 pasangan konfederasi terhubung → skala antar-konfederasi identifiable).

Keputusan desain kunci (dari scoping):
- Friendly weight = 0.35 NONZERO (BUKAN 0 spt recompute_nt_stats). Friendly =
  798 match, mayoritas jembatan lintas-konfederasi. Nol-kan = putus konektivitas.
- Neutral venue (turnamen single-host) → MLE harus matikan home_adv di sini.
  Tabel matches tak punya kolom neutral → derive dari nama liga.
- Pool PENUH + time-decay, BUKAN last-5. Last-5 mayoritas intra-konfederasi →
  buang jembatan → graf pecah. Recency dihormati lewat ξ (Fase 2), bukan cliff.
"""
import logging
import math
import os
from datetime import datetime

logger = logging.getLogger(__name__)

# ── Hiperparameter MLE NT (env-tunable utk sweep Fase 3) ─────────────────────
# Time-decay lebih lambat dari liga (DC_XI=0.004, half-life ~173hr): NT main
# ~10-12 game/thn, squad berubah pelan → 0.0015 ≈ half-life ~462hr (~1.5thn).
DC_XI_NT: float = float(os.getenv("DC_XI_NT", "0.0015"))
# Prior global (identifiability, anchor mean→0). Sama skala ridge liga.
_RHO_GLOBAL_NT: float = float(os.getenv("DC_RHO_GLOBAL_NT", "5e-3"))
# Prior hierarkis: kekuatan shrink att/def → mean konfederasi. Default 0.0:
# Fase 3 (1014 match) menunjukkan prior TAK menambah vs unified MLE (B≈C);
# appearance gate yang tangani tim tipis. Env-tunable utk eksperimen lanjutan.
_RHO_CONF_NT: float = float(os.getenv("DC_RHO_CONF_NT", "0.0"))
_MIN_MATCHES_NT = 200    # pool NT ~2600 → longgar
_MIN_TEAM_APPS_NT = 3    # tim diprediksi harus tampil ≥3× di pool

# Blend λ_nt vs λ existing (NT path). Default 0.75 dari blend-sweep PIT Fase 3-4
# (1014 match NT 2025-26, leak-free): w=0.75 menang akurasi di SEMUA stratum +
# terbaik lintas-konfederasi (53.5% vs raw 35.1%, log-loss 0.984 vs 1.170).
# Log-loss overall kalah tipis vs w=1.0 (0.870 vs 0.863) tapi 0.75 simpan 25%
# sinyal raw (robust, mirror filosofi blend liga DC_RATINGS_WEIGHT=0.5).
# rho_conf=0 (prior hierarkis tak menambah; appearance gate yg tangani tim tipis).
# Runtime-settable: POST /api/eval/toggle?dc_nt_weight=
DC_NT_WEIGHT: float = float(os.getenv("DC_NT_WEIGHT", "0.75"))

_nt_cache: dict = {}     # {cutoff_date_iso: fit_result | None}
_NT_CACHE_MAX = 64

# ── Kompetisi NT (nama liga persis di tabel matches) ─────────────────────────
_NT_LEAGUES: set[str] = {
    "FIFA Friendlies", "FIFA World Cup",
    "UEFA Nations League", "CONCACAF Nations League",
    "UEFA WC Qualifiers", "CAF WC Qualifiers", "AFC WC Qualifiers",
    "CONCACAF WC Qualifiers", "CONMEBOL WC Qualifiers", "OFC WC Qualifiers",
    "EURO", "Copa America", "Africa Cup of Nations", "AFC Asian Cup",
}

# Turnamen single-host → mayoritas match di venue netral utk KEDUA tim.
# MLE NT (Fase 2) men-nol-kan home_adv utk match dari liga ini. (Host-nation
# advantage = refinement Fase 2+; mayoritas laga turnamen netral utk dua-duanya.)
_NEUTRAL_LEAGUES: set[str] = {
    "FIFA World Cup", "EURO", "Copa America",
    "Africa Cup of Nations", "AFC Asian Cup",
}

# Bobot pentingnya kompetisi (bias-variance: stakes tinggi = sinyal bersih).
# Friendly 0.35 = JEMBATAN, jangan 0. Nations League 0.75 (stakes menengah).
_COMP_WEIGHT_NT: dict[str, float] = {
    "FIFA World Cup": 1.0, "EURO": 1.0, "Copa America": 1.0,
    "Africa Cup of Nations": 1.0, "AFC Asian Cup": 1.0,
    "UEFA WC Qualifiers": 1.0, "CAF WC Qualifiers": 1.0,
    "AFC WC Qualifiers": 1.0, "CONCACAF WC Qualifiers": 1.0,
    "CONMEBOL WC Qualifiers": 1.0, "OFC WC Qualifiers": 1.0,
    "UEFA Nations League": 0.75, "CONCACAF Nations League": 0.75,
    "FIFA Friendlies": 0.35,
}

# ── Peta konfederasi (dasar prior hierarkis Fase 2) ──────────────────────────
# Menutup 218 tim di pool NT. Key = nama ESPN apa adanya; lookup di-normalisasi
# via team_alias agar varian ejaan ("USA"/"United States") resolve.
_UEFA = {
    "Netherlands", "France", "Spain", "Croatia", "England", "Germany",
    "Switzerland", "Portugal", "Denmark", "Serbia", "Italy", "Belgium",
    "Türkiye", "Turkiye", "Poland", "Romania", "Slovakia", "Ukraine",
    "Slovenia", "Czechia", "Albania", "Austria", "Scotland", "Wales",
    "Kazakhstan", "Hungary", "Republic of Ireland", "Sweden", "Andorra",
    "Georgia", "North Macedonia", "Northern Ireland", "Cyprus", "Liechtenstein",
    "Moldova", "Norway", "Montenegro", "Gibraltar", "Bulgaria", "Belarus",
    "Azerbaijan", "Armenia", "Kosovo", "Finland", "Luxembourg", "Iceland",
    "Malta", "Greece", "Russia", "San Marino", "Faroe Islands", "Israel",
    "Bosnia and Herzegovina", "Bosnia-Herzegovina", "Latvia", "Lithuania", "Estonia",
}
_CONMEBOL = {
    "Argentina", "Brazil", "Ecuador", "Uruguay", "Colombia", "Bolivia",
    "Venezuela", "Chile", "Paraguay", "Peru",
}
_CONCACAF = {
    "Panama", "United States", "USA", "Mexico", "Jamaica",
    "Trinidad and Tobago", "Canada", "Guatemala", "Costa Rica", "Nicaragua",
    "El Salvador", "St. Vincent and the Grenadines", "Dominican Republic",
    "Honduras", "Bermuda", "Haiti", "Grenada", "Guyana", "Puerto Rico",
    "Belize", "Cuba", "St. Kitts and Nevis", "Anguilla", "Curacao", "Barbados",
    "Suriname", "British Virgin Islands", "Antigua and Barbuda", "Aruba",
    "St. Lucia", "Bahamas", "Cayman Islands", "Dominica", "Montserrat",
    "Sint Maarten", "Bonaire", "French Guiana", "St. Martin",
    "US Virgin Islands", "Guadeloupe", "Turks and Caicos Islands", "Martinique",
    "Curaçao",  # varian cedilla (selain "Curacao")
}
_CAF = {
    "Morocco", "Senegal", "Nigeria", "Tunisia", "Tanzania", "Kenya",
    "Ivory Coast", "Ghana", "Congo DR", "Burkina Faso", "Guinea",
    "South Africa", "Equatorial Guinea", "Cape Verde", "Algeria", "Cameroon",
    "Egypt", "Angola", "Uganda", "Zambia", "Mauritania", "Mozambique", "Mali",
    "Niger", "Sudan", "Zimbabwe", "Burundi", "Lesotho", "Namibia", "Rwanda",
    "Gambia", "Gabon", "Comoros", "Libya", "Guinea-Bissau", "Botswana", "Togo",
    "Madagascar", "Malawi", "Benin", "Central African Republic", "Ethiopia",
    "Liberia", "Chad", "Sierra Leone", "Congo", "Somalia", "Djibouti",
    "Mauritius", "Eritrea", "Eswatini", "Seychelles", "Sao Tome and Principe",
    "South Sudan",
}
_AFC = {
    "Qatar", "Saudi Arabia", "Australia", "Jordan", "South Korea", "Japan",
    "Indonesia", "IR Iran", "Iran", "Oman", "United Arab Emirates", "UAE",
    "Uzbekistan", "Bahrain", "Iraq", "Kuwait", "Hong Kong", "Palestine",
    "China", "China PR", "Kyrgyz Republic", "Thailand", "Lebanon",
    "Bangladesh", "Singapore", "Malaysia", "North Korea", "Tajikistan",
    "Syria", "India", "Myanmar", "Nepal", "Vietnam", "Cambodia", "Sri Lanka",
    "Afghanistan", "Chinese Taipei", "Pakistan", "Yemen", "Philippines",
    "Maldives", "Guam", "Bhutan", "Brunei Darussalam", "Mongolia",
    "Turkmenistan", "Macau", "Northern Mariana Islands", "Timor-Leste", "Laos",
}
_OFC = {
    "New Zealand", "Solomon Islands", "Fiji", "Vanuatu", "Papua New Guinea",
    "New Caledonia", "American Samoa", "Tahiti", "Cook Islands", "Samoa", "Tonga",
}

_CONFEDERATION: dict[str, str] = {}
for _conf_name, _members in (("UEFA", _UEFA), ("CONMEBOL", _CONMEBOL),
                             ("CONCACAF", _CONCACAF), ("CAF", _CAF),
                             ("AFC", _AFC), ("OFC", _OFC)):
    for _t in _members:
        _CONFEDERATION[_t] = _conf_name


def _canon(name: str) -> str:
    """Identitas node tim ter-normalisasi (collapse varian ejaan ke satu node).
    Pool log punya "Bosnia-Herzegovina" (2 match) + "Bosnia and Herzegovina" (25)
    + "IR Iran"/"Iran" → tanpa normalisasi, data tim terpecah → gate appearance
    keliru menolak. team_alias._norm map varian ke kanonik ("bosnia"/"iran")."""
    try:
        from backend.scraper.team_alias import _norm
        return _norm(name)
    except Exception:
        return (name or "").lower().strip()


def confederation_of(team: str) -> str | None:
    """Konfederasi tim (UEFA/CONMEBOL/CONCACAF/CAF/AFC/OFC) atau None bila
    tak terpetakan (minnow non-FIFA spt Zanzibar → fallback mean global di Fase 2)."""
    if not team:
        return None
    if team in _CONFEDERATION:
        return _CONFEDERATION[team]
    # coba normalisasi alias (USA↔United States, Türkiye↔Turkiye, dll)
    try:
        from backend.scraper.team_alias import _norm
        n = _norm(team)
        for k, v in _CONFEDERATION.items():
            if _norm(k) == n:
                return v
    except Exception:
        pass
    return None


def load_nt_rows(db, cutoff: datetime | None = None) -> list[dict]:
    """Susun pool match NT selesai jadi rows ber-metadata, siap MLE Fase 2.

    cutoff: kalau diberi, HANYA match `match_date < cutoff` (leak-free; aturan
    sama produksi & backtest — cutoff = match_date saat predict).

    Return list of dict:
      home, away, home_goals, away_goals, date, league,
      weight (comp importance), is_neutral (bool),
      home_conf, away_conf (konfederasi atau None)
    """
    from backend.models.database import Match

    q = db.query(Match).filter(
        Match.league.in_(list(_NT_LEAGUES)),
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
        Match.match_date.isnot(None),
    )
    if cutoff is not None:
        q = q.filter(Match.match_date < cutoff)

    rows = []
    for m in q.all():
        rows.append({
            # node ter-normalisasi (anti-fragmentasi ejaan); conf dari nama raw
            "home": _canon(m.home_team), "away": _canon(m.away_team),
            "home_goals": int(m.home_score), "away_goals": int(m.away_score),
            "date": m.match_date, "league": m.league,
            "weight": _COMP_WEIGHT_NT.get(m.league, 0.5),
            "is_neutral": m.league in _NEUTRAL_LEAGUES,
            "home_conf": confederation_of(m.home_team),
            "away_conf": confederation_of(m.away_team),
        })
    return rows


def pool_report(db, cutoff: datetime | None = None) -> dict:
    """Diagnostik konektivitas pool (validasi Fase 1) — bukan untuk produksi.

    Cek: total match, tim, jembatan lintas-konfederasi per pasangan, tim unmapped,
    apakah graf konfederasi terhubung penuh (syarat skala identifiable)."""
    from collections import Counter
    from itertools import combinations

    rows = load_nt_rows(db, cutoff)
    teams = {r["home"] for r in rows} | {r["away"] for r in rows}
    unmapped = sorted(t for t in teams if confederation_of(t) is None)

    bridges: Counter = Counter()
    intra = 0
    for r in rows:
        hc, ac = r["home_conf"], r["away_conf"]
        if hc is None or ac is None:
            continue
        if hc == ac:
            intra += 1
        else:
            bridges[tuple(sorted([hc, ac]))] += 1

    confs = {c for r in rows for c in (r["home_conf"], r["away_conf"]) if c}
    all_pairs = set(map(lambda p: tuple(sorted(p)), combinations(confs, 2)))
    missing_pairs = all_pairs - set(bridges.keys())

    return {
        "n_matches": len(rows),
        "n_teams": len(teams),
        "n_unmapped": len(unmapped),
        "unmapped_sample": unmapped[:20],
        "intra_confederation": intra,
        "cross_confederation": sum(bridges.values()),
        "bridges": dict(sorted(bridges.items(), key=lambda x: -x[1])),
        "confederations": sorted(confs),
        "fully_connected": len(missing_pairs) == 0,
        "missing_pairs": sorted(missing_pairs),
    }


# ── FASE 2: MLE NT-aware ──────────────────────────────────────────────────────

def fit_nt_ratings(rows: list[dict], xi: float = DC_XI_NT,
                   ref_date: datetime | None = None,
                   rho_global: float = _RHO_GLOBAL_NT,
                   rho_conf: float = _RHO_CONF_NT) -> dict | None:
    """Fit att/def/home_adv NT via Poisson MLE dgn 3 adaptasi NT vs versi liga:

      1. Neutral venue  — home_adv γ HANYA utk match non-neutral (turnamen
         single-host: kedua tim tanpa keunggulan tuan rumah).
      2. Comp weight    — w = comp_weight × exp(−ξ·days) (friendly bobot 0.35).
      3. Prior hierarkis — att/def shrink ke MEAN KONFEDERASI (bukan 0). Tim
         tipis ditarik ke rata-rata konfederasinya (Bosnia→UEFA), bukan ke nol.

    rows: list dict dari load_nt_rows(). Return {teams, mu, home_adv, conf_means,
    n_matches} atau None bila data kurang.
    """
    from scipy.optimize import minimize
    import numpy as np

    if len(rows) < _MIN_MATCHES_NT:
        return None
    teams = sorted({r["home"] for r in rows} | {r["away"] for r in rows})
    idx = {t: i for i, t in enumerate(teams)}
    n = len(teams)
    if ref_date is None:
        ref_date = max(r["date"] for r in rows)

    hi = np.array([idx[r["home"]] for r in rows])
    ai = np.array([idx[r["away"]] for r in rows])
    hs = np.array([float(r["home_goals"]) for r in rows])
    as_ = np.array([float(r["away_goals"]) for r in rows])
    days = np.array([max(0.0, (ref_date - r["date"]).total_seconds() / 86400.0) for r in rows])
    not_neutral = np.array([0.0 if r["is_neutral"] else 1.0 for r in rows])
    w = np.array([r["weight"] for r in rows]) * np.exp(-xi * days)

    # Grup konfederasi per-tim (unmapped → singleton: confmean = att sendiri →
    # penalti konfederasi 0, hanya kena ridge global).
    team_conf = {}
    for r in rows:
        team_conf[r["home"]] = r["home_conf"]
        team_conf[r["away"]] = r["away_conf"]
    labels = [team_conf.get(t) or f"_solo_{i}" for i, t in enumerate(teams)]
    uniq = {lab: g for g, lab in enumerate(sorted(set(labels)))}
    gid = np.array([uniq[lab] for lab in labels])
    ng = len(uniq)
    gcount = np.bincount(gid, minlength=ng).astype(float)

    def _conf_mean(vec):
        gsum = np.bincount(gid, weights=vec, minlength=ng)
        return (gsum / gcount)[gid]   # mean konfederasi di-broadcast ke tiap tim

    def unpack(p):
        return p[0], p[1], p[2:2 + n], p[2 + n:2 + 2 * n]

    def nll_grad(p):
        mu, gam, att, dfn = unpack(p)
        log_lh = mu + att[hi] - dfn[ai] + gam * not_neutral
        log_la = mu + att[ai] - dfn[hi]
        lh = np.exp(np.clip(log_lh, -7, 4))
        la = np.exp(np.clip(log_la, -7, 4))
        att_dev = att - _conf_mean(att)
        dfn_dev = dfn - _conf_mean(dfn)
        nll = float(np.sum(w * ((lh - hs * log_lh) + (la - as_ * log_la)))
                    + rho_global * (np.sum(att ** 2) + np.sum(dfn ** 2))
                    + rho_conf * (np.sum(att_dev ** 2) + np.sum(dfn_dev ** 2)))
        rh = w * (lh - hs)
        ra = w * (la - as_)
        g = np.zeros_like(p)
        g[0] = float(np.sum(rh + ra))
        g[1] = float(np.sum(rh * not_neutral))   # γ hanya di log_lh non-neutral
        g_att = np.bincount(hi, weights=rh, minlength=n) + np.bincount(ai, weights=ra, minlength=n)
        g_def = -(np.bincount(ai, weights=rh, minlength=n) + np.bincount(hi, weights=ra, minlength=n))
        # grad penalti hierarkis: ∂Σ(att-confmean)²/∂att_k = 2·att_dev_k (suku
        # silang batal krn Σ deviasi=0 dlm konfederasi)
        g[2:2 + n] = g_att + 2 * rho_global * att + 2 * rho_conf * att_dev
        g[2 + n:] = g_def + 2 * rho_global * dfn + 2 * rho_conf * dfn_dev
        return nll, g

    x0 = np.zeros(2 + 2 * n)
    x0[0] = math.log(max(0.5, float(np.average((hs + as_) / 2.0, weights=w))))
    x0[1] = 0.20   # home_adv NT lebih kecil dari liga
    res = minimize(nll_grad, x0, jac=True, method="L-BFGS-B",
                   options={"maxiter": 300, "ftol": 1e-7})
    if not res.success and res.status != 1:
        logger.warning(f"[DCR-NT] fit not converged: {res.message}")

    mu, gam, att, dfn = unpack(res.x)
    a_mean, d_mean = float(att.mean()), float(dfn.mean())
    mu = float(mu + a_mean - d_mean)
    att = att - a_mean
    dfn = dfn - d_mean
    # mean konfederasi final (interpretable + cold-start fallback)
    conf_means = {}
    for lab, gI in uniq.items():
        if lab.startswith("_solo_"):
            continue
        m = gid == gI
        conf_means[lab] = (float(att[m].mean()), float(dfn[m].mean()))
    # jumlah tampil per tim (untuk appearance gate — minnow sampel-kecil tak
    # bisa di-rating; prior bukan obat, malah over-shrink tim sah kalau dinaikkan)
    apps = np.bincount(np.concatenate([hi, ai]), minlength=n)
    return {
        "teams": {t: (float(att[idx[t]]), float(dfn[idx[t]])) for t in teams},
        "apps": {t: int(apps[idx[t]]) for t in teams},
        "mu": mu, "home_adv": float(gam), "conf_means": conf_means,
        "n_matches": len(rows),
    }


def nt_lambdas_from_fit(fit: dict, home: str, away: str,
                        is_neutral: bool) -> tuple[float, float] | None:
    """λ NT opponent-adjusted. Cold-start: tim absen → fallback mean konfederasi
    (att=def=0 relatif konfederasi) bila konfederasinya dikenal, else None."""
    def _rating(team):
        if team in fit["teams"]:
            return fit["teams"][team]
        cm = fit.get("conf_means", {}).get(confederation_of(team) or "")
        return cm   # None bila konfederasi tak dikenal/absen di fit
    th, ta = _rating(home), _rating(away)
    if th is None or ta is None:
        return None
    g = 0.0 if is_neutral else fit["home_adv"]
    lh = math.exp(fit["mu"] + th[0] - ta[1] + g)
    la = math.exp(fit["mu"] + ta[0] - th[1])
    return round(lh, 3), round(la, 3)


def get_nt_lambdas(db, home: str, away: str, cutoff: datetime,
                   match_league: str | None = None) -> tuple[float, float, dict] | None:
    """λ NT untuk satu match. Fit di-cache per cutoff-date (pool NT = satu 'liga').
    Leak-free: hanya match < cutoff. Return (λ_home, λ_away, meta) atau None.

    match_league: kompetisi match yg diprediksi → is_neutral (turnamen host-tunggal
    dianggap netral; host-advantage = refinement berikutnya)."""
    key = cutoff.strftime("%Y-%m-%d")
    if key in _nt_cache:
        fit = _nt_cache[key]
    else:
        rows = load_nt_rows(db, cutoff)
        fit = fit_nt_ratings(rows, ref_date=cutoff) if len(rows) >= _MIN_MATCHES_NT else None
        if len(_nt_cache) >= _NT_CACHE_MAX:
            _nt_cache.pop(next(iter(_nt_cache)))
        _nt_cache[key] = fit
    if not fit:
        return None

    # normalisasi nama lookup agar align dgn node pool (anti-fragmentasi)
    home_c, away_c = _canon(home), _canon(away)
    # appearance gate: tim diprediksi harus tampil ≥_MIN_TEAM_APPS_NT di pool.
    # Minnow sampel-kecil (mis. American Samoa 1 match) → rating noise → serve
    # None, caller fallback ke λ raw. Cold-start (tim absen total) juga None
    # kecuali konfederasi dikenal (nt_lambdas_from_fit pakai conf_mean).
    _apps = fit.get("apps", {})
    for t in (home_c, away_c):
        if t in fit["teams"] and _apps.get(t, 0) < _MIN_TEAM_APPS_NT:
            return None
    is_neutral = bool(match_league in _NEUTRAL_LEAGUES) if match_league else False
    lam = nt_lambdas_from_fit(fit, home_c, away_c, is_neutral)
    if lam is None:
        return None
    # rating breakdown (att,def) + konfederasi → log: jelaskan KENAPA λ begini
    # (mis. CONMEBOL di-rate > CONCACAF krn opponent-adjustment, kasus 15769).
    _hr = fit["teams"].get(home_c) or fit.get("conf_means", {}).get(confederation_of(home) or "")
    _ar = fit["teams"].get(away_c) or fit.get("conf_means", {}).get(confederation_of(away) or "")
    meta = {"is_neutral": is_neutral,
            "home_apps": _apps.get(home_c, 0), "away_apps": _apps.get(away_c, 0),
            "home_in_fit": home_c in fit["teams"], "away_in_fit": away_c in fit["teams"],
            "home_rating": tuple(round(v, 3) for v in _hr) if _hr else None,
            "away_rating": tuple(round(v, 3) for v in _ar) if _ar else None,
            "home_conf": confederation_of(home), "away_conf": confederation_of(away),
            "mu": round(fit["mu"], 3), "home_adv": round(fit["home_adv"], 3),
            "n_matches": fit["n_matches"]}
    return lam[0], lam[1], meta
