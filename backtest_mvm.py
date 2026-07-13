"""
Model-vs-Market detector — apakah EDGE model (model% − implied%) prediksi profit?

Untuk 1034 match selesai yang punya odds nyata: jalanin backtest (LLM off, edge
di-hitung Python dari ensemble λ vs implied odds), kumpulkan per market
(over_under/asian_handicap/btts) HANYA bila market itu punya odds nyata.
Bucket per edge → win% vs implied% (breakeven) + Wilson 95% CI.

Hipotesis: kalau edge model real, bucket edge tinggi → win% > implied% (value).
Caveat: stats backtest = season-aggregate (ada within-season leakage) → kalau
edge TETAP nggak prediksi = penolakan kuat; kalau prediksi = sebagian bisa leak.
"""
import re
import time
import math
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from backend.models.database import SessionLocal, Match, MatchOdds

API = "http://localhost:8001/api"
MAX_WORKERS = 3
_RE = re.compile(r"model=([\d.]+)%\s*vs\s*implied=([\d.]+)%")
_MKT_FROM_ODDS = {"spreads": "asian_handicap", "totals": "over_under", "btts": "btts"}


def wilson(k, n, z=1.96):
    if n == 0:
        return (None, None, None)
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (round(p * 100, 1), round((c - h) * 100, 1), round((c + h) * 100, 1))


def predict(mid):
    try:
        r = requests.post(f"{API}/predict/{mid}?backtest=true", timeout=15)
        tid = r.json().get("task_id")
        t = time.time()
        while time.time() - t < 300:
            time.sleep(2)
            d = requests.get(f"{API}/predict/task/{tid}", timeout=15).json()
            if d.get("status") in ("done", "completed"):
                return mid, d.get("result", d)
            if d.get("error"):
                return mid, None
    except Exception:
        return mid, None
    return mid, None


def main():
    db = SessionLocal()
    # universe + per-match market odds availability
    rows = (db.query(MatchOdds.match_id, MatchOdds.market)
            .join(Match, MatchOdds.match_id == Match.id)
            .filter(Match.status == "finished", Match.home_score.isnot(None),
                    MatchOdds.market.in_(["spreads", "totals", "btts"]))
            .distinct().all())
    has_odds = defaultdict(set)
    for mid, mk in rows:
        has_odds[mid].add(_MKT_FROM_ODDS[mk])
    ids = list(has_odds)
    print(f"Universe: {len(ids)} finished matches w/ real odds. Running backtest (LLM off)...")

    picks = []  # (market, edge, model, implied, correct)
    done = errors = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futs = {pool.submit(predict, mid): mid for mid in ids}
        for f in as_completed(futs):
            done += 1
            mid, res = f.result()
            if not res:
                errors += 1
                continue
            bm = (res.get("backtest") or {}).get("markets") or {}
            for mk in ("over_under", "asian_handicap", "btts"):
                if mk not in has_odds[mid]:
                    continue  # hanya market dgn odds nyata
                ev = bm.get(mk) or {}
                if ev.get("correct") is None:
                    continue  # push/non-evaluable
                m = _RE.search(ev.get("reasoning") or "")
                if not m:
                    continue
                model, implied = float(m.group(1)), float(m.group(2))
                picks.append((mk, model - implied, model, implied, bool(ev["correct"])))
            if done % 150 == 0:
                print(f"  [{done}/{len(ids)}] picks={len(picks)} errors={errors}")

    print(f"\nCollected {len(picks)} evaluable picks (markets w/ real odds), errors={errors}\n")

    # ── Bucket by edge (pooled OU/AH/BTTS) ──
    buckets = [(-99, 0), (0, 3), (3, 5), (5, 8), (8, 12), (12, 20), (20, 999)]
    print(f"{'edge bucket':14s} {'n':>5s} {'win%':>18s} {'avg implied%':>12s} {'avg model%':>11s} {'verdict':>14s}")
    print("-" * 80)
    for lo, hi in buckets:
        sub = [p for p in picks if lo <= p[1] < hi]
        n = len(sub)
        if n == 0:
            print(f"[{lo:>3},{hi:>3})    {0:>5}    —")
            continue
        k = sum(1 for p in sub if p[4])
        wp, wlo, whi = wilson(k, n)
        avg_imp = sum(p[3] for p in sub) / n
        avg_mod = sum(p[2] for p in sub) / n
        verdict = "✅ value" if (wlo is not None and wlo > avg_imp) else ("~beats imp" if wp > avg_imp else "❌ no value")
        print(f"[{lo:>3},{hi:>3})    {n:>5}  {wp:>5}% ({wlo:>5}-{whi:<5}%) {avg_imp:>11.1f}% {avg_mod:>10.1f}% {verdict:>14s}")

    # ── Per-market, high-edge (≥5%) value check ──
    print("\nHigh-edge (≥5%) per market — win% vs implied%:")
    for mk in ("over_under", "asian_handicap", "btts"):
        sub = [p for p in picks if p[0] == mk and p[1] >= 5]
        n = len(sub)
        if n < 10:
            print(f"  {mk:16s}: n={n} (terlalu kecil)")
            continue
        k = sum(1 for p in sub if p[4])
        wp, wlo, whi = wilson(k, n)
        avg_imp = sum(p[3] for p in sub) / n
        flag = "✅" if (wlo and wlo > avg_imp) else "❌"
        print(f"  {mk:16s}: {k}/{n}={wp}% (W95 {wlo}-{whi}%) vs implied {avg_imp:.1f}% {flag}")

    # ── Flat-stake realized edge: win% − implied% per edge threshold ──
    print("\nPortfolio: bet semua pick dgn edge ≥ T → realized (win% − implied%):")
    for T in (0, 3, 5, 8, 12):
        sub = [p for p in picks if p[1] >= T]
        n = len(sub)
        if n == 0:
            continue
        wr = sum(1 for p in sub if p[4]) / n * 100
        imp = sum(p[3] for p in sub) / n
        print(f"  edge≥{T:>2}%: n={n:>4}  win={wr:.1f}%  implied={imp:.1f}%  realized={wr - imp:+.1f}pp")


if __name__ == "__main__":
    main()
