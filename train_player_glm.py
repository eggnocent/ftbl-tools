"""
#3 / Tahap 3 — harness training Poisson GLM (learn bobot, ganti manual 0.15).

Pertanyaan yang dijawab GLM: di atas baseline tim, apakah fitur pemain (lineup_att_delta
leak-free) dapat koefisien SIGNIFIKAN non-nol? Kalau β_delta ≈ 0 / tak signifikan →
fitur pemain tak menambah → jangan masukkan ke λ.

Leak-free: semua dari match-log PIT (< kickoff). Target = actual_team_goals (Poisson).
Model: log λ = β0 + β1·team_base + β2·lineup_att_delta.

PRASYARAT data BESAR (doc Tahap 3). Dry-run pilot (n kecil) hanya validasi PIPELINE —
koefisien BELUM bisa dipercaya sampai n≫100 leak-free. statsmodels/sklearn tak ada →
Poisson GLM via scipy MLE (Newton/BFGS) + SE dari inverse-Hessian.

Run: PYTHONPATH=. venv/bin/python train_player_glm.py
"""
import json
import logging
import numpy as np
from scipy.optimize import minimize

logging.disable(logging.INFO)

from backend.models.database import SessionLocal, Match, MatchLineup
from backend.services.prediction_service import PredictionService
from validate_lineup_concept import (PILOT_IDS, team_pit_goals, lineup_proj_pit, MIN_RELIABLE)


def collect():
    db = SessionLocal()
    svc = PredictionService(db=db)
    rows = (db.query(Match, MatchLineup).join(MatchLineup, MatchLineup.match_id == Match.id)
            .filter(Match.id.in_(PILOT_IDS), Match.status == "finished",
                    Match.home_score.isnot(None), MatchLineup.home_starting.isnot(None)).all())
    recs = []   # (actual, team_base, lineup_proj)
    import json as _j
    for m, lu in rows:
        cutoff = m.match_date
        for side, team, actual in (("home", m.home_team, m.home_score), ("away", m.away_team, m.away_score)):
            starting = _j.loads((lu.home_starting if side == "home" else lu.away_starting) or "[]")
            if len(starting) < 10:
                continue
            players = svc._join_lineup_player_stats(starting, [], team)
            if not players:
                continue
            proj, n_rel = lineup_proj_pit(players, cutoff)
            if proj is None or n_rel < MIN_RELIABLE:
                continue
            tb = team_pit_goals(db, team, cutoff)
            if tb is None:
                continue
            recs.append((float(actual), float(tb), float(proj)))
    return recs


def fit_poisson_glm(X, y):
    """log λ = Xβ. Return (beta, se). SE dari inverse Hessian numerik."""
    X = np.asarray(X, float); y = np.asarray(y, float)
    def negll(b):
        eta = np.clip(X @ b, -10, 10)
        lam = np.exp(eta)
        return -np.sum(y * eta - lam)
    res = minimize(negll, np.zeros(X.shape[1]), method="BFGS")
    beta = res.x
    # Hessian Poisson: Xᵀ W X, W=diag(λ)
    lam = np.exp(np.clip(X @ beta, -10, 10))
    H = X.T @ (X * lam[:, None])
    try:
        cov = np.linalg.inv(H)
        se = np.sqrt(np.diag(cov))
    except Exception:
        se = np.full(len(beta), np.nan)
    return beta, se


def main():
    recs = collect()
    n = len(recs)
    print(f"Sampel leak-free (goals-PIT): n={n}")
    if n < 30:
        print(f"⚠️  n={n} JAUH di bawah ambang layak (≫100). Dry-run pipeline saja — "
              f"koefisien TIDAK bisa dipercaya (underpowered, SE besar).")
    if n < 8:
        return

    actual = [r[0] for r in recs]
    tb = [r[1] for r in recs]
    delta = [r[2] - r[1] for r in recs]   # lineup_att_delta (leak-free)

    names = ["intercept", "team_base", "lineup_att_delta"]
    X = [[1.0, tb[i], delta[i]] for i in range(n)]
    beta, se = fit_poisson_glm(X, actual)

    print("\n[Poisson GLM] log λ = β0 + β1·team_base + β2·lineup_att_delta")
    print(f"{'fitur':18} {'β':>8} {'SE':>8} {'z':>7}  signif?")
    for i, nm in enumerate(names):
        z = beta[i] / se[i] if se[i] and not np.isnan(se[i]) else float("nan")
        sig = "ya" if abs(z) >= 1.96 else "TIDAK"
        print(f"{nm:18} {beta[i]:>8.3f} {se[i]:>8.3f} {z:>7.2f}  {sig}")

    # Verdict fokus β2 (fitur pemain)
    z2 = beta[2] / se[2] if se[2] and not np.isnan(se[2]) else float("nan")
    print(f"\n>>> lineup_att_delta: β={beta[2]:+.3f} (z={z2:+.2f}) → "
          + ("SIGNIFIKAN — fitur pemain menambah" if abs(z2) >= 1.96
             else "TIDAK signifikan — GLM tak kasih bobot berarti ke fitur pemain"))

    # Simpan artefak (analog gap_coefficients.json) — dipakai HANYA kalau valid (n besar)
    json.dump({"n": n, "features": names, "beta": list(beta), "se": list(se),
               "note": "DRY-RUN underpowered — jangan dipakai produksi sampai n>>100 leak-free"},
              open("player_glm_coeffs.json", "w"), indent=1)
    print("\n(coeffs → player_glm_coeffs.json; ditandai underpowered)")


if __name__ == "__main__":
    main()
