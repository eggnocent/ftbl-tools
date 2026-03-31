"""
Phase C: Full Pipeline A/B Backtest — Framework B vs Poisson-only.

Runs each match TWICE through the full predict pipeline:
  Run A: use_llm_turn1=false (Poisson-only baseline)
  Run B: use_llm_turn1=true  (Framework B with LLM)

Same DB state for both runs → clean controlled A/B comparison.

Usage:
  venv/bin/python -u backtest_ab.py [--per-league 25] [--league "Premier League"]
  venv/bin/python -u backtest_ab.py --resume  # resume dari file results
"""
import argparse
import json
import math
import os
import threading
import time
from collections import defaultdict

import requests

parser = argparse.ArgumentParser()
parser.add_argument("--league", type=str, default=None, help="Single league filter")
parser.add_argument("--per-league", type=int, default=25, help="Matches per league (default 25)")
parser.add_argument("--resume", action="store_true", help="Resume from existing results file")
args = parser.parse_args()

API = "http://localhost:8001/api"
POLL_INTERVAL = 3
TIMEOUT = 300  # 5 min per predict (LLM can be slow)
OUTPUT_FILE = "backtest_ab_results.json"

LEAGUES = ["Premier League", "La Liga", "Bundesliga"]
MARKETS = ["1x2", "asian_handicap", "over_under", "btts", "eu_handicap"]
MARKET_LABELS = {
    "asian_handicap": "AH", "btts": "BTTS", "over_under": "O/U",
    "1x2": "1X2", "eu_handicap": "EU HDP",
}

_print_lock = threading.Lock()
def _pprint(*a, **kw):
    with _print_lock:
        print(*a, **kw)


def load_match_ids() -> list[tuple[int, str, str, str]]:
    """Return [(match_id, league, home, away), ...]"""
    from backend.models.database import SessionLocal, Match, Prediction
    from sqlalchemy import desc

    db = SessionLocal()
    try:
        leagues = [args.league] if args.league else LEAGUES
        result = []
        for liga in leagues:
            rows = (
                db.query(Match.id, Match.home_team, Match.away_team, Match.match_date, Match.best_bet)
                .join(Prediction, Match.id == Prediction.match_id)
                .filter(
                    Match.status == "finished",
                    Match.home_score.isnot(None),
                    Prediction.prediction_type == "asian_handicap",
                    Match.best_bet.isnot(None),
                    Match.league == liga,
                )
                .order_by(desc(Match.match_date))
                .all()
            )
            # Deduplicate
            seen = {}
            for mid, home, away, mdate, bb_json in rows:
                key = (home.lower(), away.lower(), str(mdate)[:10])
                if key not in seen:
                    seen[key] = (mid, home, away)
            taken = list(seen.values())[:args.per_league]
            for mid, home, away in taken:
                result.append((mid, liga, home, away))
            print(f"  {liga}: {len(taken)} matches selected", flush=True)
        return result
    finally:
        db.close()


def predict_one(match_id: int, use_llm: bool) -> dict | None:
    """Submit prediction and poll for result."""
    try:
        r = requests.post(
            f"{API}/predict/{match_id}?backtest=true&use_llm_turn1={'true' if use_llm else 'false'}",
            timeout=10,
        )
        r.raise_for_status()
        task_id = r.json()["task_id"]
    except Exception as e:
        return {"error": str(e)}

    t0 = time.time()
    while time.time() - t0 < TIMEOUT:
        time.sleep(POLL_INTERVAL)
        try:
            s = requests.get(f"{API}/predict/task/{task_id}", timeout=10).json()
        except Exception:
            continue
        if s.get("status") == "done":
            return s.get("result")
        if s.get("status") == "error":
            return {"error": s.get("error", "unknown")}
    return {"error": f"timeout ({TIMEOUT}s)"}


def extract_markets(result: dict) -> dict:
    """Extract market predictions from API result."""
    bt = (result or {}).get("backtest", {})
    markets = bt.get("markets", {})
    bb = (result or {}).get("best_bet", {})
    return {
        "markets": markets,
        "best_bet_market": bb.get("market", ""),
        "best_bet_conf": bb.get("confidence", 0),
    }


def wilson_ci(c: int, n: int, z: float = 1.96):
    if n == 0:
        return (0.0, 0.0)
    p = c / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    spread = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / d
    return (max(0, centre - spread), min(1, centre + spread))


def mcnemar_p(n_01: int, n_10: int) -> float:
    if n_01 + n_10 == 0:
        return 1.0
    chi2 = (abs(n_01 - n_10) - 1) ** 2 / (n_01 + n_10)
    from math import erfc, sqrt
    return erfc(sqrt(chi2 / 2))


def main():
    print(f"\n{'='*80}")
    print(f"  PHASE C: FULL PIPELINE A/B BACKTEST")
    print(f"  Framework B (LLM ON) vs Poisson-only (LLM OFF)")
    print(f"{'='*80}\n")

    # Load completed results if resuming
    completed = {}
    if args.resume and os.path.exists(OUTPUT_FILE):
        with open(OUTPUT_FILE) as f:
            old = json.load(f)
        for rec in old.get("records", []):
            completed[rec["match_id"]] = rec
        print(f"  Resuming: {len(completed)} matches already done\n")

    match_list = load_match_ids()
    total = len(match_list)
    print(f"\n  Total: {total} matches ({args.per_league} per league)")
    print(f"  Each match runs 2x (Poi-only + Framework B)")
    print(f"  Estimated time: {total * 4:.0f}-{total * 6:.0f} minutes\n")

    records = list(completed.values())

    for i, (mid, league, home, away) in enumerate(match_list, 1):
        if mid in completed:
            _pprint(f"[{i:3d}/{total}] {home} vs {away} — already done (skip)", flush=True)
            continue

        _pprint(f"\n[{i:3d}/{total}] {home} vs {away} ({league})", flush=True)

        # Get match info
        try:
            m = requests.get(f"{API}/matches/{mid}", timeout=10).json()
            hs, as_ = m.get("home_score", 0), m.get("away_score", 0)
            score = f"{hs}-{as_}"
            actual_1x2 = "Home" if hs > as_ else "Draw" if hs == as_ else "Away"
        except Exception as e:
            _pprint(f"  ✗ fetch error: {e}", flush=True)
            continue

        # ── Run A: Poisson-only ──
        _pprint(f"  [A] Poisson-only (use_llm=false)...", end="", flush=True)
        t0 = time.time()
        res_poi = predict_one(mid, use_llm=False)
        elapsed_a = time.time() - t0
        if not res_poi or "error" in res_poi:
            _pprint(f" ✗ {(res_poi or {}).get('error', 'no result')} ({elapsed_a:.0f}s)", flush=True)
            continue
        _pprint(f" done ({elapsed_a:.0f}s)", flush=True)

        # ── Run B: Framework B ──
        _pprint(f"  [B] Framework B  (use_llm=true)...", end="", flush=True)
        t0 = time.time()
        res_fwb = predict_one(mid, use_llm=True)
        elapsed_b = time.time() - t0
        if not res_fwb or "error" in res_fwb:
            _pprint(f" ✗ {(res_fwb or {}).get('error', 'no result')} ({elapsed_b:.0f}s)", flush=True)
            continue
        _pprint(f" done ({elapsed_b:.0f}s)", flush=True)

        ext_poi = extract_markets(res_poi)
        ext_fwb = extract_markets(res_fwb)

        # Quick summary
        for label, ext in [("POI", ext_poi), ("FwB", ext_fwb)]:
            mkts = ext["markets"]
            parts = []
            for mkt in MARKETS:
                md = mkts.get(mkt, {})
                icon = "✓" if md.get("correct") is True else ("✗" if md.get("correct") is False else "~")
                parts.append(f"{MARKET_LABELS.get(mkt, mkt)}:{icon}")
            bb_mkt = ext["best_bet_market"]
            bb_md = mkts.get(bb_mkt, {})
            bb_icon = "✓" if bb_md.get("correct") is True else ("✗" if bb_md.get("correct") is False else "~")
            _pprint(f"  [{label}] {' '.join(parts)} | BB={MARKET_LABELS.get(bb_mkt, bb_mkt)}:{bb_icon}", flush=True)

        record = {
            "match_id": mid,
            "match": f"{home} vs {away}",
            "league": league,
            "score": score,
            "actual_1x2": actual_1x2,
            "poi": ext_poi,
            "fwb": ext_fwb,
        }
        records.append(record)

        # Intermediate save
        with open(OUTPUT_FILE, "w") as f:
            json.dump({"total": len(records), "records": records}, f, indent=2)

    # ══════════════════════════════════════════════════════════════════════════
    # ANALYSIS
    # ══════════════════════════════════════════════════════════════════════════
    n = len(records)
    print(f"\n{'='*80}")
    print(f"  RESULTS: {n} matches (paired A/B)")
    print(f"{'='*80}\n")

    # ── Per-market accuracy ──
    print(f"  {'Market':<18} {'Poi-only':>14} {'Framework B':>14} {'Delta':>8} {'p-val':>8}")
    print(f"  {'─'*66}")

    for mkt in MARKETS + ["bb"]:
        if mkt == "bb":
            # Best bet
            fwb_c = sum(1 for r in records
                        if r["fwb"]["markets"].get(r["fwb"]["best_bet_market"], {}).get("correct") is True)
            fwb_e = sum(1 for r in records
                        if r["fwb"]["markets"].get(r["fwb"]["best_bet_market"], {}).get("correct") is not None)
            poi_c = sum(1 for r in records
                        if r["poi"]["markets"].get(r["poi"]["best_bet_market"], {}).get("correct") is True)
            poi_e = sum(1 for r in records
                        if r["poi"]["markets"].get(r["poi"]["best_bet_market"], {}).get("correct") is not None)
            label = "Best Bet"

            # McNemar
            n_01, n_10 = 0, 0
            for r in records:
                fc = r["fwb"]["markets"].get(r["fwb"]["best_bet_market"], {}).get("correct")
                pc = r["poi"]["markets"].get(r["poi"]["best_bet_market"], {}).get("correct")
                if fc is None or pc is None:
                    continue
                if fc and not pc:
                    n_01 += 1
                elif pc and not fc:
                    n_10 += 1
        else:
            fwb_c = sum(1 for r in records if r["fwb"]["markets"].get(mkt, {}).get("correct") is True)
            fwb_e = sum(1 for r in records if r["fwb"]["markets"].get(mkt, {}).get("correct") is not None)
            poi_c = sum(1 for r in records if r["poi"]["markets"].get(mkt, {}).get("correct") is True)
            poi_e = sum(1 for r in records if r["poi"]["markets"].get(mkt, {}).get("correct") is not None)
            label = MARKET_LABELS.get(mkt, mkt)

            n_01, n_10 = 0, 0
            for r in records:
                fc = r["fwb"]["markets"].get(mkt, {}).get("correct")
                pc = r["poi"]["markets"].get(mkt, {}).get("correct")
                if fc is None or pc is None:
                    continue
                if fc and not pc:
                    n_01 += 1
                elif pc and not fc:
                    n_10 += 1

        fwb_pct = fwb_c / fwb_e * 100 if fwb_e else 0
        poi_pct = poi_c / poi_e * 100 if poi_e else 0
        delta = fwb_pct - poi_pct
        sign = "+" if delta > 0 else ""
        p_val = mcnemar_p(n_01, n_10)
        sig = "*" if p_val < 0.05 else " "

        print(
            f"  {label:<18} "
            f"{poi_c:>4}/{poi_e:<4} ({poi_pct:5.1f}%) "
            f"{fwb_c:>4}/{fwb_e:<4} ({fwb_pct:5.1f}%) "
            f"{sign}{delta:>5.1f}pp "
            f"{sig}{p_val:>.3f}"
        )

    # ── Per-league ──
    print(f"\n{'─'*80}")
    print(f"  PER-LEAGUE BREAKDOWN")
    print(f"{'─'*80}\n")

    league_groups = defaultdict(list)
    for r in records:
        league_groups[r["league"]].append(r)

    for league, rows in sorted(league_groups.items(), key=lambda x: -len(x[1])):
        n_lg = len(rows)
        print(f"  {league} (n={n_lg}):")

        for mkt in MARKETS + ["bb"]:
            if mkt == "bb":
                fc = sum(1 for r in rows if r["fwb"]["markets"].get(r["fwb"]["best_bet_market"], {}).get("correct") is True)
                fe = sum(1 for r in rows if r["fwb"]["markets"].get(r["fwb"]["best_bet_market"], {}).get("correct") is not None)
                pc = sum(1 for r in rows if r["poi"]["markets"].get(r["poi"]["best_bet_market"], {}).get("correct") is True)
                pe = sum(1 for r in rows if r["poi"]["markets"].get(r["poi"]["best_bet_market"], {}).get("correct") is not None)
                lbl = "BB"
            else:
                fc = sum(1 for r in rows if r["fwb"]["markets"].get(mkt, {}).get("correct") is True)
                fe = sum(1 for r in rows if r["fwb"]["markets"].get(mkt, {}).get("correct") is not None)
                pc = sum(1 for r in rows if r["poi"]["markets"].get(mkt, {}).get("correct") is True)
                pe = sum(1 for r in rows if r["poi"]["markets"].get(mkt, {}).get("correct") is not None)
                lbl = MARKET_LABELS.get(mkt, mkt)

            fp = fc / fe * 100 if fe else 0
            pp = pc / pe * 100 if pe else 0
            d = fp - pp
            s = "+" if d > 0 else ""
            print(f"    {lbl:<8} Poi={pc:>2}/{pe:<2} ({pp:4.0f}%)  FwB={fc:>2}/{fe:<2} ({fp:4.0f}%)  {s}{d:.0f}pp")
        print()

    # ── BB market distribution ──
    print(f"{'─'*80}")
    print(f"  BB MARKET DISTRIBUTION")
    print(f"{'─'*80}\n")

    bb_d_fwb = defaultdict(int)
    bb_d_poi = defaultdict(int)
    for r in records:
        bb_d_fwb[r["fwb"]["best_bet_market"]] += 1
        bb_d_poi[r["poi"]["best_bet_market"]] += 1

    all_mkts = sorted(set(list(bb_d_fwb.keys()) + list(bb_d_poi.keys())))
    for mkt in all_mkts:
        p_ = bb_d_poi.get(mkt, 0)
        f_ = bb_d_fwb.get(mkt, 0)
        shift = f_ - p_
        sign = "+" if shift > 0 else ""
        print(f"  {mkt:<20} Poi={p_:>3}  FwB={f_:>3}  shift={sign}{shift}")

    # ── Summary ──
    print(f"\n{'='*80}")
    print(f"  PHASE C COMPLETE — {n} matches")
    print(f"  Results saved to {OUTPUT_FILE}")
    print(f"{'='*80}\n")


if __name__ == "__main__":
    main()
