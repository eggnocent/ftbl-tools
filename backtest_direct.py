"""
Backtest direct — bypass HTTP, call PredictionService langsung.
Jauh lebih cepat dari HTTP approach (no polling, no queue bottleneck).

Usage: venv/bin/python -u backtest_direct.py [--limit 25] [--no-llm]
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(__file__))
from dotenv import load_dotenv
load_dotenv()

from backend.models.database import SessionLocal, Match, Prediction
from backend.services.prediction_service import PredictionService
from sqlalchemy import desc

TARGET_LEAGUES = [
    "Premier League", "La Liga", "Serie A", "Bundesliga",
    "Ligue 1", "Eredivisie", "Süper Lig", "Primeira Liga", "Championship",
]

MARKETS = ["asian_handicap", "btts", "over_under", "1x2", "eu_handicap"]
MARKET_LABELS = {
    "asian_handicap": "AH", "btts": "BTTS", "over_under": "O/U",
    "1x2": "1X2", "eu_handicap": "EU HDP",
}


def load_match_ids(limit_per_league: int | None = None) -> list[tuple[int, str]]:
    db = SessionLocal()
    try:
        result = []
        for league in TARGET_LEAGUES:
            rows = (
                db.query(Match.id, Match.home_team, Match.away_team, Match.match_date, Match.best_bet)
                .join(Prediction, Match.id == Prediction.match_id)
                .filter(
                    Match.status == "finished",
                    Match.home_score.isnot(None),
                    Match.league == league,
                    Match.best_bet.isnot(None),
                    Prediction.prediction_type == "asian_handicap",
                )
                .order_by(desc(Match.match_date))
                .all()
            )
            seen: dict[tuple, tuple] = {}
            for mid, home, away, mdate, bb_json in rows:
                try:
                    bb = json.loads(bb_json) if isinstance(bb_json, str) else (bb_json or {})
                    conf = float(bb.get("confidence") or 0)
                except Exception:
                    conf = 0.0
                if conf <= 0:
                    continue
                key = (home.lower(), away.lower(), str(mdate)[:10])
                if key not in seen or conf > seen[key][1]:
                    seen[key] = (mid, conf)

            league_ids = [mid for mid, _ in list(seen.values())]
            if limit_per_league:
                league_ids = league_ids[:limit_per_league]
            for mid in league_ids:
                result.append((mid, league))
            print(f"  {league}: {len(league_ids)} matches", flush=True)
        return result
    finally:
        db.close()


def evaluate_match(svc: PredictionService, mid: int, league: str, idx: int, total: int, use_llm: bool) -> dict | None:
    try:
        t0 = time.time()
        result = svc.predict_by_match_id(mid, backtest=True, use_llm_turn1=use_llm)
        elapsed = round(time.time() - t0)
    except Exception as e:
        print(f"[{idx:4d}/{total}] ERROR mid={mid}: {e}", flush=True)
        return None

    if not result or "backtest" not in result:
        print(f"[{idx:4d}/{total}] No backtest data mid={mid}", flush=True)
        return None

    bt = result["backtest"]
    markets = bt.get("markets", {})
    bb = result.get("best_bet", {})
    bb_mkt = bb.get("market")
    bb_md = markets.get(bb_mkt) if bb_mkt else None
    bb_correct = bb_md["correct"] if bb_md else None

    home = result.get("home_team", "?")
    away = result.get("away_team", "?")
    score = f"{result.get('home_score', '?')}-{result.get('away_score', '?')}"
    lg_tag = league[:3].upper()

    bb_icon = "✓" if bb_correct is True else ("✗" if bb_correct is False else "~")
    bb_label = MARKET_LABELS.get(bb_mkt, bb_mkt or "?")

    print(
        f"[{idx:4d}/{total}] [{lg_tag}] {home} vs {away} | {score} | "
        f"BB({bb_label}):{bb_icon} [{elapsed}s]",
        flush=True
    )

    return {
        "match_id": mid,
        "match": f"{home} vs {away}",
        "league": league,
        "score": score,
        "markets": markets,
        "best_bet_market": bb_mkt,
        "bb_correct": bb_correct,
    }


def print_summary(results: list[dict], total_attempted: int, use_llm: bool):
    all_leagues = list(dict.fromkeys(r["league"] for r in results))

    mode = "LLM (Framework B)" if use_llm else "Poisson-only"
    print(f"\n{'='*70}", flush=True)
    print(f"  RINGKASAN GLOBAL — {mode}  ({len(results)}/{total_attempted} matches)", flush=True)
    print(f"{'='*70}", flush=True)

    per_market: dict[str, dict] = {}
    for row in results:
        for mkt, md in row["markets"].items():
            if mkt not in per_market:
                per_market[mkt] = {"correct": 0, "evaluable": 0}
            if md["correct"] is not None:
                per_market[mkt]["evaluable"] += 1
                if md["correct"]:
                    per_market[mkt]["correct"] += 1

    print(f"\n  {'Market':<22} {'Benar':>9}  {'Akurasi':>7}  Bar", flush=True)
    print(f"  {'-'*62}", flush=True)
    for mkt in MARKETS:
        d = per_market.get(mkt)
        if not d or d["evaluable"] == 0:
            continue
        acc = round(d["correct"] / d["evaluable"] * 100)
        bar = "█" * (acc // 5) + "░" * (20 - acc // 5)
        print(f"  {MARKET_LABELS.get(mkt,mkt):<22} {d['correct']:4d}/{d['evaluable']:<4d}  {acc:5d}%  {bar}", flush=True)

    bb_win = sum(1 for r in results if r["bb_correct"] is True)
    bb_lose = sum(1 for r in results if r["bb_correct"] is False)
    bb_push = sum(1 for r in results if r["bb_correct"] is None)
    bb_eval = bb_win + bb_lose
    bb_acc = round(bb_win / bb_eval * 100) if bb_eval else 0
    bb_bar = "█" * (bb_acc // 5) + "░" * (20 - bb_acc // 5)
    print(f"\n  {'★ BEST BET (global)':<22} {bb_win:4d}/{bb_eval:<4d}  {bb_acc:5d}%  {bb_bar}  ({bb_push} push)", flush=True)
    print(f"{'='*70}", flush=True)

    print(f"\n  AKURASI PER LIGA", flush=True)
    print(f"  {'-'*75}", flush=True)
    print(f"  {'Liga':<22}  {'N':>5}  {'AH':>5}  {'BTTS':>5}  {'O/U':>5}  {'1X2':>5}  {'EU':>5}  {'BB':>5}", flush=True)
    print(f"  {'-'*75}", flush=True)
    for lg in all_leagues:
        lr = [r for r in results if r["league"] == lg]
        if not lr:
            continue
        def mkt_acc(mkt):
            c = e = 0
            for r in lr:
                md = r["markets"].get(mkt)
                if md and md["correct"] is not None:
                    e += 1
                    if md["correct"]:
                        c += 1
            return f"{round(c/e*100)}%" if e else "—"
        bw = sum(1 for r in lr if r["bb_correct"] is True)
        be = sum(1 for r in lr if r["bb_correct"] in (True, False))
        bb_pct = f"{round(bw/be*100)}%" if be else "—"
        print(
            f"  {lg:<22}  {len(lr):>5}  "
            f"{mkt_acc('asian_handicap'):>5}  {mkt_acc('btts'):>5}  "
            f"{mkt_acc('over_under'):>5}  {mkt_acc('1x2'):>5}  "
            f"{mkt_acc('eu_handicap'):>5}  {bb_pct:>5}",
            flush=True
        )

    print(f"\n  BEST BET — DISTRIBUSI MARKET", flush=True)
    print(f"  {'-'*55}", flush=True)
    bb_by_mkt: dict[str, dict] = {}
    for row in results:
        mkt = row["best_bet_market"] or "unknown"
        if mkt not in bb_by_mkt:
            bb_by_mkt[mkt] = {"win": 0, "lose": 0, "push": 0}
        if row["bb_correct"] is True:
            bb_by_mkt[mkt]["win"] += 1
        elif row["bb_correct"] is False:
            bb_by_mkt[mkt]["lose"] += 1
        else:
            bb_by_mkt[mkt]["push"] += 1
    for mkt, d in sorted(bb_by_mkt.items(), key=lambda x: -(x[1]["win"]+x[1]["lose"])):
        ev = d["win"] + d["lose"]
        ac = round(d["win"] / ev * 100) if ev else 0
        label = MARKET_LABELS.get(mkt, mkt)
        print(f"  {label:<14} {d['win']:3d}/{ev:3d}  {ac:3d}%  ({d['push']} push)", flush=True)
    print(f"\n{'='*70}\n", flush=True)

    os.makedirs("logs", exist_ok=True)
    tag = "llm" if use_llm else "poisson"
    out_path = f"logs/backtest_direct_{tag}_results.json"
    with open(out_path, "w") as f:
        json.dump({
            "mode": mode,
            "results": results,
            "per_market": per_market,
            "best_bet_global": {"win": bb_win, "lose": bb_lose, "push": bb_push, "accuracy": bb_acc},
            "best_bet_by_market": bb_by_mkt,
        }, f, indent=2)
    print(f"  Hasil tersimpan di {out_path}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=25, help="Matches per league")
    parser.add_argument("--no-llm", action="store_true", help="Poisson-only (skip LLM)")
    parser.add_argument("--model", type=str, default="qwen3.5:4b")
    args = parser.parse_args()

    use_llm = not args.no_llm

    print(f"\nMemuat match IDs dari DB...", flush=True)
    match_list = load_match_ids(args.limit)
    total = len(match_list)

    mode = "LLM (Framework B)" if use_llm else "Poisson-only"
    print(f"\n{'='*70}", flush=True)
    print(f"  BACKTEST DIRECT — {total} MATCHES — {mode}", flush=True)
    print(f"  Model: {args.model} | {args.limit}/liga × {len(TARGET_LEAGUES)} liga", flush=True)
    print(f"  Started: {datetime.now().strftime('%H:%M:%S')}", flush=True)
    print(f"{'='*70}\n", flush=True)

    db = SessionLocal()
    svc = PredictionService(db=db, model=args.model)

    results = []
    for idx, (mid, league) in enumerate(match_list, 1):
        res = evaluate_match(svc, mid, league, idx, total, use_llm)
        if res:
            results.append(res)

    db.close()
    print_summary(results, total, use_llm)


if __name__ == "__main__":
    main()
