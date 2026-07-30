"""
Retroactive BB Re-scoring.
Loads existing per-market predictions from DB, applies the NEW BB scoring
system (Phase 1-4 priors + hard exclusions), and compares old vs new BB accuracy.

Usage: venv/bin/python -u bb_rescore.py
"""
import json
import math
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(__file__))
from dotenv import load_dotenv
load_dotenv()

from sqlalchemy import exists, text
from backend.models.database import SessionLocal, Match, Prediction


# ── Evaluation functions (same as bb_prior_audit.py) ──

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
            return None
        return adj_diff > 0


def eval_btts(selection: str, hs: int, as_: int) -> bool | None:
    btts_actual = hs > 0 and as_ > 0
    if selection == "Yes":
        return btts_actual
    elif selection == "No":
        return not btts_actual
    return None


def eval_1x2(selection: str, hs: int, as_: int) -> bool | None:
    actual = "Home" if hs > as_ else "Draw" if hs == as_ else "Away"
    return selection == actual


def eval_eu(selection: str, hs: int, as_: int) -> bool | None:
    parts = selection.split()
    if len(parts) != 2:
        return None
    side, line = parts[0], float(parts[1])
    if side not in ("Home", "Away"):
        return None
    adj_diff = (hs + line) - as_ if side == "Home" else (as_ + line) - hs
    return adj_diff > 0


EVALUATORS = {
    "over_under": eval_ou,
    "asian_handicap": eval_ah,
    "btts": eval_btts,
    "1x2": eval_1x2,
    "eu_handicap": eval_eu,
}

def wilson_ci(wins: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = wins / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    spread = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / d
    return (max(0, centre - spread), min(1, centre + spread))


# ── NEW BB Scoring System (from market_service.py Phase 1-4) ──

_OU_PRIOR = {
    "Under 3.5": 0.72, "Over 2.5": 0.61, "Under 2.5": 0.56,
    "Under 1.5": 0.55, "Over 1.5": 0.55,
    "Under 3.25": 0.60,
}
_OU_DEFAULT_PRIOR = 0.60

_AH_PRIOR = {
    "Home -0.75": 0.83, "Home -0.50": 0.74, "Home -0.25": 0.59,
    "Away +0.75": 0.72, "Away -0.75": 0.77, "Away -0.50": 0.68,
}
_AH_DEFAULT_PRIOR = 0.60

# Hard-excluded AH selections
_AH_HARD_EXCLUDED = {"Away +0.50", "Away -0.25"}

# Markets never BB
_ALWAYS_EXCLUDED = {"1x2", "eu_handicap"}


def new_bb_pick(predictions: dict[str, dict], old_bb: dict) -> dict:
    """
    Given per-market predictions, apply new BB scoring and return new best bet.
    predictions: {market_type: {"selection": str, "confidence": float}}
    """
    excluded = set(_ALWAYS_EXCLUDED)

    candidates = {}
    for mkt, pred in predictions.items():
        if mkt in excluded:
            continue
        sel = pred.get("selection", "")
        conf = pred.get("confidence", 0)
        if conf <= 0:
            continue

        if mkt == "over_under":
            # Over 3.5 hard exclude
            if sel == "Over 3.5":
                continue
            prior = _OU_PRIOR.get(sel, _OU_DEFAULT_PRIOR)

        elif mkt == "asian_handicap":
            # AH hard exclusions
            if sel in _AH_HARD_EXCLUDED:
                continue
            # |line| >= 1.00 hard exclude
            parts = sel.split()
            if len(parts) == 2:
                try:
                    line_abs = abs(float(parts[1]))
                    if line_abs >= 1.00:
                        continue
                except ValueError:
                    continue
            prior = _AH_PRIOR.get(sel, _AH_DEFAULT_PRIOR)

        elif mkt == "btts":
            # BTTS: only Yes with conf >= 0.65
            if sel != "Yes" or conf < 0.65:
                continue
            prior = 0.57

        else:
            continue

        candidates[mkt] = {
            "selection": sel,
            "confidence": conf,
            "prior": prior,
            "score": conf * prior,
        }

    if not candidates:
        # Fallback: use old BB
        return old_bb

    best_mkt = max(candidates, key=lambda k: candidates[k]["score"])
    return {
        "market": best_mkt,
        "selection": candidates[best_mkt]["selection"],
        "confidence": candidates[best_mkt]["confidence"],
        "prior": candidates[best_mkt]["prior"],
        "score": candidates[best_mkt]["score"],
    }


def main():
    db = SessionLocal()

    # Load all finished matches with best_bet.
    # Exclude match ber-`best_bet` TANPA baris `predictions` — artefak run backtest
    # no-persist pra-fix isolasi (audit kelas-1 #1); 810 dari 3.886 per 2026-07-29.
    # Skrip ini me-rescore DARI baris predictions, jadi match tsb tak menyumbang data
    # apa pun tapi menggelembungkan hitungan di header (dan bikin angka tak
    # sebanding dgn bb_prior_audit.py yang kini juga mengecualikannya).
    matches = db.query(Match).filter(
        Match.best_bet.isnot(None),
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
        exists().where(Prediction.match_id == Match.id),
    ).all()

    print(f"\n{'='*90}")
    print(f"  RETROACTIVE BB RE-SCORING — {len(matches)} finished matches")
    print(f"{'='*90}\n")

    old_wins = 0
    old_total = 0
    new_wins = 0
    new_total = 0
    both_changed = 0
    improved = 0  # old wrong → new right
    regressed = 0  # old right → new wrong
    same = 0

    # Track per-market distribution
    old_market_dist = defaultdict(int)
    new_market_dist = defaultdict(int)
    old_market_wins = defaultdict(int)
    new_market_wins = defaultdict(int)

    # Track specific transitions
    transitions = defaultdict(lambda: {"n": 0, "old_wins": 0, "new_wins": 0})

    for m in matches:
        try:
            bb = json.loads(m.best_bet) if isinstance(m.best_bet, str) else m.best_bet
        except (json.JSONDecodeError, TypeError):
            continue
        if not bb or not bb.get("market") or not bb.get("selection"):
            continue

        old_market = bb["market"]
        old_selection = bb["selection"]
        old_conf = bb.get("confidence", 0)

        evaluator = EVALUATORS.get(old_market)
        if not evaluator:
            continue
        old_correct = evaluator(old_selection, m.home_score, m.away_score)
        if old_correct is None:
            continue

        # Load all predictions for this match
        preds = db.query(Prediction).filter(Prediction.match_id == m.id).all()
        pred_dict = {}
        for p in preds:
            pred_dict[p.prediction_type] = {
                "selection": p.prediction_value,
                "confidence": p.confidence or 0,
            }

        # Apply new BB scoring
        new_bb = new_bb_pick(pred_dict, bb)
        new_market = new_bb.get("market", old_market)
        new_selection = new_bb.get("selection", old_selection)

        new_evaluator = EVALUATORS.get(new_market)
        if not new_evaluator:
            continue
        new_correct = new_evaluator(new_selection, m.home_score, m.away_score)
        if new_correct is None:
            continue

        old_total += 1
        new_total += 1
        if old_correct:
            old_wins += 1
        if new_correct:
            new_wins += 1

        old_market_dist[old_market] += 1
        new_market_dist[new_market] += 1
        if old_correct:
            old_market_wins[old_market] += 1
        if new_correct:
            new_market_wins[new_market] += 1

        if old_market != new_market or old_selection != new_selection:
            both_changed += 1
            if not old_correct and new_correct:
                improved += 1
            elif old_correct and not new_correct:
                regressed += 1
        else:
            same += 1

        # Track transition
        trans_key = f"{old_market}:{old_selection} → {new_market}:{new_selection}"
        transitions[trans_key]["n"] += 1
        transitions[trans_key]["old_wins"] += 1 if old_correct else 0
        transitions[trans_key]["new_wins"] += 1 if new_correct else 0

    print(f"  Evaluable matches: {old_total}\n")

    # ── 1. Overall comparison ──
    old_lo, old_hi = wilson_ci(old_wins, old_total)
    new_lo, new_hi = wilson_ci(new_wins, new_total)
    delta = (new_wins / new_total - old_wins / old_total) * 100 if new_total > 0 else 0
    print(f"{'─'*90}")
    print(f"  1. OVERALL BB ACCURACY")
    print(f"{'─'*90}")
    print(f"  OLD: {old_wins}/{old_total} = {100*old_wins/old_total:.1f}% [{100*old_lo:.1f}-{100*old_hi:.1f}%]")
    print(f"  NEW: {new_wins}/{new_total} = {100*new_wins/new_total:.1f}% [{100*new_lo:.1f}-{100*new_hi:.1f}%]")
    print(f"  Delta: {delta:+.1f}pp")
    print()

    # ── 2. Change breakdown ──
    print(f"{'─'*90}")
    print(f"  2. CHANGE BREAKDOWN")
    print(f"{'─'*90}")
    print(f"  Unchanged: {same} ({100*same/old_total:.1f}%)")
    print(f"  Changed:   {both_changed} ({100*both_changed/old_total:.1f}%)")
    print(f"    Improved:  {improved} (old wrong → new right)")
    print(f"    Regressed: {regressed} (old right → new wrong)")
    net = improved - regressed
    print(f"    Net:       {net:+d}")
    print()

    # ── 3. Market distribution shift ──
    print(f"{'─'*90}")
    print(f"  3. MARKET DISTRIBUTION SHIFT")
    print(f"{'─'*90}")
    all_markets = sorted(set(list(old_market_dist.keys()) + list(new_market_dist.keys())))
    print(f"  {'Market':20s}  {'Old n':>7s}  {'Old %':>7s}  {'Old acc':>7s}  {'New n':>7s}  {'New %':>7s}  {'New acc':>7s}")
    for mkt in all_markets:
        old_n = old_market_dist.get(mkt, 0)
        new_n = new_market_dist.get(mkt, 0)
        old_pct = 100 * old_n / old_total if old_total > 0 else 0
        new_pct = 100 * new_n / new_total if new_total > 0 else 0
        old_acc = 100 * old_market_wins.get(mkt, 0) / old_n if old_n > 0 else 0
        new_acc = 100 * new_market_wins.get(mkt, 0) / new_n if new_n > 0 else 0
        print(f"  {mkt:20s}  {old_n:7d}  {old_pct:6.1f}%  {old_acc:6.1f}%  {new_n:7d}  {new_pct:6.1f}%  {new_acc:6.1f}%")
    print()

    # ── 4. Top transitions (where BB changed) ──
    print(f"{'─'*90}")
    print(f"  4. TOP TRANSITIONS (BB changed)")
    print(f"{'─'*90}")
    changed_trans = {k: v for k, v in transitions.items()
                     if k.split(" → ")[0] != k.split(" → ")[1]}
    for trans, d in sorted(changed_trans.items(), key=lambda x: -x[1]["n"])[:20]:
        old_pct = 100 * d["old_wins"] / d["n"]
        new_pct = 100 * d["new_wins"] / d["n"]
        delta_t = new_pct - old_pct
        marker = "✓" if delta_t > 0 else "✗" if delta_t < 0 else "="
        print(f"  {marker} {trans:55s}  n={d['n']:4d}  old={old_pct:5.1f}%  new={new_pct:5.1f}%  Δ={delta_t:+5.1f}pp")
    print()

    # ── 5. Excluded selections impact ──
    print(f"{'─'*90}")
    print(f"  5. IMPACT OF HARD EXCLUSIONS")
    print(f"{'─'*90}")
    excluded_sels = {"Over 3.5", "Away +0.50", "Away -0.25"}
    for sel in excluded_sels:
        # Find transitions where old selection was this excluded one
        relevant = {k: v for k, v in transitions.items() if sel in k.split(" → ")[0]}
        total_n = sum(v["n"] for v in relevant.values())
        total_old_w = sum(v["old_wins"] for v in relevant.values())
        total_new_w = sum(v["new_wins"] for v in relevant.values())
        if total_n > 0:
            old_pct = 100 * total_old_w / total_n
            new_pct = 100 * total_new_w / total_n
            print(f"  {sel:20s}  n={total_n:4d}  old={old_pct:5.1f}% → new={new_pct:5.1f}%  Δ={new_pct-old_pct:+5.1f}pp")
    print()

    db.close()


if __name__ == "__main__":
    main()
