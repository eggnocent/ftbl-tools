import logging as _logging
import math
import os
from typing import Any, Mapping

# Killswitch perilaku lama: komponen NB hanya dibangun bila KEDUA sisi overdispersed
# (membuang overdispersi sisi yang sah). Default 0 = per-sisi.
NB_COMPONENT_ALL_OR_NOTHING = os.environ.get("NB_COMPONENT_ALL_OR_NOTHING", "0").lower() in (
    "1", "true", "yes")

from .poisson import (
    _bound_dc_rho,
    _dixon_coles_tau,
    _nb_params,
    _nb_prob,
    _poisson_prob,
    _validate_lambda,
)

_logger = _logging.getLogger(__name__)

_MARGINAL_TAIL_TOLERANCE = 5e-11
_MAX_SCORE_SUPPORT = 256

# The old lambda-gap damp rewrote a score-matrix event probability after the
# matrix had already incorporated both lambdas.  It was not calibrated and
# could make BTTS fall when either attacking intensity increased.  Keep its
# parameters solely for historical diagnosis; new production probabilities are
# owned by the normalized score distribution.
BTTS_PROBABILITY_POLICY_VERSION = "btts_score_matrix_no_lambda_gap_no_xga_reblend_v3"
_LEGACY_BTTS_LAMBDA_GAP_THRESHOLD = 2.0
_LEGACY_BTTS_LAMBDA_GAP_STEP = 0.5
_LEGACY_BTTS_LAMBDA_GAP_PENALTY = 0.05
_LEGACY_BTTS_LAMBDA_GAP_FLOOR = 0.75


def _legacy_btts_lambda_gap_factor(lambda_gap: float) -> float:
    """Return the retired probability multiplier for immutable audit metadata.

    This helper is deliberately not applied to a probability.  It lets an
    observation state how a pre-v2 runtime would have behaved without making
    the retired heuristic part of current pricing or economics.
    """
    if lambda_gap <= _LEGACY_BTTS_LAMBDA_GAP_THRESHOLD:
        return 1.0
    excess = lambda_gap - _LEGACY_BTTS_LAMBDA_GAP_THRESHOLD
    return max(
        _LEGACY_BTTS_LAMBDA_GAP_FLOOR,
        1.0 - (excess / _LEGACY_BTTS_LAMBDA_GAP_STEP) * _LEGACY_BTTS_LAMBDA_GAP_PENALTY,
    )


def _btts_probability_from_matrix(matrix: dict[tuple[int, int], float]) -> tuple[float, float]:
    """Return BTTS Yes/No from one normalised score matrix.

    This deliberately uses both equivalent definitions as an invariant.  The
    event sum is the canonical definition; the zero-score complement catches a
    future score-grid or filtering mistake before a BTTS probability reaches a
    market selector.
    """
    mass = sum(matrix.values())
    if not math.isfinite(mass) or not math.isclose(mass, 1.0, rel_tol=0.0, abs_tol=1e-12):
        raise ValueError(f"BTTS requires a normalised score matrix, got mass={mass!r}")
    yes = sum(value for (home, away), value in matrix.items() if home >= 1 and away >= 1)
    home_zero = sum(value for (home, _away), value in matrix.items() if home == 0)
    away_zero = sum(value for (_home, away), value in matrix.items() if away == 0)
    nil_nil = float(matrix.get((0, 0), 0.0))
    complement = 1.0 - home_zero - away_zero + nil_nil
    if not math.isclose(yes, complement, rel_tol=0.0, abs_tol=1e-12):
        raise AssertionError(
            f"BTTS score-matrix identity violated: event={yes!r}, complement={complement!r}"
        )
    no = 1.0 - yes
    if not (0.0 <= yes <= 1.0 and 0.0 <= no <= 1.0):
        raise AssertionError(f"BTTS probability outside unit interval: yes={yes!r}, no={no!r}")
    return yes, no


def _support_size(pmf, minimum: int) -> tuple[int, float]:
    """Return a score support whose omitted marginal mass is negligible."""
    size = max(1, int(minimum))
    mass = sum(pmf(k) for k in range(size))
    while 1.0 - mass > _MARGINAL_TAIL_TOLERANCE and size < _MAX_SCORE_SUPPORT:
        probability = pmf(size)
        if not math.isfinite(probability) or probability < 0.0:
            raise ValueError("invalid score-distribution probability")
        mass += probability
        size += 1
    if 1.0 - mass > _MARGINAL_TAIL_TOLERANCE:
        raise ValueError(
            f"score support exceeded {_MAX_SCORE_SUPPORT} goals with "
            f"remaining mass {1.0 - mass:.6g}"
        )
    return size, mass


def _round_probability_partition_pct(values: tuple[float, ...]) -> tuple[float, ...]:
    """Round a probability partition to one decimal while preserving 100%."""
    rounded = [round(value * 100.0, 1) for value in values]
    residual = round(100.0 - sum(rounded), 1)
    if residual:
        # Absorb display-only rounding error in the largest cell.  This cannot
        # change the outcome ordering and keeps the public probability contract
        # normalized after decimal rounding.  For a symmetric Home/Away model,
        # put the residual on Draw so decimal presentation stays symmetric.
        largest = (
            1
            if len(values) == 3 and math.isclose(values[0], values[2], rel_tol=0.0, abs_tol=1e-12)
            else max(range(len(values)), key=values.__getitem__)
        )
        rounded[largest] = round(rounded[largest] + residual, 1)
    if not math.isclose(sum(rounded), 100.0, rel_tol=0.0, abs_tol=1e-9):
        raise AssertionError("rounded probability partition is not normalized")
    return tuple(rounded)


def _optional_variance(value: float | None, *, name: str) -> float | None:
    """Validate a goals-squared variance without inventing one when absent."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be goals-squared per match, not bool")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite goals-squared value") from exc
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be finite and non-negative")
    return result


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

    n_matches: minimum matches kedua tim. TIDAK lagi mematikan NB: kelayakannya
               ditentukan variance itu sendiri (`_nb_params` menolak variance ≤ mean).
               Ambang `< 10` dihapus 2026-10-14 (kebijakan operator: pakai xG/xGA
               musim berjalan apa adanya, tanpa minimal laga).
    is_nt: True untuk national team matches — uses intermediate NB weight and DC rho.
    """
    lam_home = _validate_lambda(lam_home, name="lambda_home")
    lam_away = _validate_lambda(lam_away, name="lambda_away")
    var_home = _optional_variance(var_home, name="var_home")
    var_away = _optional_variance(var_away, name="var_away")
    if n_matches is not None and (isinstance(n_matches, bool) or int(n_matches) < 0):
        raise ValueError("n_matches must be a non-negative count")
    if isinstance(max_goals, bool) or int(max_goals) != max_goals or int(max_goals) < 1:
        raise ValueError("max_goals must be a positive integer support minimum")
    max_goals = int(max_goals)

    # Determine NB availability before choosing an adaptive support.  The
    # historic 0..6 grid is retained as a minimum, not a hard truncation.
    nb_params_home = _nb_params(lam_home, var_home) if var_home is not None else None
    nb_params_away = _nb_params(lam_away, var_away) if var_away is not None else None
    # Komponen overdispersi dibangun PER SISI. Sebelumnya syaratnya `and`, sehingga
    # satu sisi dengan variance ≤ mean (NB tidak terdefinisi untuk sisi itu) membuang
    # overdispersi sisi lain yang SAH — dan karena `not use_nb` memaksa w_nb=1.0,
    # seluruh distribusi jadi Poisson murni. Docstring modul & komentar penjaga
    # (`hanya overdispersion nyata yang mengaktifkan NB`) menyebut syarat itu
    # per-sisi, dan `home_pmfs`/`away_pmfs` memang daftar pmf per sisi — jadi
    # penggandengan ini bug, bukan desain. Terukur di korpus PIT-safe 281 laga:
    # 112 laga punya λ ≥ var di ≥1 sisi, 54 di kedua sisi → puluhan laga kehilangan
    # komponen NB tanpa alasan.
    home_nb, away_nb = nb_params_home is not None, nb_params_away is not None
    if NB_COMPONENT_ALL_OR_NOTHING:
        home_nb = away_nb = (home_nb and away_nb)
    use_nb = home_nb or away_nb
    # Ambang `n_matches < 10` DIHAPUS 2026-10-14 (keputusan operator): xG/xGA musim
    # berjalan dipakai apa adanya tanpa minimal laga. Penjaga yang tersisa adalah
    # sifat datanya sendiri — `_nb_params` menolak variance ≤ mean (non-overdispersed
    # → Poisson), jadi hanya overdispersion nyata yang mengaktifkan NB.

    home_pmfs = [lambda k: _poisson_prob(k, lam_home)]
    away_pmfs = [lambda k: _poisson_prob(k, lam_away)]
    if home_nb:
        r_h, p_h = nb_params_home
        home_pmfs.append(lambda k: _nb_prob(k, r_h, p_h))
    if away_nb:
        r_a, p_a = nb_params_away
        away_pmfs.append(lambda k: _nb_prob(k, r_a, p_a))
    home_support = max(_support_size(pmf, max_goals)[0] for pmf in home_pmfs)
    away_support = max(_support_size(pmf, max_goals)[0] for pmf in away_pmfs)

    # 1. Build Poisson matrix
    poisson_matrix = {}
    for h in range(home_support):
        for a in range(away_support):
            poisson_matrix[(h, a)] = _poisson_prob(h, lam_home) * _poisson_prob(a, lam_away)

    # 2. Build NB matrix (atau fallback ke Poisson jika variance tidak cukup)
    if use_nb:
        # Sisi yang tidak punya NB sah tetap Poisson DI DALAM komponen ini, sehingga
        # bobot w_nb hanya menggerakkan sisi yang memang punya bukti overdispersi.
        _home_component = home_pmfs[-1] if home_nb else home_pmfs[0]
        _away_component = away_pmfs[-1] if away_nb else away_pmfs[0]
        nb_matrix = {}
        for h in range(home_support):
            for a in range(away_support):
                nb_matrix[(h, a)] = _home_component(h) * _away_component(a)
        model_used = ("NegBinomial+DixonColes" if (home_nb and away_nb)
                      else "NegBinomial(hybrid)+DixonColes")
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
    if not math.isfinite(w_nb) or not 0.0 <= w_nb <= 1.0:
        raise ValueError(f"NB ensemble weight must be in [0,1], got {w_nb!r}")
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
    _dc_rho_requested = float(_dc_rho)
    _dc_rho, _dc_rho_clipped = _bound_dc_rho(lam_home, lam_away, _dc_rho_requested)
    _mass_poisson = sum(poisson_matrix.values())
    _mass_nb = sum(nb_matrix.values())
    _mass_ensemble_pre_dc = sum(ensemble.values())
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
    _minimum_cell = min(ensemble.values()) if ensemble else math.nan
    if not math.isfinite(total) or total <= 0.0:
        raise ValueError(f"invalid score-matrix mass: {total!r}")
    if not math.isfinite(_minimum_cell) or _minimum_cell < 0.0:
        raise ValueError(f"negative/non-finite score probability: {_minimum_cell!r}")
    matrix = {k: v / total for k, v in ensemble.items()}
    _normalized_mass = sum(matrix.values())
    if not math.isclose(_normalized_mass, 1.0, rel_tol=0.0, abs_tol=1e-12):
        raise AssertionError(f"score matrix failed normalization: {_normalized_mass!r}")

    # ── Compute markets dari corrected matrix ──

    p_home = sum(v for (h, a), v in matrix.items() if h > a)
    p_draw  = sum(v for (h, a), v in matrix.items() if h == a)
    p_away  = sum(v for (h, a), v in matrix.items() if h < a)
    p_btts_score_matrix, _p_btts_no_score_matrix = _btts_probability_from_matrix(matrix)
    # BTTS production starts from the canonical score-matrix event.  The old
    # gap damp was a second, uncalibrated probability mutation and could invert
    # monotonicity (increase one lambda, lower P(BTTS)).  Do not price it.
    p_btts = p_btts_score_matrix
    _lambda_gap = abs(lam_home - lam_away)
    _legacy_btts_lambda_gap = _legacy_btts_lambda_gap_factor(_lambda_gap)

    sorted_scores = sorted(matrix.items(), key=lambda x: x[1], reverse=True)
    top8 = [
        {"score": f"{h}-{a}", "prob_pct": round(p * 100, 2)}
        for (h, a), p in sorted_scores[:8]
    ]

    ou_table = {}
    for line in [0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5]:
        p_over = sum(v for (h, a), v in matrix.items() if h + a > line)
        ou_table[str(line)] = round(p_over * 100, 1)

    canonical_ou_table = dict(ou_table)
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

    canonical_at_table = dict(at_table)
    # Asian Total quarter lines juga di-correct untuk lines ≥ 2.75
    _SMILE_AT = {2.75: 1.024, 3.25: 1.047, 3.75: 1.062, 4.25: 1.076}
    for _ls, _cf in _SMILE_AT.items():
        _key = str(float(_ls))
        if _key in at_table:
            _factor = (1.0 + (_cf - 1.0) * _smile_attenuation) if _SMILE_ON else 1.0
            at_table[_key] = round(min(99.0, at_table[_key] * _factor), 1)

    legacy_ou_table, legacy_at_table = ou_table, at_table
    ou_table, at_table = canonical_ou_table, canonical_at_table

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

    _p_home_pct, _p_draw_pct, _p_away_pct = _round_probability_partition_pct(
        (p_home, p_draw, p_away)
    )

    return {
        "lambda_home": round(lam_home, 2),
        "lambda_away": round(lam_away, 2),
        "expected_margin": round(_exp_margin, 3),
        "margin_distribution": _margin_distribution,
        "total_distribution": _total_distribution,
        "ou_legacy_diagnostic": {"ou_table": legacy_ou_table, "at_table": legacy_at_table},
        "model_used":  model_used,
        "var_home":    var_home,
        "var_away":    var_away,
        "p1x2": {
            "home": _p_home_pct,
            "draw": _p_draw_pct,
            "away": _p_away_pct,
        },
        "p1x2_exact": {
            "home": p_home,
            "draw": p_draw,
            "away": p_away,
        },
        "score_matrix_audit": {
            "home_support_max_goal": home_support - 1,
            "away_support_max_goal": away_support - 1,
            "poisson_mass_before_dc": _mass_poisson,
            "nb_mass_before_dc": _mass_nb,
            "ensemble_mass_before_dc": _mass_ensemble_pre_dc,
            "dc_mass_before_normalization": total,
            "normalized_mass": _normalized_mass,
            "minimum_cell_before_normalization": _minimum_cell,
            "dc_rho_requested": _dc_rho_requested,
            "dc_rho_effective": _dc_rho,
            "dc_rho_clipped": _dc_rho_clipped,
        },
        "p_btts": {
            "yes": round(p_btts * 100, 1),
            "no":  round((1 - p_btts) * 100, 1),
        },
        # ``p_btts`` and the score-matrix probability are intentionally the
        # same under v2.  Consumers evaluating a published market decision use
        # ``p_btts_production`` written by market_service after other explicit
        # BTTS policies (xGA/cup/form) have run.
        "p_btts_score_matrix": {
            "yes": round(p_btts_score_matrix * 100, 1),
            "no": round(_p_btts_no_score_matrix * 100, 1),
        },
        "btts_probability_policy_version": BTTS_PROBABILITY_POLICY_VERSION,
        "lambda_gap": round(_lambda_gap, 8),
        "lambda_gap_threshold_triggered": _lambda_gap > _LEGACY_BTTS_LAMBDA_GAP_THRESHOLD,
        "legacy_lambda_gap_factor": round(_legacy_btts_lambda_gap, 8),
        "btts_lambda_gap_damp": 1.0,
        "lambda_gap_policy_effect": "NONE_ON_PROBABILITY",
        "p_1_1_pct": round(matrix.get((1, 1), 0.0) * 100, 2),
        "ou_table":   ou_table,
        "at_table":   at_table,
        "eu_table":   eu_table,
        "ah_table":   ah_table,
        "top_scores": top8,
    }


def compact_market_probabilities(
    markets: Mapping[str, Any] | None,
    *,
    market_context: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Freeze the production market fields used by policy evidence.

    Keeping this projection beside the production ensemble prevents research
    modules from silently substituting a different probability engine.
    """
    if not isinstance(markets, Mapping):
        return None
    p1x2 = markets.get("p1x2")
    btts = markets.get("p_btts")
    totals = markets.get("ou_table")
    if not isinstance(p1x2, Mapping) or not isinstance(totals, Mapping):
        return None
    context = dict(market_context or {})
    audit = dict(markets.get("score_matrix_audit") or {})
    return {
        "p1x2": dict(p1x2),
        "btts": dict(btts) if isinstance(btts, Mapping) else None,
        "over_2_5": totals.get("2.5"),
        "market_model": {
            "model_used": markets.get("model_used"),
            "var_home": markets.get("var_home"),
            "var_away": markets.get("var_away"),
            "n_matches": context.get("n_matches"),
            "is_cup": bool(context.get("is_cup")),
            "is_nt": bool(context.get("is_nt")),
            "match_league": context.get("match_league"),
            "dc_rho_requested": audit.get("dc_rho_requested"),
            "dc_rho_effective": audit.get("dc_rho_effective"),
            "dc_rho_clipped": audit.get("dc_rho_clipped"),
        },
    }
