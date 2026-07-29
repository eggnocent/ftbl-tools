"""
Backtest 44 WC 2026 group stage matches (ID 15766-15809) — full LLM pipeline.
Use: venv/bin/python -u backtest_wc26_full.py
"""

import logging
import os
import sys
import time
from datetime import datetime

# Load .env sebelum apapun agar LLM_PROVIDER=openai terbaca
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

logging.basicConfig(
    level=logging.WARNING,
    format="%(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
# Mute noisy loggers
for noisy in ["sqlalchemy", "httpx", "httpcore", "urllib3", "openai", "hpack"]:
    logging.getLogger(noisy).setLevel(logging.ERROR)

from backend.models.database import SessionLocal, Match
from backend.services.prediction_service import PredictionService

WC26_IDS = list(range(15766, 15810))  # 15766..15809 inclusive = 44 matches

# ── AH quarter-ball evaluator ─────────────────────────────────────────────────
def eval_ah(hs, as_, side, line):
    margin = (hs - as_) if side == "Home" else (as_ - hs)
    line = abs(line)
    frac = line % 0.5
    if frac == 0.25:  # quarter ball between N and N+0.5
        lo, hi = line - 0.25, line + 0.25
        win_lo = margin > lo
        win_hi = margin > hi
        push_lo = margin == lo
        push_hi = margin == hi
        # Each half-bet on lo and hi
        if win_lo and win_hi:
            return "WIN"
        if (win_lo and push_hi) or (push_lo and win_hi):
            return "HALF-WIN"
        if push_lo and push_hi:
            return "PUSH"
        if (win_lo and not win_hi and not push_hi) or (not win_lo and not push_lo and win_hi):
            return "HALF-LOSE"
        return "LOSE"
    # Half-ball or whole
    if margin > line:
        return "WIN"
    if margin == line and line % 1 == 0:
        return "PUSH"
    return "LOSE"


def eval_bb(bb, hs, as_):
    """Return True/False/None (None=push/half-win/half-lose evaluable as 0.5)."""
    if not bb:
        return None
    market = bb.get("market", "")
    sel = bb.get("selection", "")
    total = hs + as_

    if market == "over_under":
        parts = sel.split()
        direction, line = parts[0], float(parts[1])
        return (total > line) if direction == "Over" else (total < line)

    if market == "asian_handicap":
        parts = sel.split()
        side, line = parts[0], float(parts[1])
        r = eval_ah(hs, as_, side, line)
        if r == "WIN":
            return True
        if r == "LOSE":
            return False
        return None  # PUSH / HALF-WIN / HALF-LOSE

    if market == "eu_handicap":
        # FIX B4 (2026-07-28): evaluator ini dulu DIVERGEN dari produksi
        # (`prediction_service._evaluate_prediction`, cabang eu_handicap) dalam DUA hal:
        #   1. `abs(line)` → EU "-1" dinilai seperti "+1", bet yang sama sekali berbeda
        #      (menang ≥2 gol vs menang-atau-seri).
        #   2. `adj == 0 → None` (push) → padahal EU itu 3-arah: seri setelah handicap
        #      = LOSS. Produksi: `return _adj(line) > 0`. Kontras dgn AH tepat di atas
        #      yang memang push (refund) di garis bulat.
        # Efeknya semua kesimpulan EU dari skrip ini invalid sampai difix.
        parts = sel.split()
        side, line = parts[0], float(parts[1])
        adj = (hs + line) - as_ if side == "Home" else (as_ + line) - hs
        return adj > 0

    if market == "1x2":
        if sel == "Home":
            return hs > as_
        if sel == "Away":
            return as_ > hs
        if sel == "Draw":
            return hs == as_
        return None

    if market == "btts":
        both = hs > 0 and as_ > 0
        if sel in ("Yes", "BTTS Yes"):
            return both
        return not both

    if market == "double_chance":
        if sel == "1X":
            return hs >= as_
        if sel == "X2":
            return as_ >= hs
        if sel == "12":
            return hs != as_
        return None

    return None


def run():
    db = SessionLocal()
    svc = PredictionService(db)

    matches = (
        db.query(Match)
        .filter(Match.id.in_(WC26_IDS), Match.home_score != None)
        .order_by(Match.id)
        .all()
    )
    print(f"\n{'='*60}")
    print(f"WC 2026 Full-Pipeline Backtest — {len(matches)} matches")
    print(f"Start: {datetime.now().strftime('%H:%M:%S')}")
    print(f"{'='*60}\n")

    results = []
    bb_hits = []   # (match_id, home, away, market, sel, conf, edge, correct, score)
    errors = []

    for i, m in enumerate(matches, 1):
        tag = f"[{i:02d}/{len(matches)}] {m.id}: {m.home_team[:10]}v{m.away_team[:10]}"
        sys.stdout.write(f"{tag} … ")
        sys.stdout.flush()
        t0 = time.time()

        try:
            result = svc.predict_by_match_id(
                m.id,
                backtest=True,
                use_llm_turn1=True,   # pipeline utama
                persist=False,
            )
            bb = result.get("best_bet")
            elapsed = time.time() - t0
            correct = eval_bb(bb, m.home_score, m.away_score) if bb else None

            if bb:
                bb_hits.append({
                    "id": m.id,
                    "match": f"{m.home_team} vs {m.away_team}",
                    "score": f"{m.home_score}-{m.away_score}",
                    "market": bb.get("market"),
                    "sel": bb.get("selection"),
                    "conf": bb.get("confidence"),
                    "edge": bb.get("edge"),
                    "correct": correct,
                })
                sym = "✓" if correct is True else ("✗" if correct is False else "½")
                print(f"{elapsed:.0f}s | BB={bb.get('market')} {bb.get('selection')} conf={bb.get('confidence', 0):.2f} → {sym}")
            else:
                print(f"{elapsed:.0f}s | NO BB")

        except Exception as e:
            elapsed = time.time() - t0
            print(f"{elapsed:.0f}s | ERROR: {e}")
            errors.append((m.id, str(e)))

    db.close()

    # ── Summary ───────────────────────────────────────────────────────────────
    print(f"\n{'='*60}")
    print(f"WC 2026 Backtest — RESULTS")
    print(f"{'='*60}")
    print(f"Matches run  : {len(matches)}")
    print(f"Errors       : {len(errors)}")
    print(f"Matches w/BB : {len(bb_hits)}")
    print(f"No BB        : {len(matches) - len(bb_hits) - len(errors)}")

    wins = [r for r in bb_hits if r["correct"] is True]
    losses = [r for r in bb_hits if r["correct"] is False]
    pushes = [r for r in bb_hits if r["correct"] is None]

    evaluable = wins + losses
    print(f"\nBB accuracy  : {len(wins)}/{len(evaluable)} = "
          f"{len(wins)/len(evaluable)*100:.1f}%" if evaluable else "\nNo evaluable BB picks")
    print(f"Pushes/half  : {len(pushes)}")

    # Per-market breakdown
    markets = {}
    for r in bb_hits:
        mkt = r["market"]
        if mkt not in markets:
            markets[mkt] = {"W": 0, "L": 0, "P": 0}
        if r["correct"] is True:
            markets[mkt]["W"] += 1
        elif r["correct"] is False:
            markets[mkt]["L"] += 1
        else:
            markets[mkt]["P"] += 1

    print(f"\nPer-market breakdown:")
    for mkt, s in sorted(markets.items()):
        ev = s["W"] + s["L"]
        pct = f"{s['W']/ev*100:.1f}%" if ev else "n/a"
        print(f"  {mkt:<20s}: {s['W']}W {s['L']}L {s['P']}P  acc={pct}")

    # Individual picks
    print(f"\nIndividual BB picks:")
    for r in bb_hits:
        sym = "✓" if r["correct"] is True else ("✗" if r["correct"] is False else "½")
        print(f"  {sym} [{r['id']}] {r['match']:<30s} {r['score']:<5s} "
              f"| {r['market']} {r['sel']} conf={r['conf']:.2f} edge={r['edge']}")

    if errors:
        print(f"\nErrors:")
        for mid, err in errors:
            print(f"  [{mid}] {err}")


if __name__ == "__main__":
    run()
