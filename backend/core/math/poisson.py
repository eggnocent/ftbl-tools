import math


_MAX_EXPECTED_GOALS = 10.0


def _validate_lambda(value: float, *, name: str = "lambda") -> float:
    """Validate the expected-goals unit contract used by score models.

    Lambdas are finite expected goals per team per match.  A zero intensity is
    mathematically valid; negative, non-finite, boolean, and implausibly scaled
    values are data-contract failures and must not be silently interpreted as
    a zero-goal team.
    """
    if isinstance(value, bool):
        raise ValueError(f"{name} must be expected goals per match, not bool")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite expected-goals value") from exc
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    if result < 0.0:
        raise ValueError(f"{name} must be non-negative")
    if result > _MAX_EXPECTED_GOALS:
        raise ValueError(
            f"{name}={result} exceeds {_MAX_EXPECTED_GOALS} expected goals per match; "
            "check percent/rate units"
        )
    return result


def _first_not_none(*values):
    """Return the first explicitly observed value, including numeric zero."""
    for value in values:
        if value is not None:
            return value
    return None


# ─── Poisson Distribution ─────────────────────────────────────────────────────

def _poisson_prob(k: int, lam: float) -> float:
    """P(X=k) untuk distribusi Poisson dengan mean lam."""
    lam = _validate_lambda(lam)
    if lam == 0:
        return 1.0 if k == 0 else 0.0
    return (math.exp(-lam) * (lam ** k)) / math.factorial(k)


# ─── Negative Binomial Distribution ──────────────────────────────────────────

def _nb_prob(k: int, r: float, p: float) -> float:
    """Negative Binomial PMF menggunakan log-gamma untuk numerical stability."""
    if k < 0 or r <= 0 or not (0 < p < 1):
        return 0.0
    log_pmf = (
        math.lgamma(k + r) - math.lgamma(k + 1) - math.lgamma(r)
        + r * math.log(p) + k * math.log(1 - p)
    )
    return math.exp(log_pmf)


def _nb_params(mean: float, variance: float) -> tuple | None:
    """
    Hitung r, p dari mean dan variance.
    Return None jika variance <= mean (distribusi tidak overdispersed → pakai Poisson).
    """
    if variance is None or variance <= mean or mean <= 0:
        return None
    r = mean ** 2 / (variance - mean)  # dispersion parameter
    p = r / (r + mean)                 # success probability
    return r, p


def _apply_l5_momentum(base_lam: float, xg_l5, xg_pm, cap: float = 0.20,
                        l5_weight: float = 0.30) -> float:
    """Blend season lambda + L5-adjusted untuk capture recent momentum.

    l5_weight: bobot L5 di blend (default 0.30 = 70% season / 30% L5).
               Untuk liga high-variance / high-tactical (PL), naikkan ke 0.50.
    """
    if xg_l5 is None or xg_pm is None or xg_pm <= 0:
        return base_lam
    mom = max(-cap, min(cap, (xg_l5 - xg_pm) / xg_pm))
    l5_lam = base_lam * (1 + mom)
    season_w = 1.0 - l5_weight
    return round(season_w * base_lam + l5_weight * l5_lam, 3)


# ─── Dixon-Coles Correction ───────────────────────────────────────────────────

def _dixon_coles_tau(h: int, a: int, lam_h: float, lam_a: float, rho: float | None = None) -> float:
    """
    Koreksi Dixon-Coles untuk low-scoring results (0-0, 1-0, 0-1, 1-1).
    rho: jika None, dimuat dari dc_rho.json (via load_dc_rho). Default fallback 0.08.
    """
    if rho is None:
        try:
            from backend.core.math.dc_fit import load_dc_rho as _load
            rho, _ = _load()
        except Exception:
            rho = 0.08
    lam_h = _validate_lambda(lam_h, name="lambda_home")
    lam_a = _validate_lambda(lam_a, name="lambda_away")
    rho, _ = _bound_dc_rho(lam_h, lam_a, rho)
    if h == 0 and a == 0:
        return 1 - lam_h * lam_a * rho
    elif h == 1 and a == 0:
        return 1 + lam_a * rho
    elif h == 0 and a == 1:
        return 1 + lam_h * rho
    elif h == 1 and a == 1:
        return 1 - rho
    return 1.0


def _bound_dc_rho(
    lam_h: float,
    lam_a: float,
    rho: float,
    *,
    epsilon: float = 1e-12,
) -> tuple[float, bool]:
    """Project ``rho`` into the fixture-specific valid Dixon-Coles interval.

    The four corrected cells require all of these factors to be non-negative::

        1 - lambda_home * lambda_away * rho
        1 + lambda_away * rho
        1 + lambda_home * rho
        1 - rho

    A globally fitted rho can violate those constraints for an extreme
    fixture.  Projecting it at the score-model boundary preserves a valid
    probability measure and is recorded by the ensemble audit metadata.
    """
    lam_h = _validate_lambda(lam_h, name="lambda_home")
    lam_a = _validate_lambda(lam_a, name="lambda_away")
    try:
        requested = float(rho)
    except (TypeError, ValueError) as exc:
        raise ValueError("Dixon-Coles rho must be finite") from exc
    if not math.isfinite(requested):
        raise ValueError("Dixon-Coles rho must be finite")

    lower = -math.inf
    if lam_h > 0:
        lower = max(lower, -1.0 / lam_h)
    if lam_a > 0:
        lower = max(lower, -1.0 / lam_a)

    upper = 1.0
    if lam_h > 0 and lam_a > 0:
        upper = min(upper, 1.0 / (lam_h * lam_a))

    effective = requested
    if lower != -math.inf:
        effective = max(effective, lower + epsilon)
    effective = min(effective, upper - epsilon)
    return effective, not math.isclose(effective, requested, rel_tol=0.0, abs_tol=epsilon)


def _compute_poisson_markets(lam_home: float, lam_away: float, max_goals: int = 7) -> dict:
    """
    Pre-compute score matrix dan semua market probabilities menggunakan Poisson Distribution.
    lam_home, lam_away = expected goals per match (prioritaskan L5, fallback season avg).
    Returns dict dengan probabilitas per market siap untuk disisipkan ke prompt.
    """
    # Build 7×7 score probability matrix
    matrix = {}
    for h in range(max_goals):
        for a in range(max_goals):
            matrix[(h, a)] = _poisson_prob(h, lam_home) * _poisson_prob(a, lam_away)

    # 1X2
    p_home = sum(v for (h, a), v in matrix.items() if h > a)
    p_draw  = sum(v for (h, a), v in matrix.items() if h == a)
    p_away  = sum(v for (h, a), v in matrix.items() if h < a)

    # BTTS
    p_btts = sum(v for (h, a), v in matrix.items() if h >= 1 and a >= 1)

    # Top 8 most likely scores
    sorted_scores = sorted(matrix.items(), key=lambda x: x[1], reverse=True)
    top8 = [
        {"score": f"{h}-{a}", "prob_pct": round(p * 100, 2)}
        for (h, a), p in sorted_scores[:8]
    ]

    # ── O/U Standard table (Over % untuk setiap line) ──
    ou_table = {}
    for line in [0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5]:
        p_over = sum(v for (h, a), v in matrix.items() if h + a > line)
        ou_table[str(line)] = round(p_over * 100, 1)

    # ── Asian Total quarter lines (effective Over %) ──
    at_table = {}
    for line in [0.75, 1.25, 1.75, 2.25, 2.75, 3.25, 3.75, 4.25]:
        lo, hi = line - 0.25, line + 0.25
        p_lo = sum(v for (h, a), v in matrix.items() if h + a > lo)
        p_hi = sum(v for (h, a), v in matrix.items() if h + a > hi)
        at_table[str(line)] = round((p_lo + p_hi) / 2 * 100, 1)

    # ── EU Handicap: P(Home win setelah handicap, 3-way) ──
    # line = handicap home (negatif = home beri voor, positif = home dapat voor)
    eu_table = {}
    for line in [-2.5, -2.0, -1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5]:
        p = sum(v for (h, a), v in matrix.items() if h + line > a)
        eu_table[f"{line:+.1f}"] = round(p * 100, 1)

    # ── Asian Handicap quarter lines: P(Home eff win %) ──
    # Quarter ball = split antara (line-0.25) dan (line+0.25)
    ah_table = {}

    # Efektif: hitung P(win) + 0.5*P(push); integer line computed directly, quarter-ball split
    def _eff(l):
        p_win  = sum(v for (h, a), v in matrix.items() if h + l > a)
        if abs(l - round(l)) < 1e-9:  # whole number → push possible
            p_push = sum(v for (h, a), v in matrix.items() if abs(h + l - a) < 1e-9)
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

    # Expected margin from Poisson matrix
    _exp_margin = sum((h - a) * p for (h, a), p in matrix.items())

    return {
        "lambda_home": round(lam_home, 2),
        "lambda_away": round(lam_away, 2),
        "expected_margin": round(_exp_margin, 3),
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
        "ou_table":  ou_table,
        "at_table":  at_table,
        "eu_table":  eu_table,
        "ah_table":  ah_table,
        "top_scores": top8,
    }
