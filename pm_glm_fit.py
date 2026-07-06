"""
Fase 3 (kalibrasi Player Module v3) — Poisson GLM formulasi OFFSET.

Model (map 1:1 ke bentuk multiplier modul `exp(Σβ·z)`):
  log λ = log(base) [OFFSET] + β0 + β_att·att_delta + β_miss·miss_att
          + β_oppdef·opp_miss_def + β_gk·opp_gk_absence
β0 menyerap miskalibrasi offset (base = avg gol PIT / adj_lambda), fitur di-standardize
(z-score korpus) → β = efek per 1 SD, comparable antar fitur.

Fit TERPISAH per sumber (jangan dicampur — skala fitur beda):
  B (silver, goals-based PIT, n besar) — fit utama:
    B1 own-side  : semua baris reliable (opp features 0 bila lawan tak covered)
    B2 both-side : subset lawan covered (opp features valid)
  A (gold, xG-based produksi) — n kecil, REPORT ONLY.

MLE scipy (Newton via minimize, gradient analitik) + ridge kecil (α=1.0, non-intercept;
praktik plus-minus literature, Hvattum 2019) + SE dari inverse-Hessian NLL ter-penalti
(aproksimasi — dicatat di output).

── DECISION RULE (PRE-REGISTERED) ──────────────────────────────────────────────
β̂ ditulis ke player_glm_coeffs.json (v2) HANYA bila |z|≥2 DAN tanda sesuai teori
(β_att>0, β_miss<0, β_oppdef>0, β_gk>0) di fit utama B1. Selain itu: konstanta modul
TIDAK disentuh; laporkan power + stopping rule (re-fit saat korpus ≥500 team-obs).

Run: PYTHONPATH=. venv/bin/python -u pm_glm_fit.py
"""
import json
import math
from datetime import datetime, timezone

import numpy as np
from scipy.optimize import minimize

RIDGE = 1.0
FEATURES_B = ["att_delta", "miss_att", "opp_miss_def", "opp_gk_absence"]
FEATURES_A = ["att_delta_z", "missing_att_z", "opp_missing_def_z", "opp_gk_absence"]
EXPECTED_SIGN = {"att_delta": +1, "miss_att": -1, "opp_miss_def": +1,
                 "opp_gk_absence": +1, "att_delta_z": +1, "missing_att_z": -1,
                 "opp_missing_def_z": +1}


def fit_poisson_offset(y, offset, X, names, ridge=RIDGE):
    """log λ = offset + β0 + Xβ. Return dict β, SE, z per fitur."""
    n, k = X.shape
    Xd = np.hstack([np.ones((n, 1)), X])          # kolom 0 = intercept
    pen = np.ones(k + 1) * ridge
    pen[0] = 0.0                                   # intercept tak di-ridge

    def nll(b):
        eta = offset + Xd @ b
        lam = np.exp(np.clip(eta, -20, 5))
        return float(np.sum(lam - y * eta) + 0.5 * np.sum(pen * b * b))

    def grad(b):
        lam = np.exp(np.clip(offset + Xd @ b, -20, 5))
        return Xd.T @ (lam - y) + pen * b

    res = minimize(nll, np.zeros(k + 1), jac=grad, method="BFGS",
                   options={"maxiter": 500})
    b = res.x
    lam = np.exp(np.clip(offset + Xd @ b, -20, 5))
    H = Xd.T @ (Xd * lam[:, None]) + np.diag(pen)
    try:
        se = np.sqrt(np.diag(np.linalg.inv(H)))
    except np.linalg.LinAlgError:
        se = np.full(k + 1, np.nan)
    out = {"n": int(n), "converged": bool(res.success), "nll": round(float(res.fun), 3),
           "ridge": ridge, "coeffs": {}}
    for i, nm in enumerate(["intercept"] + names):
        z = b[i] / se[i] if se[i] and not math.isnan(se[i]) else float("nan")
        out["coeffs"][nm] = {"beta": round(float(b[i]), 4),
                             "se": round(float(se[i]), 4),
                             "z": round(float(z), 2)}
    return out


def standardize(X, names):
    mu, sd = X.mean(axis=0), X.std(axis=0)
    sd[sd == 0] = 1.0
    return (X - mu) / sd, {nm: {"mean": round(float(mu[i]), 4),
                                "sd": round(float(sd[i]), 4)}
                           for i, nm in enumerate(names)}


def _mat(rows, feat_names, base_key):
    y = np.array([r["goals"] for r in rows], dtype=float)
    off = np.log(np.array([max(0.05, r[base_key]) for r in rows], dtype=float))
    X = np.array([[float(r.get(f) or 0.0) for f in feat_names] for r in rows])
    return y, off, X


def _report(tag, fit, scaler=None):
    print(f"\n── {tag} (n={fit['n']}, converged={fit['converged']}) ──")
    for nm, c in fit["coeffs"].items():
        sig = "**" if abs(c["z"]) >= 2 and nm != "intercept" else "  "
        sign_ok = ""
        if nm in EXPECTED_SIGN:
            sign_ok = " tanda✓" if (c["beta"] > 0) == (EXPECTED_SIGN[nm] > 0) else " tanda✗"
        print(f"  {nm:20s} β={c['beta']:+.4f} SE={c['se']:.4f} z={c['z']:+.2f}{sig}{sign_ok}")
    if scaler:
        fit["scaler"] = scaler


def main():
    corpus = json.load(open("pm_corpus.json"))
    report = {"fitted_at": datetime.now(timezone.utc).isoformat(),
              "decision_rule": "tulis coeffs HANYA bila |z|>=2 & tanda benar di B1",
              "fits": {}}

    # ── Sumber B (utama) ──
    b_rows = [r for r in corpus["source_b"] if r["reliable"]]
    fits = {}
    if len(b_rows) >= 30:
        y, off, X = _mat(b_rows, FEATURES_B, "team_base")
        Xs, scaler = standardize(X, FEATURES_B)
        fits["B1_own_side"] = fit_poisson_offset(y, off, Xs, FEATURES_B)
        _report("B1 own-side (reliable)", fits["B1_own_side"], scaler)

        b2 = [r for r in b_rows if r.get("opp_covered")]
        if len(b2) >= 30:
            y2, off2, X2 = _mat(b2, FEATURES_B, "team_base")
            X2s, sc2 = standardize(X2, FEATURES_B)
            fits["B2_both_side"] = fit_poisson_offset(y2, off2, X2s, FEATURES_B)
            _report("B2 both-side", fits["B2_both_side"], sc2)
    else:
        print(f"Sumber B reliable n={len(b_rows)} < 30 — skip")

    # ── Sumber A (report-only) ──
    a_rows = [r for r in corpus["source_a"]
              if r["status"] in ("ACTIVE", "LOW_CONFIDENCE") and r["base_lambda"]]
    if len(a_rows) >= 15:
        y, off, X = _mat(a_rows, FEATURES_A, "base_lambda")
        # fitur A sudah z-scaled oleh modul — TIDAK di-standardize ulang
        fits["A_production"] = fit_poisson_offset(y, off, X, FEATURES_A)
        _report("A production-features (REPORT ONLY — underpowered)", fits["A_production"])
    else:
        print(f"Sumber A usable n={len(a_rows)} < 15 — skip")

    report["fits"] = fits

    # ── keputusan pre-registered (fit utama B1) ──
    decision = "TIDAK menulis coeffs — konstanta modul tetap"
    write = False
    main_fit = fits.get("B1_own_side")
    if main_fit:
        sig_ok = []
        for nm in FEATURES_B:
            c = main_fit["coeffs"][nm]
            good = (abs(c["z"]) >= 2 and not math.isnan(c["z"])
                    and (c["beta"] > 0) == (EXPECTED_SIGN[nm] > 0))
            sig_ok.append((nm, good))
        passed = [nm for nm, g in sig_ok if g]
        if passed:
            write = True
            decision = f"Signifikan+tanda benar: {passed} → tulis player_glm_coeffs.json v2"
    report["decision"] = decision
    print(f"\nKEPUTUSAN: {decision}")

    if write:
        coeffs = {"version": 2, "fitted_at": report["fitted_at"],
                  "n": main_fit["n"], "source": "B1_own_side_goals_pit",
                  "scaler": main_fit.get("scaler"),
                  "coeffs": main_fit["coeffs"],
                  "note": "β per 1 SD fitur ter-standardize; goals-based PIT proxy — "
                          "mapping ke β modul (xG-based) perlu rescale via scaler"}
        with open("player_glm_coeffs.json", "w") as f:
            json.dump(coeffs, f, ensure_ascii=False, indent=1)
        print("→ player_glm_coeffs.json (v2) ditulis")
    else:
        print("→ player_glm_coeffs.json TIDAK diubah (dry-run n=20 lama tetap, "
              "ber-note jangan-dipakai)")

    with open("pm_glm_report.json", "w") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print("→ pm_glm_report.json")


if __name__ == "__main__":
    main()
