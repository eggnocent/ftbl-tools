"""
FASE 1 — Validasi guard market-divergence.

Premis: saat model 1x2 divergen besar dari pasar efisien, pasar lebih sering benar
(model error, bukan value). 15769: model Paraguay 47% vs pasar 25% → USA 4-1.

Data: korpus (edge,outcome) tersimpan cuma 9 → tak bisa validasi langsung. TAPI
1056 match finished punya h2h odds riil → regen model 1x2 in-process (LLM_OFF,
nol biaya API; guard ini soal model-vs-pasar, LLM-independent) → triple
(model H/D/A, market implied H/D/A, hasil).

Ukur: saat model_fav ≠ market_fav (DISAGREE), siapa benar, per bucket divergensi.
Gate: divergensi besar → market_fav menang telak atas model_fav → guard justified.

Run: venv/bin/python -u validate_market_divergence.py
"""
import json
import logging
import math
import re
import sys
from collections import defaultdict

logging.disable(logging.INFO)  # suppress per-match flow logs; keep print() progress

from backend.models.database import SessionLocal, Match, MatchOdds
from backend.services.prediction_service import PredictionService
import backend.services.odds_service as odds_service
from backend.core.math.dc_ratings_nt import _NT_LEAGUES

_POI = re.compile(r"Poisson:\s*H=([\d.]+)%\s*D=([\d.]+)%\s*A=([\d.]+)%")


def wilson(c, n, z=1.96):
    if n == 0:
        return (0.0, 0.0)
    p = c / n
    d = 1 + z * z / n
    ctr = (p + z * z / (2 * n)) / d
    spr = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / d
    return (max(0, ctr - spr), min(1, ctr + spr))


def main():
    db = SessionLocal()
    svc = PredictionService(db=db, model="gpt-4o-mini")
    mids = [r[0] for r in (db.query(Match.id).join(MatchOdds, MatchOdds.match_id == Match.id)
            .filter(Match.home_score.isnot(None), MatchOdds.market == "h2h").distinct().all())]
    print(f"Match finished + h2h odds: {len(mids)}", flush=True)

    recs = []
    for i, mid in enumerate(mids):
        if i % 50 == 0:
            print(f"  ... {i}/{len(mids)} (ok={len(recs)})", flush=True)
        try:
            m = db.get(Match, mid)
            actual = "H" if m.home_score > m.away_score else ("A" if m.away_score > m.home_score else "D")
            summ = odds_service.get_odds_summary(mid, db)
            h2h = (summ or {}).get("h2h") or {}
            ih, idr, ia = h2h.get("implied_home"), h2h.get("implied_draw"), h2h.get("implied_away")
            if not (ih and idr and ia):
                continue
            res = svc.predict_by_match_id(mid, backtest=True, use_llm_turn1=False)
            rsn = (res.get("predictions", {}).get("1x2", {}) or {}).get("reasoning", "")
            mt = _POI.search(rsn)
            if not mt:
                continue
            mh, md, ma = float(mt.group(1)), float(mt.group(2)), float(mt.group(3))
            recs.append({
                "mid": mid, "league": m.league, "actual": actual,
                "model": {"H": mh, "D": md, "A": ma},
                "mkt": {"H": ih * 100, "D": idr * 100, "A": ia * 100},
                "is_nt": m.league in _NT_LEAGUES,
            })
        except Exception as e:
            continue

    json.dump(recs, open("validate_market_divergence_results.json", "w"))
    print(f"\nTriple terkumpul: {len(recs)}\n", flush=True)
    analyze(recs)


def analyze(recs):
    def fav(d):
        return max(d, key=d.get)

    for scope, flt in [("SEMUA", lambda r: True), ("LIGA", lambda r: not r["is_nt"]),
                       ("NT", lambda r: r["is_nt"])]:
        rs = [r for r in recs if flt(r)]
        if not rs:
            continue
        # agreement
        agree = [r for r in rs if fav(r["model"]) == fav(r["mkt"])]
        disagree = [r for r in rs if fav(r["model"]) != fav(r["mkt"])]
        ag_c = sum(1 for r in agree if fav(r["model"]) == r["actual"])
        print(f"=== {scope} (n={len(rs)}) ===")
        if agree:
            lo, hi = wilson(ag_c, len(agree))
            print(f"  AGREE (model_fav==mkt_fav) n={len(agree)}: fav benar {ag_c}/{len(agree)}={ag_c/len(agree)*100:.1f}% [{100*lo:.0f}-{100*hi:.0f}]")
        # DISAGREE: model_fav vs mkt_fav, by divergence bucket
        print(f"  DISAGREE n={len(disagree)} — siapa benar, per bucket divergensi:")
        buckets = defaultdict(list)
        for r in disagree:
            mf = fav(r["model"])
            # divergensi = selisih prob model_fav antara model dan pasar
            div = r["model"][mf] - r["mkt"][mf]
            b = ("0-10pp" if div < 10 else "10-20pp" if div < 20 else "20-30pp" if div < 30 else ">30pp")
            buckets[b].append(r)
        for b in ["0-10pp", "10-20pp", "20-30pp", ">30pp"]:
            br = buckets.get(b, [])
            if not br:
                continue
            mfw = sum(1 for r in br if fav(r["model"]) == r["actual"])
            kfw = sum(1 for r in br if fav(r["mkt"]) == r["actual"])
            print(f"    div {b:8s} n={len(br):4d}: model_fav benar {mfw/len(br)*100:4.1f}% | "
                  f"mkt_fav benar {kfw/len(br)*100:4.1f}%")
        print()


if __name__ == "__main__":
    main()
