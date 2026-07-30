"""
Phase 1: BB Priors Re-calibration Audit.
Queries DB for all finished matches with best_bet, evaluates correctness,
computes per-selection accuracy with Wilson CI.

Usage: venv/bin/python -u bb_prior_audit.py
"""
import json
import math
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(__file__))
from dotenv import load_dotenv
load_dotenv()

from sqlalchemy import exists

from backend.models.database import SessionLocal, Match, Prediction


# ── Evaluation (mirrors prediction_service._evaluate_prediction) ──

def eval_ou(selection: str, hs: int, as_: int) -> bool | None:
    parts = selection.split()
    if len(parts) != 2:
        return None
    direction, line = parts[0], float(parts[1])
    total = hs + as_
    if direction == "Over":
        return total > line
    elif direction == "Under":
        return total < line
    return None


def eval_ah(selection: str, hs: int, as_: int) -> bool | None:
    parts = selection.split()
    if len(parts) != 2:
        return None
    side, line = parts[0], float(parts[1])
    if side not in ("Home", "Away"):
        return None

    def adj(l):
        return (hs + l) - as_ if side == "Home" else (as_ + l) - hs

    frac = abs(abs(line) % 1)
    is_quarter = abs(frac - 0.25) < 0.01 or abs(frac - 0.75) < 0.01

    if is_quarter:
        low, high = line - 0.25, line + 0.25
        ad_low, ad_high = adj(low), adj(high)
        is_whole_low = abs(low - round(low)) < 1e-9
        is_whole_high = abs(high - round(high)) < 1e-9
        push_low = is_whole_low and abs(ad_low) < 1e-9
        push_high = is_whole_high and abs(ad_high) < 1e-9
        win_low = ad_low > 1e-9
        win_high = ad_high > 1e-9

        if win_low and win_high: return True
        if not win_low and not push_low and not win_high and not push_high:
            return False
        if (win_low and push_high) or (push_low and win_high):
            return True
        if (not win_low and not push_low and push_high) or (push_low and not win_high and not push_high):
            return False
        return None
    else:
        adj_diff = adj(line)
        if abs(adj_diff) < 1e-9:
            return None  # push
        return adj_diff > 0


def eval_btts(selection: str, hs: int, as_: int) -> bool | None:
    btts_actual = hs > 0 and as_ > 0
    if selection == "Yes":
        return btts_actual
    elif selection == "No":
        return not btts_actual
    return None


def eval_eu(selection: str, hs: int, as_: int) -> bool | None:
    parts = selection.split()
    if len(parts) != 2:
        return None
    side, line = parts[0], float(parts[1])
    if side not in ("Home", "Away"):
        return None
    adj_diff = (hs + line) - as_ if side == "Home" else (as_ + line) - hs
    return adj_diff > 0


def eval_1x2(selection: str, hs: int, as_: int) -> bool | None:
    actual = "Home" if hs > as_ else "Draw" if hs == as_ else "Away"
    return selection == actual


EVALUATORS = {
    "over_under": eval_ou,
    "asian_handicap": eval_ah,
    "btts": eval_btts,
    "eu_handicap": eval_eu,
    "1x2": eval_1x2,
}


def wilson_ci(wins: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = wins / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    spread = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / d
    return (max(0, centre - spread), min(1, centre + spread))


# ── Core leagues for AH audit ──
CORE_LEAGUES = {
    "Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1",
    "Eredivisie", "Primeira Liga", "Champions League", "Europa League",
}


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Audit prior BB per selection (Wilson CI).")
    parser.add_argument(
        "--include-orphans", action="store_true",
        help="IKUTKAN match ber-best_bet tanpa satu pun baris `predictions` "
             "(perilaku LAMA yang terkontaminasi — hanya untuk pembanding A/B)",
    )
    args = parser.parse_args()

    db = SessionLocal()
    q = db.query(Match).filter(
        Match.best_bet.isnot(None),
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
    )
    # `Match.best_bet` bisa terisi TANPA baris `predictions` — itu artefak run
    # backtest no-persist SEBELUM fix isolasi (audit kelas-1 #1): blok penulis
    # `match.best_bet` dulu jalan unconditional sementara Prediction/AccuracyLog
    # sudah di-guard `persist`. Terukur 2026-07-29: 810 dari 3.886 match
    # ber-best_bet (21%) berbentuk begitu, SEMUANYA finished → semuanya lolos ke
    # audit ini dan ikut membentuk prior yang di-hardcode di `market_service`.
    # Prior produksi karena itu sebagian ter-fit di residu eksperimen, bukan
    # keputusan produksi. Jejaknya tak bisa dipulihkan (AccuracyLog match-match
    # itu sudah terhapus run pra-isolasi) — yang bisa dilakukan hanya
    # MENGECUALIKANNYA.
    _orphan_filter = ~exists().where(Prediction.match_id == Match.id)
    n_orphans = q.filter(_orphan_filter).count()
    if not args.include_orphans:
        q = q.filter(exists().where(Prediction.match_id == Match.id))
    matches = q.all()

    _mode = "LAMA/terkontaminasi" if args.include_orphans else "bersih (orphan di-exclude)"
    print(f"\n{'='*80}")
    print(f"  BB PRIORS RE-CALIBRATION AUDIT — {len(matches)} finished matches with best_bet")
    print(f"  mode: {_mode} | artefak best_bet-tanpa-prediksi terdeteksi: {n_orphans}")
    print(f"{'='*80}\n")

    # ── Collect BB data ──
    bb_data = []
    for m in matches:
        try:
            bb = json.loads(m.best_bet) if isinstance(m.best_bet, str) else m.best_bet
        except (json.JSONDecodeError, TypeError):
            continue
        if not bb or not bb.get("market") or not bb.get("selection"):
            continue

        market = bb["market"]
        selection = bb["selection"]
        conf = bb.get("confidence", 0)
        evaluator = EVALUATORS.get(market)
        if not evaluator:
            continue

        correct = evaluator(selection, m.home_score, m.away_score)
        if correct is None:
            continue

        bb_data.append({
            "market": market,
            "selection": selection,
            "confidence": conf,
            "correct": correct,
            "league": m.league,
            "match": f"{m.home_team} vs {m.away_team}",
            "score": f"{m.home_score}-{m.away_score}",
        })

    print(f"  Evaluable BB predictions: {len(bb_data)}\n")

    # ── 1. Overall BB accuracy ──
    total = len(bb_data)
    wins = sum(1 for r in bb_data if r["correct"])
    lo, hi = wilson_ci(wins, total)
    print(f"{'─'*80}")
    print(f"  1. OVERALL BB ACCURACY")
    print(f"{'─'*80}")
    print(f"  {wins}/{total} = {100*wins/total:.1f}% [{100*lo:.1f}-{100*hi:.1f}%]\n")

    # ── 2. BB accuracy by market ──
    print(f"{'─'*80}")
    print(f"  2. BB ACCURACY BY MARKET")
    print(f"{'─'*80}")
    by_market = defaultdict(lambda: {"n": 0, "wins": 0})
    for r in bb_data:
        by_market[r["market"]]["n"] += 1
        by_market[r["market"]]["wins"] += 1 if r["correct"] else 0

    for mkt, d in sorted(by_market.items(), key=lambda x: -x[1]["n"]):
        lo, hi = wilson_ci(d["wins"], d["n"])
        print(f"  {mkt:20s}  {d['wins']:4d}/{d['n']:4d} = {100*d['wins']/d['n']:5.1f}%  [{100*lo:.1f}-{100*hi:.1f}%]")
    print()

    # ── 3. O/U accuracy by selection ──
    print(f"{'─'*80}")
    print(f"  3. O/U BB ACCURACY BY SELECTION")
    print(f"{'─'*80}")
    ou_data = [r for r in bb_data if r["market"] == "over_under"]
    by_sel = defaultdict(lambda: {"n": 0, "wins": 0})
    for r in ou_data:
        by_sel[r["selection"]]["n"] += 1
        by_sel[r["selection"]]["wins"] += 1 if r["correct"] else 0

    for sel, d in sorted(by_sel.items(), key=lambda x: -x[1]["n"]):
        lo, hi = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        print(f"  {sel:20s}  {d['wins']:4d}/{d['n']:4d} = {pct:5.1f}%  [{100*lo:.1f}-{100*hi:.1f}%]  prior_rec={lo:.2f}")
    print()

    # ── 4. AH accuracy by exact selection ──
    print(f"{'─'*80}")
    print(f"  4. AH BB ACCURACY BY SELECTION")
    print(f"{'─'*80}")
    ah_data = [r for r in bb_data if r["market"] == "asian_handicap"]
    by_sel_ah = defaultdict(lambda: {"n": 0, "wins": 0})
    for r in ah_data:
        by_sel_ah[r["selection"]]["n"] += 1
        by_sel_ah[r["selection"]]["wins"] += 1 if r["correct"] else 0

    for sel, d in sorted(by_sel_ah.items(), key=lambda x: -x[1]["n"]):
        lo, hi = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        print(f"  {sel:20s}  {d['wins']:4d}/{d['n']:4d} = {pct:5.1f}%  [{100*lo:.1f}-{100*hi:.1f}%]  prior_rec={lo:.2f}")
    print()

    # ── 5. AH accuracy: core vs non-core leagues ──
    print(f"{'─'*80}")
    print(f"  5. AH BB ACCURACY: CORE vs NON-CORE LEAGUES")
    print(f"{'─'*80}")
    for label, filt in [("CORE", True), ("NON-CORE", False)]:
        subset = [r for r in ah_data if (r["league"] in CORE_LEAGUES) == filt]
        by_sel_sub = defaultdict(lambda: {"n": 0, "wins": 0})
        for r in subset:
            by_sel_sub[r["selection"]]["n"] += 1
            by_sel_sub[r["selection"]]["wins"] += 1 if r["correct"] else 0
        print(f"\n  {label} (n={len(subset)}):")
        for sel, d in sorted(by_sel_sub.items(), key=lambda x: -x[1]["n"]):
            lo, hi = wilson_ci(d["wins"], d["n"])
            pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
            tag = " ⚠" if pct < 55 and d["n"] >= 20 else ""
            print(f"    {sel:20s}  {d['wins']:4d}/{d['n']:4d} = {pct:5.1f}%  [{100*lo:.1f}-{100*hi:.1f}%]{tag}")
    print()

    # ── 6. BTTS accuracy ──
    print(f"{'─'*80}")
    print(f"  6. BTTS BB ACCURACY BY SELECTION")
    print(f"{'─'*80}")
    btts_data = [r for r in bb_data if r["market"] == "btts"]
    by_sel_btts = defaultdict(lambda: {"n": 0, "wins": 0})
    for r in btts_data:
        by_sel_btts[r["selection"]]["n"] += 1
        by_sel_btts[r["selection"]]["wins"] += 1 if r["correct"] else 0
    for sel, d in sorted(by_sel_btts.items(), key=lambda x: -x[1]["n"]):
        lo, hi = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        print(f"  {sel:20s}  {d['wins']:4d}/{d['n']:4d} = {pct:5.1f}%  [{100*lo:.1f}-{100*hi:.1f}%]")
    print()

    # ── 7. BB accuracy by confidence bucket ──
    print(f"{'─'*80}")
    print(f"  7. BB ACCURACY BY CONFIDENCE BUCKET")
    print(f"{'─'*80}")
    conf_buckets = defaultdict(lambda: {"n": 0, "wins": 0})
    for r in bb_data:
        bucket = round(r["confidence"], 2)
        conf_buckets[bucket]["n"] += 1
        conf_buckets[bucket]["wins"] += 1 if r["correct"] else 0

    for bucket, d in sorted(conf_buckets.items()):
        lo, hi = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        cal = "✓" if abs(pct/100 - bucket) < 0.08 else ("⚠ UNDER" if pct/100 > bucket else "⚠ OVER")
        print(f"  conf={bucket:.2f}  {d['wins']:4d}/{d['n']:4d} = {pct:5.1f}%  [{100*lo:.1f}-{100*hi:.1f}%]  {cal}")
    print()

    # ── 8. O/U accuracy by league (top leagues) ──
    print(f"{'─'*80}")
    print(f"  8. O/U BB ACCURACY BY LEAGUE (top 10)")
    print(f"{'─'*80}")
    ou_by_league = defaultdict(lambda: {"n": 0, "wins": 0})
    for r in ou_data:
        ou_by_league[r["league"]]["n"] += 1
        ou_by_league[r["league"]]["wins"] += 1 if r["correct"] else 0
    for lg, d in sorted(ou_by_league.items(), key=lambda x: -x[1]["n"])[:10]:
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        print(f"  {lg:30s}  {d['wins']:4d}/{d['n']:4d} = {pct:5.1f}%")
    print()

    # ── 9. Summary: recommended priors ──
    print(f"{'='*80}")
    print(f"  RECOMMENDED PRIORS (Wilson CI lower bound)")
    print(f"{'='*80}")

    print("\n  O/U:")
    for sel, d in sorted(by_sel.items(), key=lambda x: -x[1]["n"]):
        lo, _ = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        action = "HARD EXCLUDE" if pct < 40 else f"prior={lo:.2f}"
        print(f"    {sel:20s}  {pct:5.1f}% (n={d['n']:4d})  → {action}")

    print("\n  AH:")
    for sel, d in sorted(by_sel_ah.items(), key=lambda x: -x[1]["n"]):
        lo, _ = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        action = "HARD EXCLUDE" if pct < 55 else f"prior={lo:.2f}"
        print(f"    {sel:20s}  {pct:5.1f}% (n={d['n']:4d})  → {action}")

    print("\n  BTTS:")
    for sel, d in sorted(by_sel_btts.items(), key=lambda x: -x[1]["n"]):
        lo, _ = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        print(f"    {sel:20s}  {pct:5.1f}% (n={d['n']:4d})  → prior={lo:.2f}")

    print()
    db.close()


if __name__ == "__main__":
    main()
