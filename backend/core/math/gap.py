"""
GAP (Generalised Attacking Performance) Ratings — Over/Under predictor.
Based on Wheatcroft (2020) "A Profitable Model for Predicting the Over/Under Market in Football"
International Journal of Forecasting, 36(3), 916–932.

Key finding: shots + corners > goals as predictor for O/U 2.5 market.
P(over 2.5) = sigmoid(α + β₁·GAP_score + β₂·bookmaker_implied_prob)
"""
import math
import json
import logging
from pathlib import Path

from backend.scraper.espn import canonical_season

logger = logging.getLogger(__name__)

# Default coefficients before any fitting.
# Calibrated so that for a typical match (GAP_combined ≈ 55, bookmaker r ≈ 0.50)
# P(Over 2.5) ≈ 50%, scaling linearly with shots volume.
# Derivation: sigmoid(0) = 0.5 → α + 0.05*55 + 1.5*0.5 = 0 → α = -3.5
# Run POST /api/gap/fit to refit from your actual historical data.
_DEFAULT_COEFFS = {
    "alpha":     -3.5,
    "beta_gap":   0.05,
    "beta_r":     1.5,
    "n_samples":  0,
    "accuracy":   None,
    "note":       "default — run POST /api/gap/fit to calibrate from your data",
}

_COEFFS_PATH      = Path(__file__).parent.parent.parent.parent / "gap_coefficients.json"
_BTTS_COEFFS_PATH = Path(__file__).parent.parent.parent.parent / "gap_btts_coefficients.json"

# Default BTTS coefficients.
# home_pressure = sqrt(shots_home_atk * shots_away_def)  ← how likely home scores
# away_pressure = sqrt(shots_away_atk * shots_home_def)  ← how likely away scores
# Typical: home_pressure ≈ 12.96, away_pressure ≈ 12.49, r ≈ 0.50
# Calibration: sigmoid(0) = 0.5 → α + 0.06*12.96 + 0.06*12.49 + 1.5*0.5 = 0 → α ≈ -2.3
_DEFAULT_BTTS_COEFFS = {
    "alpha":          -2.3,
    "beta_home_pres":  0.06,
    "beta_away_pres":  0.06,
    "beta_r":          1.5,
    "n_samples":       0,
    "accuracy":        None,
    "note":            "default — run POST /api/gap/fit/btts to calibrate",
}


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, x))))


def load_gap_coeffs() -> dict:
    if _COEFFS_PATH.exists():
        try:
            return json.loads(_COEFFS_PATH.read_text())
        except Exception:
            pass
    return _DEFAULT_COEFFS.copy()


def save_gap_coeffs(coeffs: dict) -> None:
    _COEFFS_PATH.write_text(json.dumps(coeffs, indent=2))


def compute_gap_score(home_stats: dict, away_stats: dict) -> dict | None:
    """
    Compute GAP rating scores from TeamStats dicts.

    Priority for attacking shots: avg_shots > xg*11 > avg_goals_for*5
    Priority for defensive shots: xga*11 > avg_goals_against*5 (fallback = opponent attack)
    Corners: avg_corners

    Returns dict or None if insufficient data.
    """
    def _pick(d, *keys, scale=1.0):
        for k in keys:
            v = d.get(k)
            if v is not None and float(v) > 0:
                return round(float(v) * scale, 2)
        return None

    # ── Attacking shots (H^a_home, A^a_away) ──
    sh_home_atk = _pick(home_stats, "avg_shots")
    if sh_home_atk is None:
        xg = _pick(home_stats, "xg_home_pm", "xg_per_match")
        if xg:
            sh_home_atk = round(xg * 11.0, 2)
    if sh_home_atk is None:
        gf = _pick(home_stats, "gf_home_pm", "avg_goals_for")
        if gf:
            sh_home_atk = round(gf * 5.0, 2)  # very coarse: ~5 shots per goal

    sh_away_atk = _pick(away_stats, "avg_shots")
    if sh_away_atk is None:
        xg = _pick(away_stats, "xg_away_pm", "xg_per_match")
        if xg:
            sh_away_atk = round(xg * 11.0, 2)
    if sh_away_atk is None:
        gf = _pick(away_stats, "gf_away_pm", "avg_goals_for")
        if gf:
            sh_away_atk = round(gf * 5.0, 2)

    if sh_home_atk is None or sh_away_atk is None:
        return None

    # ── Defensive shots (H^d_home = shots conceded at home, A^d_away = shots conceded away) ──
    # We don't store "shots conceded" directly. Use xGA as quality proxy (scale ×11).
    sh_home_def = _pick(home_stats, "xga_home_pm", "xga_per_match")
    if sh_home_def:
        sh_home_def = round(sh_home_def * 11.0, 2)
    else:
        ga = _pick(home_stats, "ga_home_pm", "avg_goals_against")
        sh_home_def = round(ga * 5.0, 2) if ga else round(sh_away_atk, 2)  # fallback = opponent attack

    sh_away_def = _pick(away_stats, "xga_away_pm", "xga_per_match")
    if sh_away_def:
        sh_away_def = round(sh_away_def * 11.0, 2)
    else:
        ga = _pick(away_stats, "ga_away_pm", "avg_goals_against")
        sh_away_def = round(ga * 5.0, 2) if ga else round(sh_home_atk, 2)

    # ── Corners ──
    # avg_corners = None untuk NT teams (Sofascore tidak expose corners per season untuk NT).
    # Fallback ke 0.0 → gap_combined = gap_shots only.
    # Efek: slightly underestimates gap_combined vs training distribution (league avg ~10 corners/match).
    # GAP koefisien di-fit dari league data WITH corners → NT gap_combined sedikit conservative.
    c_home = _pick(home_stats, "avg_corners") or 0.0
    c_away = _pick(away_stats, "avg_corners") or 0.0
    if not c_home and not c_away and home_stats.get("avg_corners") is None:
        logger.debug("[GAP] avg_corners missing for both teams — corners excluded from gap_combined")

    # ── GAP score (paper eq. 3): H^a + H^d + A^a + A^d ──
    # = shots_home_creates + shots_home_concedes + shots_away_creates + shots_away_concedes
    gap_shots   = round(sh_home_atk + sh_home_def + sh_away_atk + sh_away_def, 2)
    gap_corners = round(c_home + c_away, 2)

    # Combined per paper's best finding: shots + corners
    # Weight corners at 0.4 relative to shots (corners ≈ 10/match vs shots ≈ 25/match)
    gap_combined = round(gap_shots + 0.4 * gap_corners, 2)

    return {
        "shots_home_atk":  sh_home_atk,
        "shots_home_def":  sh_home_def,
        "shots_away_atk":  sh_away_atk,
        "shots_away_def":  sh_away_def,
        "corners_home":    c_home,
        "corners_away":    c_away,
        "gap_shots":       gap_shots,
        "gap_corners":     gap_corners,
        "gap_combined":    gap_combined,
    }


def predict_ou_gap(
    gap_combined: float,
    bookmaker_implied_prob: float | None = None,
    coeffs: dict | None = None,
) -> float:
    """
    P(over 2.5) via logistic regression.
    bookmaker_implied_prob: 1/decimal_odds for Over 2.5 (None → use 0.5 as neutral prior).
    Returns probability as percentage (0-100).
    """
    c = coeffs or load_gap_coeffs()
    r = bookmaker_implied_prob if bookmaker_implied_prob is not None else 0.5
    y_hat = c["alpha"] + c["beta_gap"] * gap_combined + c["beta_r"] * r
    return round(_sigmoid(y_hat) * 100, 1)


def fit_gap_model(db, cutoff_date=None, season: str | None = None) -> dict:
    """
    Fit logistic regression coefficients from historical DB data.
    Requires: scipy, numpy.
    Uses Match(finished) + MatchOdds(over_under Over 2.5) + TeamStats.

    cutoff_date: if provided, only use matches BEFORE this date (train set).
                 Omit for full-data fit.
    """
    try:
        import numpy as np
        from scipy.optimize import minimize
    except ImportError:
        logger.error("[GAP fit] scipy/numpy not installed")
        return load_gap_coeffs()

    from backend.models.database import Match, MatchOdds, TeamStats
    from sqlalchemy import and_

    from sqlalchemy import func as _func

    # Deduplicate: 1 match = avg odds dari semua bookmaker
    subq = (
        db.query(
            MatchOdds.match_id,
            _func.avg(MatchOdds.home_odds).label("avg_over_odds"),
        )
        .filter(
            MatchOdds.market == "totals",
            MatchOdds.over_under_line == 2.5,
            MatchOdds.home_odds.isnot(None),
            MatchOdds.home_odds > 1.01,
        )
        .group_by(MatchOdds.match_id)
        .subquery()
    )

    match_filter = [
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
    ]
    if cutoff_date is not None:
        match_filter.append(Match.match_date < cutoff_date)
        logger.info(f"[GAP fit] Using train-only data: matches before {cutoff_date.date()}")

    rows = (
        db.query(Match, subq.c.avg_over_odds)
        .join(subq, subq.c.match_id == Match.id)
        .filter(*match_filter)
        .all()
    )

    logger.info(f"[GAP fit] {len(rows)} unique finished matches with O/U odds found")
    if len(rows) < 20:
        logger.warning(f"[GAP fit] Only {len(rows)} unique matches (< 20), keeping defaults")
        return load_gap_coeffs()

    X_list, y_list = [], []

    for match, avg_over_odds in rows:
        label = 1 if (match.home_score + match.away_score) > 2 else 0

        def _get_ts(team_name, league):
            # Filter ke season (default canonical liga) agar refit musim depan
            # tidak ambil baris musim lalu yang matches_played-nya lebih banyak.
            base = db.query(TeamStats).filter(
                TeamStats.team_name == team_name, TeamStats.league == league
            )
            s = season or canonical_season(league)
            row = base.filter(TeamStats.season == s).first()
            if row is None:  # fallback (mis. NT / season belum di-scrape)
                row = base.order_by(TeamStats.matches_played.desc()).first()
            return row

        h_ts = _get_ts(match.home_team, match.league)
        a_ts = _get_ts(match.away_team, match.league)
        if not h_ts or not a_ts:
            continue

        h_d = {c.name: getattr(h_ts, c.name) for c in h_ts.__table__.columns}
        a_d = {c.name: getattr(a_ts, c.name) for c in a_ts.__table__.columns}

        gap = compute_gap_score(h_d, a_d)
        if gap is None:
            continue

        r = 1.0 / float(avg_over_odds)
        X_list.append([gap["gap_combined"], r])
        y_list.append(label)

    if len(X_list) < 30:
        logger.warning(f"[GAP fit] Only {len(X_list)} valid samples, keeping defaults")
        return load_gap_coeffs()

    X = np.array(X_list, dtype=float)
    y = np.array(y_list, dtype=float)

    def neg_log_likelihood(params):
        a, b1, b2 = params
        z = np.clip(a + b1 * X[:, 0] + b2 * X[:, 1], -20, 20)
        p = np.clip(1 / (1 + np.exp(-z)), 1e-9, 1 - 1e-9)
        return -np.mean(y * np.log(p) + (1 - y) * np.log(1 - p))

    result = minimize(
        neg_log_likelihood,
        x0=[-2.5, 0.10, 2.0],
        method="Nelder-Mead",
        options={"maxiter": 10000, "xatol": 1e-7, "fatol": 1e-7},
    )

    alpha, b1, b2 = result.x
    z = np.clip(alpha + b1 * X[:, 0] + b2 * X[:, 1], -20, 20)
    p_pred = 1 / (1 + np.exp(-z))
    acc = float(np.mean((p_pred > 0.5) == y))

    coeffs = {
        "alpha":     round(float(alpha), 5),
        "beta_gap":  round(float(b1), 5),
        "beta_r":    round(float(b2), 5),
        "n_samples": len(X_list),
        "accuracy":  round(acc, 4),
        "note":      f"fitted from {len(X_list)} samples",
    }
    save_gap_coeffs(coeffs)
    logger.info(f"[GAP fit] Coefficients: {coeffs}")
    return coeffs


# ── GAP BTTS ──────────────────────────────────────────────────────────────────

def load_gap_btts_coeffs() -> dict:
    if _BTTS_COEFFS_PATH.exists():
        try:
            return json.loads(_BTTS_COEFFS_PATH.read_text())
        except Exception:
            pass
    return _DEFAULT_BTTS_COEFFS.copy()


def save_gap_btts_coeffs(coeffs: dict) -> None:
    _BTTS_COEFFS_PATH.write_text(json.dumps(coeffs, indent=2))


def compute_gap_btts_pressures(gap_scores: dict) -> dict | None:
    """
    Derive BTTS scoring pressures dari GAP component scores.

    home_pressure = sqrt(shots_home_atk * shots_away_def)
        → seberapa besar tekanan home team untuk cetak gol
        (home menyerang banyak × away pertahanan leaky)

    away_pressure = sqrt(shots_away_atk * shots_home_def)
        → seberapa besar tekanan away team untuk cetak gol
        (away menyerang banyak × home pertahanan leaky)
    """
    h_atk = gap_scores.get("shots_home_atk")
    h_def = gap_scores.get("shots_home_def")
    a_atk = gap_scores.get("shots_away_atk")
    a_def = gap_scores.get("shots_away_def")
    if any(v is None or v <= 0 for v in [h_atk, h_def, a_atk, a_def]):
        return None
    home_pressure = round(math.sqrt(h_atk * a_def), 2)  # home attacks vs away defense
    away_pressure = round(math.sqrt(a_atk * h_def), 2)  # away attacks vs home defense
    return {
        "home_pressure": home_pressure,
        "away_pressure": away_pressure,
    }


def predict_btts_gap(
    home_pressure: float,
    away_pressure: float,
    bookmaker_implied_btts: float | None = None,
    coeffs: dict | None = None,
) -> float:
    """
    P(BTTS Yes) via logistic regression.
    bookmaker_implied_btts: implied prob dari odds BTTS Yes (None → 0.5).
    Returns probability sebagai persentase (0-100).
    """
    c = coeffs or load_gap_btts_coeffs()
    r = bookmaker_implied_btts if bookmaker_implied_btts is not None else 0.5
    y_hat = (
        c["alpha"]
        + c["beta_home_pres"] * home_pressure
        + c["beta_away_pres"] * away_pressure
        + c["beta_r"] * r
    )
    return round(_sigmoid(y_hat) * 100, 1)


def fit_gap_btts_model(db, cutoff_date=None, season: str | None = None) -> dict:
    """
    Fit logistic regression BTTS dari data historis DB.
    Requires: scipy, numpy.
    Uses Match(finished) + MatchOdds(btts Yes) + TeamStats.

    cutoff_date: if provided, only use matches BEFORE this date (train set).
    """
    try:
        import numpy as np
        from scipy.optimize import minimize
    except ImportError:
        logger.error("[GAP-BTTS fit] scipy/numpy not installed")
        return load_gap_btts_coeffs()

    from backend.models.database import Match, MatchOdds, TeamStats
    from sqlalchemy import func as _func

    # Deduplicate: avg odds BTTS Yes per match
    subq = (
        db.query(
            MatchOdds.match_id,
            _func.avg(MatchOdds.home_odds).label("avg_btts_yes_odds"),
        )
        .filter(
            MatchOdds.market == "btts",
            MatchOdds.home_odds.isnot(None),
            MatchOdds.home_odds > 1.01,
        )
        .group_by(MatchOdds.match_id)
        .subquery()
    )

    match_filter = [
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
    ]
    if cutoff_date is not None:
        match_filter.append(Match.match_date < cutoff_date)
        logger.info(f"[GAP-BTTS fit] Using train-only data: matches before {cutoff_date.date()}")

    rows = (
        db.query(Match, subq.c.avg_btts_yes_odds)
        .join(subq, subq.c.match_id == Match.id)
        .filter(*match_filter)
        .all()
    )

    logger.info(f"[GAP-BTTS fit] {len(rows)} unique matches with BTTS odds found")
    if len(rows) < 20:
        logger.warning(f"[GAP-BTTS fit] Only {len(rows)} matches (<20), keeping defaults")
        return load_gap_btts_coeffs()

    X_list, y_list = [], []

    for match, avg_btts_odds in rows:
        label = 1 if (match.home_score > 0 and match.away_score > 0) else 0

        def _get_ts(team_name, league):
            base = db.query(TeamStats).filter(
                TeamStats.team_name == team_name, TeamStats.league == league
            )
            s = season or canonical_season(league)
            row = base.filter(TeamStats.season == s).first()
            if row is None:
                row = base.order_by(TeamStats.matches_played.desc()).first()
            return row

        h_ts = _get_ts(match.home_team, match.league)
        a_ts = _get_ts(match.away_team, match.league)
        if not h_ts or not a_ts:
            continue

        h_d = {c.name: getattr(h_ts, c.name) for c in h_ts.__table__.columns}
        a_d = {c.name: getattr(a_ts, c.name) for c in a_ts.__table__.columns}

        gap = compute_gap_score(h_d, a_d)
        if gap is None:
            continue

        pressures = compute_gap_btts_pressures(gap)
        if pressures is None:
            continue

        r = 1.0 / float(avg_btts_odds)
        X_list.append([pressures["home_pressure"], pressures["away_pressure"], r])
        y_list.append(label)

    if len(X_list) < 30:
        logger.warning(f"[GAP-BTTS fit] Only {len(X_list)} valid samples (<30), keeping defaults")
        return load_gap_btts_coeffs()

    X = np.array(X_list, dtype=float)
    y = np.array(y_list, dtype=float)

    def neg_log_likelihood(params):
        a, b1, b2, b3 = params
        z = np.clip(a + b1 * X[:, 0] + b2 * X[:, 1] + b3 * X[:, 2], -20, 20)
        p = np.clip(1 / (1 + np.exp(-z)), 1e-9, 1 - 1e-9)
        return -np.mean(y * np.log(p) + (1 - y) * np.log(1 - p))

    result = minimize(
        neg_log_likelihood,
        x0=[-2.0, 0.06, 0.06, 1.5],
        method="Nelder-Mead",
        options={"maxiter": 10000, "xatol": 1e-7, "fatol": 1e-7},
    )

    alpha, b1, b2, b3 = result.x
    z = np.clip(alpha + b1 * X[:, 0] + b2 * X[:, 1] + b3 * X[:, 2], -20, 20)
    p_pred = 1 / (1 + np.exp(-z))
    acc = float(np.mean((p_pred > 0.5) == y))

    coeffs = {
        "alpha":          round(float(alpha), 5),
        "beta_home_pres": round(float(b1), 5),
        "beta_away_pres": round(float(b2), 5),
        "beta_r":         round(float(b3), 5),
        "n_samples":      len(X_list),
        "accuracy":       round(acc, 4),
        "note":           f"fitted from {len(X_list)} samples",
    }
    save_gap_btts_coeffs(coeffs)
    logger.info(f"[GAP-BTTS fit] Coefficients: {coeffs}")
    return coeffs
