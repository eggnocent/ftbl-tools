"""
FASE 3 — Validasi PIT 3-arm rating opponent-adjusted NT.

Pertanyaan: apakah koreksi lawan (arm B) + prior konfederasi (arm C) memprediksi
1x2 NT lebih baik dari raw-goal (arm A), TERUTAMA match lintas-konfederasi?

Metrik head-to-head (odds NT historis cuma 13/2614 → "vs implied" tak feasible;
log-loss/Brier perbandingan model langsung, tak butuh odds):
  - log-loss = −log p(hasil aktual)   (makin kecil makin baik; sensitif kalibrasi)
  - Brier    = Σ(pᵢ − yᵢ)²            (makin kecil makin baik)
  - acc      = argmax==aktual

Leak-free: tiap match cutoff=match_date, fit HANYA match < cutoff (sama get_nt_lambdas).
Stratifikasi: lintas-konfederasi vs intra. Gate sukses arm C: kalahin A di subset
lintas-konfederasi + tak lebih buruk di intra.

Run: venv/bin/python -u validate_nt_oppadj.py
"""
import math
from collections import defaultdict
from datetime import datetime

from backend.models.database import SessionLocal, Match
from backend.core.math.dc_ratings_nt import (
    _NT_LEAGUES, _NEUTRAL_LEAGUES, _COMP_WEIGHT_NT,
    load_nt_rows, fit_nt_ratings, nt_lambdas_from_fit, confederation_of, _canon,
)
from backend.core.math.poisson import _compute_poisson_markets

TEST_START = datetime(2025, 1, 1)
# Fase 3 settled: rho_conf=0 (prior hierarkis tak menambah). Fase 4 = BLEND sweep:
# λ_final = (1−w)·λ_raw + w·λ_rating. Pilih DC_NT_WEIGHT yg minimalkan log-loss.
RHO_CONF = 0.0
BLEND_W = [0.0, 0.25, 0.5, 0.75, 1.0]
XI = 0.0015
MIN_APPS = 3


def _outcome(hg, ag):
    return "home" if hg > ag else ("away" if ag > hg else "draw")


def _scores(p1x2: dict, actual: str) -> tuple[float, float, int]:
    """log-loss, brier, correct dari p1x2 {home,draw,away} (%) vs hasil aktual."""
    p = {k: max(1e-9, p1x2[k] / 100.0) for k in ("home", "draw", "away")}
    s = sum(p.values())
    p = {k: v / s for k, v in p.items()}
    ll = -math.log(p[actual])
    brier = sum((p[k] - (1.0 if k == actual else 0.0)) ** 2 for k in p)
    correct = int(max(p, key=p.get) == actual)
    return ll, brier, correct


def _raw_lambdas(pool_rows, home_c, away_c, cutoff):
    """Arm A: λ raw-goal PIT (no opponent adjustment) = rata-rata gol-cetak
    tertimbang tiap tim atas match < cutoff. Ignore siapa lawannya = bias yg difix."""
    gf = defaultdict(lambda: [0.0, 0.0])  # team → [sum_w*gf, sum_w]
    for r in pool_rows:
        if r["date"] >= cutoff:
            continue
        w = r["weight"]
        gf[r["home"]][0] += w * r["home_goals"]; gf[r["home"]][1] += w
        gf[r["away"]][0] += w * r["away_goals"]; gf[r["away"]][1] += w
    if home_c not in gf or away_c not in gf:
        return None
    if gf[home_c][1] < MIN_APPS or gf[away_c][1] < MIN_APPS:
        return None
    lh = gf[home_c][0] / gf[home_c][1]
    la = gf[away_c][0] / gf[away_c][1]
    return max(0.2, lh), max(0.2, la)


def main():
    db = SessionLocal()
    pool = load_nt_rows(db)  # seluruh pool (filter < cutoff manual per match)
    test = [m for m in db.query(Match).filter(
        Match.league.in_(list(_NT_LEAGUES)),
        Match.home_score.isnot(None), Match.away_score.isnot(None),
        Match.match_date >= TEST_START,
    ).order_by(Match.match_date).all()]
    print(f"Pool penuh: {len(pool)} | test (≥{TEST_START.date()}): {len(test)} match")

    # cache fit per cutoff_iso (rho fixed)
    fit_cache: dict = {}

    def get_fit(cutoff):
        key = cutoff.strftime("%Y-%m-%d")
        if key not in fit_cache:
            rows = [r for r in pool if r["date"] < cutoff]
            fit_cache[key] = fit_nt_ratings(rows, xi=XI, ref_date=cutoff,
                                            rho_conf=RHO_CONF) if len(rows) >= 200 else None
        return fit_cache[key]

    # akumulator: weight → stratum → [n, sum_ll, sum_brier, sum_correct]
    acc = {w: defaultdict(lambda: [0, 0.0, 0.0, 0]) for w in BLEND_W}

    n_eval = 0
    for _i, m in enumerate(test):
        if _i % 200 == 0:
            print(f"  ... {_i}/{len(test)} (eval={n_eval}, fits={len(fit_cache)})", flush=True)
        cutoff = m.match_date
        hc, ac = _canon(m.home_team), _canon(m.away_team)
        actual = _outcome(m.home_score, m.away_score)
        is_neutral = m.league in _NEUTRAL_LEAGUES
        h_conf, a_conf = confederation_of(m.home_team), confederation_of(m.away_team)
        stratum = "cross" if (h_conf and a_conf and h_conf != a_conf) else "intra"

        # butuh λ_raw DAN λ_rating; skip match yg salah satu tak tersedia
        raw = _raw_lambdas(pool, hc, ac, cutoff)
        if raw is None:
            continue
        fit = get_fit(cutoff)
        if not fit:
            continue
        ap = fit.get("apps", {})
        if ap.get(hc, 0) < MIN_APPS or ap.get(ac, 0) < MIN_APPS:
            continue
        rating = nt_lambdas_from_fit(fit, hc, ac, is_neutral)
        if rating is None:
            continue

        n_eval += 1
        for w in BLEND_W:
            lh = (1 - w) * raw[0] + w * rating[0]
            la = (1 - w) * raw[1] + w * rating[1]
            p = _compute_poisson_markets(lh, la)["p1x2"]
            ll, brier, correct = _scores(p, actual)
            for strat in (stratum, "all"):
                a = acc[w][strat]
                a[0] += 1; a[1] += ll; a[2] += brier; a[3] += correct

    print(f"Match ter-evaluasi: {n_eval}\n")
    for strat in ("all", "cross", "intra"):
        print(f"=== Stratum: {strat} (blend w: 0=raw, 1=rating murni) ===")
        print(f"  {'w':>5s} {'n':>5s} {'logloss':>9s} {'brier':>8s} {'acc':>7s}")
        best_w, best_ll = None, 1e9
        for w in BLEND_W:
            n, sll, sbr, sc = acc[w][strat]
            if n == 0:
                continue
            mark = ""
            if strat == "all" and sll / n < best_ll:
                best_ll, best_w = sll / n, w
            print(f"  {w:5.2f} {n:5d} {sll/n:9.4f} {sbr/n:8.4f} {sc/n*100:6.1f}%")
        if strat == "all":
            print(f"  → best log-loss @ w={best_w}")
        print()


if __name__ == "__main__":
    main()
