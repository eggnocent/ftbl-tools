from .poisson import _poisson_prob, _nb_prob, _nb_params, _dixon_coles_tau


def _compute_ensemble_markets(
    lam_home: float,
    lam_away: float,
    var_home: float | None = None,
    var_away: float | None = None,
    max_goals: int = 7,
    is_cup: bool = False,
) -> dict:
    """
    Ensemble NegBinomial + Dixon-Coles (fallback ke Poisson+Dixon-Coles jika variance tidak ada).

    Weights:
    - League: 65% NB + 35% Poisson jika variance tersedia, 100% Poisson jika tidak.
    - Cup:    45% NB + 55% Poisson — variance dari liga domestik kurang relevan untuk knockout.
    Dixon-Coles correction diterapkan setelah ensemble untuk adjust low-scoring cells.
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
    # [F] Cup: variance dari liga domestik kurang reliable untuk format knockout → turunkan NB weight
    _nb_weight = (0.45 if is_cup else 0.65) if use_nb else 1.0
    w_nb = _nb_weight
    w_po = 1.0 - w_nb
    ensemble = {}
    for key in poisson_matrix:
        ensemble[key] = w_po * poisson_matrix[key] + w_nb * nb_matrix[key]

    # 4. Apply Dixon-Coles correction ke low-scoring cells
    # [5] Cup: rho lebih tinggi — skor rendah (0-0, 1-0, 0-1, 1-1) lebih sering di knockout
    _dc_rho = 0.14 if is_cup else 0.08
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

    at_table = {}
    for line in [0.75, 1.25, 1.75, 2.25, 2.75, 3.25, 3.75, 4.25]:
        lo, hi = line - 0.25, line + 0.25
        p_lo = sum(v for (h, a), v in matrix.items() if h + a > lo)
        p_hi = sum(v for (h, a), v in matrix.items() if h + a > hi)
        at_table[str(line)] = round((p_lo + p_hi) / 2 * 100, 1)

    eu_table = {}
    for line in [-2.5, -2.0, -1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5]:
        p = sum(v for (h, a), v in matrix.items() if h + line > a)
        eu_table[f"{line:+.1f}"] = round(p * 100, 1)

    ah_table = {}
    for line in [-1.75, -1.25, -0.75, -0.25, 0.25, 0.75, 1.25, 1.75]:
        lo, hi = line - 0.25, line + 0.25

        def _eff(l, m=matrix):
            p_win = sum(v for (h, a), v in m.items() if h + l > a)
            if abs(l - round(l)) < 1e-9:
                p_push = sum(v for (h, a), v in m.items() if abs(h + l - a) < 1e-9)
                return p_win + p_push * 0.5
            return p_win

        ah_table[f"{line:+.2f}"] = round((_eff(lo) + _eff(hi)) / 2 * 100, 1)

    return {
        "lambda_home": round(lam_home, 2),
        "lambda_away": round(lam_away, 2),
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
        "ou_table":   ou_table,
        "at_table":   at_table,
        "eu_table":   eu_table,
        "ah_table":   ah_table,
        "top_scores": top8,
    }
