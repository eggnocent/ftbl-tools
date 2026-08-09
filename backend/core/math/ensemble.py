import logging as _logging

from .poisson import _poisson_prob, _nb_prob, _nb_params, _dixon_coles_tau

_logger = _logging.getLogger(__name__)


def _compute_ensemble_markets(
    lam_home: float,
    lam_away: float,
    var_home: float | None = None,
    var_away: float | None = None,
    max_goals: int = 7,
    is_cup: bool = False,
    n_matches: int | None = None,
    is_nt: bool = False,
    match_league: str | None = None,
) -> dict:
    """
    Ensemble NegBinomial + Dixon-Coles (fallback ke Poisson+Dixon-Coles jika variance tidak ada).

    Weights:
    - League: 65% NB + 35% Poisson jika variance tersedia, 100% Poisson jika tidak.
    - Cup:    45% NB + 55% Poisson — variance dari liga domestik kurang relevan untuk knockout.
    - NT:     55% NB + 45% Poisson — compromise between league and cup (mixed group/knockout).
    Dixon-Coles correction diterapkan setelah ensemble untuk adjust low-scoring cells.

    n_matches: minimum matches kedua tim — jika < 10, NB dinonaktifkan (Marttinen 2001:
               variance estimate dari < 10 match tidak stabil, SE(var) ≈ var × √(2/(n-1))).
    is_nt: True untuk national team matches — uses intermediate NB weight and DC rho.
    """
    # 1. Build Poisson matrix
    poisson_matrix = {}
    for h in range(max_goals):
        for a in range(max_goals):
            poisson_matrix[(h, a)] = _poisson_prob(h, lam_home) * _poisson_prob(a, lam_away)

    # 2. Build NB matrix (atau fallback ke Poisson jika variance tidak cukup)
    nb_params_home = _nb_params(lam_home, var_home) if var_home else None
    nb_params_away = _nb_params(lam_away, var_away) if var_away else None

    use_nb = nb_params_home is not None and nb_params_away is not None
    if use_nb and n_matches is not None and n_matches < 10:
        use_nb = False
        _logger.debug(
            f"[Ensemble] NB disabled: n_matches={n_matches} < 10 "
            f"(variance estimate tidak stabil, Marttinen 2001)"
        )
    if use_nb:
        r_h, p_h = nb_params_home
        r_a, p_a = nb_params_away
        nb_matrix = {}
        for h in range(max_goals):
            for a in range(max_goals):
                nb_matrix[(h, a)] = _nb_prob(h, r_h, p_h) * _nb_prob(a, r_a, p_a)
        model_used = "NegBinomial+DixonColes"
    else:
        nb_matrix = poisson_matrix
        model_used = "Poisson+DixonColes"

    # 3. Ensemble matrix
    # NB weight dikontrol oleh NB_WEIGHT_LEAGUE/NB_WEIGHT_CUP/NB_WEIGHT_NT di config.py.
    from backend.core.config import (
        NB_WEIGHT_LEAGUE as _NB_LEAGUE, NB_WEIGHT_CUP as _NB_CUP,
        NB_WEIGHT_NT as _NB_NT, NB_WEIGHT_LOWDATA as _NB_LOWDATA,
    )
    # Path B: High-variance leagues (PL/Serie A/La Liga top-tier) butuh NB lebih dominan
    # untuk handle fat-tail goal distribution (single-player brilliance variance).
    # Wheatcroft 2020: top-tier elite leagues = Poisson assumption violated paling parah.
    _high_variance = {"Premier League", "Serie A", "La Liga"}
    # Low-data leagues: lower divisions tanpa xG quality. Variance estimate noisy →
    # NB weight diturunkan mendekati cup level. LLM tetap primary 1X2 source via Framework B.
    _low_data = {
        "Championship", "League One", "League Two",
        "2. Bundesliga", "Serie B", "Ligue 2", "La Liga 2",
    }
    if not use_nb:
        _nb_weight = 1.0
    elif is_nt:
        _nb_weight = _NB_NT
    elif is_cup:
        _nb_weight = _NB_CUP
    elif match_league in _high_variance:
        _nb_weight = min(0.80, _NB_LEAGUE + 0.15)  # default 0.65 → 0.80 untuk PL/SerieA/LaLiga
    elif match_league in _low_data:
        _nb_weight = _NB_LOWDATA  # default 0.45 — turun dari 0.65 untuk noisy variance
    else:
        _nb_weight = _NB_LEAGUE
    w_nb = _nb_weight
    w_po = 1.0 - w_nb
    ensemble = {}
    for key in poisson_matrix:
        ensemble[key] = w_po * poisson_matrix[key] + w_nb * nb_matrix[key]

    # 4. Apply Dixon-Coles correction ke low-scoring cells
    # Rho di-load dari dc_rho.json (di-fit via POST /api/dc/fit).
    # Fallback ke default dari config.py jika belum di-fit.
    try:
        from backend.core.math.dc_fit import load_dc_rho as _load_rho
        _rho_league, _rho_cup = _load_rho()
    except Exception:
        from backend.core.config import DC_RHO_DEFAULT, DC_RHO_CUP_DEFAULT
        _rho_league, _rho_cup = DC_RHO_DEFAULT, DC_RHO_CUP_DEFAULT
    if is_nt:
        from backend.core.config import DC_RHO_NT_DEFAULT
        _dc_rho = DC_RHO_NT_DEFAULT
    elif match_league:
        # Per-competition rho for UEFA club comps (UCL 16% draws → low rho)
        from backend.core.config import DC_RHO_UEFA_CLUB
        if match_league in DC_RHO_UEFA_CLUB:
            _dc_rho = DC_RHO_UEFA_CLUB[match_league]
        elif is_cup:
            _dc_rho = _rho_cup
        else:
            _dc_rho = _rho_league
    elif is_cup:
        _dc_rho = _rho_cup
    else:
        _dc_rho = _rho_league
    for (h, a) in list(ensemble.keys()):
        ensemble[(h, a)] *= _dixon_coles_tau(h, a, lam_home, lam_away, rho=_dc_rho)

    # [3] Cup: draw probability boost — disabled, terlalu agresif di sample test → regress 1x2/AH/EU
    # Data: draw boost 1.12 membalik Panathinaikos Home→Draw dan AH/EU ikut salah (4/5→2/5)
    # Simpan untuk referensi jika sample lebih besar menunjukkan manfaat:
    # if is_cup:
    #     _DRAW_BOOST = 1.06  # boost kecil saja jika ingin diaktifkan kembali
    #     for (h, a) in list(ensemble.keys()):
    #         if h == a:
    #             ensemble[(h, a)] *= _DRAW_BOOST

    # 5. Normalize agar sum = 1.0
    total = sum(ensemble.values())
    if total > 0:
        matrix = {k: v / total for k, v in ensemble.items()}
    else:
        matrix = ensemble

    # ── Compute markets dari corrected matrix ──

    p_home = sum(v for (h, a), v in matrix.items() if h > a)
    p_draw  = sum(v for (h, a), v in matrix.items() if h == a)
    p_away  = sum(v for (h, a), v in matrix.items() if h < a)
    p_btts  = sum(v for (h, a), v in matrix.items() if h >= 1 and a >= 1)
    # Dampen BTTS when lambda gap is large: dominant team more likely to keep clean sheet
    _lambda_gap = abs(lam_home - lam_away)
    if _lambda_gap > 2.0:
        _excess = _lambda_gap - 2.0
        _damp = max(0.75, 1.0 - (_excess / 0.5) * 0.05)
        p_btts = p_btts * _damp

    sorted_scores = sorted(matrix.items(), key=lambda x: x[1], reverse=True)
    top8 = [
        {"score": f"{h}-{a}", "prob_pct": round(p * 100, 2)}
        for (h, a), p in sorted_scores[:8]
    ]

    ou_table = {}
    for line in [0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5]:
        p_over = sum(v for (h, a), v in matrix.items() if h + a > line)
        ou_table[str(line)] = round(p_over * 100, 1)

    # ── Divos (2020) Intensity Smile Correction ─────────────────────────────────
    # Dari 25.464 pertandingan: distribusi skor sepakbola memiliki heavy tail vs
    # Poisson murni. Implied intensity market meningkat dengan strike K:
    #   K=0: λ_impl=0.0285 (baseline) → K=3: 0.0302 (+6%) → K=5: 0.0309 (+8.4%)
    #   K=7+: 0.0318 (+11.6%). Artinya Poisson underestimate P(Over) untuk high lines.
    # Saat NB digunakan (sudah menangani sebagian overdispersion), koreksi dikurangi 40%.
    # Hanya diterapkan untuk lines ≥ 2.5; lines lebih rendah tidak terpengaruh.
    # Toggle via SMILE_CORRECTION env var (default=1/True). Set 0 untuk disable saat validasi.
    from backend.core.config import SMILE_CORRECTION as _SMILE_ON
    _SMILE_OU = {2.5: 1.030, 3.0: 1.042, 3.5: 1.055, 4.0: 1.068, 4.5: 1.084, 5.0: 1.098, 5.5: 1.116}
    _smile_attenuation = 0.60 if use_nb else 1.0  # NB sudah menangani sebagian heavy tail
    for _ls, _cf in _SMILE_OU.items():
        _key = str(float(_ls))
        if _key in ou_table:
            _factor = (1.0 + (_cf - 1.0) * _smile_attenuation) if _SMILE_ON else 1.0
            ou_table[_key] = round(min(99.0, ou_table[_key] * _factor), 1)

    at_table = {}
    for line in [0.75, 1.25, 1.75, 2.25, 2.75, 3.25, 3.75, 4.25]:
        lo, hi = line - 0.25, line + 0.25
        p_lo = sum(v for (h, a), v in matrix.items() if h + a > lo)
        p_hi = sum(v for (h, a), v in matrix.items() if h + a > hi)
        at_table[str(line)] = round((p_lo + p_hi) / 2 * 100, 1)

    # Asian Total quarter lines juga di-correct untuk lines ≥ 2.75
    _SMILE_AT = {2.75: 1.024, 3.25: 1.047, 3.75: 1.062, 4.25: 1.076}
    for _ls, _cf in _SMILE_AT.items():
        _key = str(float(_ls))
        if _key in at_table:
            _factor = (1.0 + (_cf - 1.0) * _smile_attenuation) if _SMILE_ON else 1.0
            at_table[_key] = round(min(99.0, at_table[_key] * _factor), 1)

    eu_table = {}
    for line in [-2.5, -2.0, -1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5]:
        p = sum(v for (h, a), v in matrix.items() if h + line > a)
        eu_table[f"{line:+.1f}"] = round(p * 100, 1)

    ah_table = {}

    def _eff(l, m=matrix):
        p_win = sum(v for (h, a), v in m.items() if h + l > a)
        if abs(l - round(l)) < 1e-9:
            p_push = sum(v for (h, a), v in m.items() if abs(h + l - a) < 1e-9)
            return p_win + p_push * 0.5
        return p_win

    _AH_LINES = [
        -2.75, -2.50, -2.25, -2.00, -1.75, -1.50, -1.25, -1.00,
        -0.75, -0.50, -0.25,  0.00,
         0.25,  0.50,  0.75,  1.00,  1.25,  1.50,  1.75,  2.00,
         2.25,  2.50,  2.75,
    ]
    for line in _AH_LINES:
        frac = round(abs(line) % 1, 2)
        if frac == 0.0 or frac == 0.5:
            # Integer (push-corrected) or half ball (no push possible)
            ah_table[f"{line:+.2f}"] = round(_eff(line) * 100, 1)
        else:
            # Quarter ball (0.25/0.75): split between adjacent half-ball lines
            lo, hi = line - 0.25, line + 0.25
            ah_table[f"{line:+.2f}"] = round((_eff(lo) + _eff(hi)) / 2 * 100, 1)

    # Expected margin = E[Home goals] - E[Away goals] from joint matrix
    # Positive → Home stronger, negative → Away stronger.
    _exp_margin = sum((h - a) * p for (h, a), p in matrix.items())
    _margin_distribution: dict[str, float] = {}
    for (h, a), probability in matrix.items():
        key = str(h - a)
        _margin_distribution[key] = _margin_distribution.get(key, 0.0) + probability
    _margin_distribution = {
        key: round(value, 8) for key, value in sorted(_margin_distribution.items(), key=lambda item: int(item[0]))
    }
    _total_distribution: dict[str, float] = {}
    for (h, a), probability in matrix.items():
        key = str(h + a)
        _total_distribution[key] = _total_distribution.get(key, 0.0) + probability
    _total_distribution = {
        key: round(value, 8) for key, value in sorted(_total_distribution.items(), key=lambda item: int(item[0]))
    }

    return {
        "lambda_home": round(lam_home, 2),
        "lambda_away": round(lam_away, 2),
        "expected_margin": round(_exp_margin, 3),
        "margin_distribution": _margin_distribution,
        "total_distribution": _total_distribution,
        "model_used":  model_used,
        "var_home":    var_home,
        "var_away":    var_away,
        "p1x2": {
            "home": round(p_home * 100, 1),
            "draw": round(p_draw * 100, 1),
            "away": round(p_away * 100, 1),
        },
        "p_btts": {
            "yes": round(p_btts * 100, 1),
            "no":  round((1 - p_btts) * 100, 1),
        },
        "p_1_1_pct": round(matrix.get((1, 1), 0.0) * 100, 2),
        "ou_table":   ou_table,
        "at_table":   at_table,
        "eu_table":   eu_table,
        "ah_table":   ah_table,
        "top_scores": top8,
    }
