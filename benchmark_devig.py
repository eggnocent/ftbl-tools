"""
De-vig benchmark (review eksternal, item #6) — OBSERVASI, tidak mengubah produksi.

Review eksternal (Goto & Takeishi 2026): Shin bukan otomatis terbaik; metode odds-to-prob
(Multiplicative/Shin/Power) menang-kalah tergantung bookmaker/market. Produksi kita default
Shin utk h2h/totals/btts → perlu di-BENCHMARK, bukan dogma.

Benchmark = kalibrasi implied-prob vs hasil AKTUAL (pasar = forecaster kuat → de-vig yg baik
harus well-calibrated). Metrik: log-loss (nats) + ignorance (bits, Wheatcroft) + Brier
multiclass + calib-gap. Market: 1x2 (h2h) — "paling bersih" (3-way, vig jelas).

Metode:
  - multiplicative : p_i = r_i / Σr            (normalisasi proporsional)
  - shin           : insider-z (produksi saat ini; import _shin_devig)
  - power          : p_i = r_i^n, n>1 s.t. Σ=1 (favourite-longshot via eksponen)

Run:  PYTHONPATH=. venv/bin/python benchmark_devig.py
TIDAK menyentuh DB / produksi. Murni baca MatchOdds + hasil.
"""
import math
import logging

logging.disable(logging.INFO)

from backend.models.database import SessionLocal, Match, MatchOdds
from backend.services.odds_service import _shin_devig

_EPS = 1e-6


def _multiplicative(r):
    t = sum(r)
    return [x / t for x in r]


def _power(r):
    """p_i = r_i^n, cari n>1 (bisection) agar Σ r_i^n = 1."""
    s = sum(r)
    if s <= 1.0 or any(x <= 0 for x in r):
        return _multiplicative(r)
    lo, hi = 1.0, 20.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if sum(x ** mid for x in r) > 1.0:
            lo = mid
        else:
            hi = mid
    n = (lo + hi) / 2
    p = [x ** n for x in r]
    t = sum(p)
    return [x / t for x in p]


_METHODS = {"multiplicative": _multiplicative, "shin": _shin_devig, "power": _power}


def _collect():
    db = SessionLocal()
    # consensus h2h odds per match (avg lintas bookmaker) + hasil aktual
    rows = (db.query(MatchOdds, Match)
            .join(Match, Match.id == MatchOdds.match_id)
            .filter(MatchOdds.market == "h2h",
                    MatchOdds.home_odds.isnot(None), MatchOdds.draw_odds.isnot(None),
                    MatchOdds.away_odds.isnot(None),
                    Match.status == "finished",
                    Match.home_score.isnot(None), Match.away_score.isnot(None))
            .all())
    agg: dict[int, dict] = {}
    for o, m in rows:
        d = agg.setdefault(m.id, {"h": [], "d": [], "a": [], "res": None})
        d["h"].append(o.home_odds); d["d"].append(o.draw_odds); d["a"].append(o.away_odds)
        d["res"] = 0 if m.home_score > m.away_score else (1 if m.home_score == m.away_score else 2)
    out = []
    for mid, d in agg.items():
        oh, od, oa = (sum(d["h"]) / len(d["h"]), sum(d["d"]) / len(d["d"]), sum(d["a"]) / len(d["a"]))
        if min(oh, od, oa) <= 1.0:
            continue
        out.append(([1 / oh, 1 / od, 1 / oa], d["res"]))   # raw implied + outcome 0/1/2
    return out


def _metrics(probs_outcomes):
    n = len(probs_outcomes)
    if n == 0:
        return None
    ll = ign = brier = 0.0
    # reliability bin pada prob outcome-favorit (cek calib favorit)
    for p, y in probs_outcomes:
        p = [max(_EPS, min(1 - _EPS, x)) for x in p]
        pa = p[y]
        ll += -math.log(pa)
        ign += -math.log2(pa)
        brier += sum((p[i] - (1 if i == y else 0)) ** 2 for i in range(3))
    return {"n": n, "logloss": round(ll / n, 4), "ignorance_bits": round(ign / n, 4),
            "brier": round(brier / n, 4)}


def main():
    data = _collect()
    print(f"Match h2h finished + odds: n={len(data)}")
    if not data:
        print("Belum ada odds h2h tersimpan utk match finished. Benchmark SIAP — "
              "akan jalan begitu MatchOdds h2h terisi.")
        return
    res = {}
    for name, fn in _METHODS.items():
        res[name] = _metrics([(fn(r), y) for r, y in data])

    print(f"\n{'metode':16}{'logloss':>12}{'ignorance':>12}{'brier':>10}  (lower=better)")
    best_ll = min(res, key=lambda k: res[k]["logloss"])
    for name, m in res.items():
        star = "  ← terbaik (logloss)" if name == best_ll else ""
        print(f"{name:16}{m['logloss']:>12}{m['ignorance_bits']:>12}{m['brier']:>10}{star}")

    _shin = res["shin"]["logloss"]; _best = res[best_ll]["logloss"]
    print(f"\n>>> Shin logloss={_shin} vs terbaik ({best_ll})={_best} "
          f"Δ={_shin - _best:+.4f}")
    if best_ll == "shin":
        print("    Shin masih terbaik di korpus ini → default produksi OK (tetap pantau).")
    else:
        print(f"    {best_ll} ungguli Shin → pertimbangkan benchmark per-market/bookmaker "
              f"sebelum ganti default. (Catatan: ini OBSERVASI, produksi belum diubah.)")
    print("\nCaveat: konsensus h2h (avg bookmaker), 1 sumber dominan (1xBet); Goto-Takeishi "
          "sarankan benchmark PER-bookmaker. n kecil → indikatif.")


if __name__ == "__main__":
    main()
