"""
Backtest persepsi user — Rule #2 & #4 — pooled all-league, Wilson 95% CI.

Untuk tiap match selesai yang punya odds AH (spreads) + totals:
  - main_ah    = garis AH (home perspective) dgn odds paling balanced (view fair pasar)
  - main_total = garis O/U dgn odds paling balanced (ekspektasi total pasar)

Rule #2 ("home voor -1.5 tapi total cuma 3 bola → ambil away +1.5"):
  - bet = AWAY +1.5 (away cover) → MENANG jika home TIDAK menang ≥2 gol (margin ≤ 1)
  - strict : main_ah == -1.5  AND main_total == 3.0
  - relaxed: main_ah <= -1.5  AND main_total <= 3.0   (spirit: fav kuat + game rendah)

Rule #4 ("total 3.5/4 + hdp tipis -¼/-0.5 → BTTS Yes"):
  - bet = BTTS Yes → MENANG jika kedua tim cetak gol
  - strict : main_total in {3.5,4.0} AND main_ah in {-0.5,-0.25}
  - relaxed: main_total >= 3.5     AND |main_ah| <= 0.5

Researcher checks: conditional rate vs BASE RATE + breakeven dari rata-rata odds.
"""
import math
from collections import defaultdict

from backend.models.database import SessionLocal, Match, MatchOdds


def wilson(k: int, n: int, z: float = 1.96):
    if n == 0:
        return (None, None, None)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (round(p * 100, 1), round((center - half) * 100, 1), round((center + half) * 100, 1))


def main():
    db = SessionLocal()
    # kumpulkan odds per match
    finished = {
        m.id: m for m in db.query(Match).filter(
            Match.status == "finished", Match.home_score.isnot(None), Match.away_score.isnot(None)
        ).all()
    }
    odds = db.query(MatchOdds).filter(MatchOdds.match_id.in_(list(finished))).all()
    by_match = defaultdict(lambda: {"spreads": [], "totals": [], "btts": None})
    for o in odds:
        if o.market == "spreads" and o.handicap_line is not None and o.home_odds and o.away_odds:
            by_match[o.match_id]["spreads"].append((float(o.handicap_line), float(o.home_odds), float(o.away_odds)))
        elif o.market == "totals" and o.over_under_line is not None and o.home_odds and o.away_odds:
            by_match[o.match_id]["totals"].append((float(o.over_under_line), float(o.home_odds), float(o.away_odds)))
        elif o.market == "btts" and o.home_odds:
            by_match[o.match_id]["btts"] = float(o.home_odds)  # Yes odds

    rows = []
    for mid, d in by_match.items():
        if not d["spreads"] or not d["totals"]:
            continue
        main_ah = min(d["spreads"], key=lambda x: abs(x[1] - x[2]))      # balanced spread
        main_tot = min(d["totals"], key=lambda x: abs(x[1] - x[2]))       # balanced total
        m = finished[mid]
        hs, as_ = int(m.home_score), int(m.away_score)
        rows.append({
            "ah_line": main_ah[0], "ah_away_odds": main_ah[2],
            "tot_line": main_tot[0],
            "margin": hs - as_, "btts": (hs > 0 and as_ > 0),
            "btts_odds": d["btts"], "league": m.league,
        })

    print(f"Pooled finished matches w/ AH+totals odds: {len(rows)}\n")

    # ── BASE RATES (semua match dgn odds) ───────────────────────────────
    n = len(rows)
    base_margin = sum(1 for r in rows if r["margin"] <= 1)   # home tidak menang ≥2
    base_btts = sum(1 for r in rows if r["btts"])
    print("BASE RATES (unconditional):")
    print(f"  P(home margin ≤1, away+1.5 cover): {wilson(base_margin, n)}  n={n}")
    print(f"  P(BTTS Yes):                       {wilson(base_btts, n)}  n={n}\n")

    def report(name, subset, win_key, odds_key):
        n_s = len(subset)
        if n_s == 0:
            print(f"  {name}: n=0 — tak ada match memenuhi kondisi\n")
            return
        k = sum(1 for r in subset if r[win_key])
        p, lo, hi = wilson(k, n_s)
        odds_vals = [r[odds_key] for r in subset if r.get(odds_key)]
        avg_odds = sum(odds_vals) / len(odds_vals) if odds_vals else None
        be = round(100 / avg_odds, 1) if avg_odds else None
        edge = round(p - be, 1) if be is not None else None
        print(f"  {name}: {k}/{n_s} = {p}%  (Wilson95 {lo}–{hi}%)")
        if be is not None:
            print(f"      avg odds={avg_odds:.2f} → breakeven={be}% | edge={edge:+}% "
                  f"{'✅ LB>BE' if lo and lo > be else '❌ LB≤BE (tak signifikan)'}")
        print()

    for r in rows:
        r["win2"] = r["margin"] <= 1
    print("══ RULE #2 — away +1.5 (menang jika home margin ≤1) ══")
    report("STRICT  (ah==-1.5 & total==3.0)",
           [r for r in rows if r["ah_line"] == -1.5 and r["tot_line"] == 3.0], "win2", "ah_away_odds")
    report("RELAXED (ah<=-1.5 & total<=3.0)",
           [r for r in rows if r["ah_line"] <= -1.5 and r["tot_line"] <= 3.0], "win2", "ah_away_odds")
    report("WIDER   (ah<=-1.0 & total<=3.0)",
           [r for r in rows if r["ah_line"] <= -1.0 and r["tot_line"] <= 3.0], "win2", "ah_away_odds")

    print("══ RULE #4 — BTTS Yes ══")
    report("STRICT  (total∈{3.5,4.0} & ah∈{-0.5,-0.25})",
           [r for r in rows if r["tot_line"] in (3.5, 4.0) and r["ah_line"] in (-0.5, -0.25)], "btts", "btts_odds")
    report("RELAXED (total>=3.5 & |ah|<=0.5)",
           [r for r in rows if r["tot_line"] >= 3.5 and abs(r["ah_line"]) <= 0.5], "btts", "btts_odds")
    report("WIDER   (total>=3.0 & |ah|<=0.5)",
           [r for r in rows if r["tot_line"] >= 3.0 and abs(r["ah_line"]) <= 0.5], "btts", "btts_odds")


if __name__ == "__main__":
    main()
