"""
Backtest besar: semua match tersedia per liga, semua worker paralel (no batch limit).
Liga xG (Understat): PL, La Liga, Serie A, Bundesliga, Ligue 1, Eredivisie, Süper Lig, Primeira Liga
Liga non-xG: Championship

Pakai: python -u backtest_full.py
"""
import time
import json
import os
import threading
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

API           = "http://localhost:8001/api"
POLL_INTERVAL = 5
TIMEOUT       = 600          # LLM calls can be slow — 10 min max
USE_LLM       = True         # True = Framework B (LLM primary), False = Poisson-only
MAX_WORKERS   = 2            # Match server's predict executor (max_workers=2)

TARGET_LEAGUES = [
    "Premier League",
    "La Liga",
    "Serie A",
    "Bundesliga",
    "Ligue 1",
    "Eredivisie",
    "Süper Lig",
    "Primeira Liga",
    "Championship",
]

# 25 per liga × 9 liga = 225 match
MATCHES_PER_LEAGUE = 25

MARKETS = ["asian_handicap", "btts", "over_under", "1x2", "eu_handicap"]
MARKET_LABELS = {
    "asian_handicap": "AH",
    "btts":           "BTTS",
    "over_under":     "O/U",
    "1x2":            "1X2",
    "eu_handicap":    "EU HDP",
}


def load_match_ids() -> list[tuple[int, str]]:
    from backend.models.database import SessionLocal, Match, Prediction
    from sqlalchemy import desc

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
                    bb   = json.loads(bb_json) if isinstance(bb_json, str) else (bb_json or {})
                    conf = float(bb.get("confidence") or 0)
                except Exception:
                    conf = 0.0
                if conf <= 0:
                    continue
                key = (home.lower(), away.lower(), str(mdate)[:10])
                if key not in seen or conf > seen[key][1]:
                    seen[key] = (mid, conf)

            league_ids = [mid for mid, _ in list(seen.values())]
            if MATCHES_PER_LEAGUE:
                league_ids = league_ids[:MATCHES_PER_LEAGUE]

            for mid in league_ids:
                result.append((mid, league))

            print(f"  {league}: {len(league_ids)} matches dimuat", flush=True)

        return result
    finally:
        db.close()


_print_lock = threading.Lock()

def _pprint(*args, **kwargs):
    with _print_lock:
        print(*args, **kwargs)


def backtest_one(idx: int, total: int, mid: int, league: str) -> dict | None:
    try:
        m = requests.get(f"{API}/matches/{mid}", timeout=10).json()
    except Exception as e:
        _pprint(f"[{idx:4d}/{total}] ID {mid} — fetch error: {e}", flush=True)
        return None

    home       = m.get("home_team", "?")
    away       = m.get("away_team", "?")
    home_score = m.get("home_score") or 0
    away_score = m.get("away_score") or 0
    score      = f"{home_score}-{away_score}"
    lg_tag     = league[:3].upper()

    try:
        _llm_flag = "&use_llm_turn1=true" if USE_LLM else ""
        r = requests.post(f"{API}/predict/{mid}?backtest=true{_llm_flag}", timeout=10)
        r.raise_for_status()
        task_id = r.json()["task_id"]
    except Exception as e:
        _pprint(f"[{idx:4d}/{total}] [{lg_tag}] {home} vs {away} — trigger error: {e}", flush=True)
        return None

    t0 = time.time()
    while time.time() - t0 < TIMEOUT:
        time.sleep(POLL_INTERVAL)
        try:
            s = requests.get(f"{API}/predict/task/{task_id}", timeout=10).json()
        except Exception:
            continue

        if s.get("status") == "done":
            result       = s.get("result")
            elapsed      = round(time.time() - t0)
            bt           = (result or {}).get("backtest")
            if not bt:
                _pprint(f"[{idx:4d}/{total}] [{lg_tag}] {home} vs {away} — no backtest data", flush=True)
                return None

            markets      = bt.get("markets", {})
            best_bet_mkt = (result or {}).get("best_bet", {}).get("market")
            bb_md        = markets.get(best_bet_mkt) if best_bet_mkt else None
            bb_correct   = bb_md["correct"] if bb_md else None

            bb_icon  = "✓" if bb_correct is True else ("✗" if bb_correct is False else "~")
            bb_label = MARKET_LABELS.get(best_bet_mkt, best_bet_mkt or "?")

            _pprint(
                f"[{idx:4d}/{total}] [{lg_tag}] {home} vs {away} | {score} | "
                f"BB({bb_label}):{bb_icon} [{elapsed}s]",
                flush=True
            )

            return {
                "match_id":        mid,
                "match":           f"{home} vs {away}",
                "league":          league,
                "score":           score,
                "markets":         markets,
                "best_bet_market": best_bet_mkt,
                "bb_correct":      bb_correct,
            }

        if s.get("status") == "error":
            _pprint(f"[{idx:4d}/{total}] [{lg_tag}] {home} vs {away} — error: {s.get('error')}", flush=True)
            return None

    _pprint(f"[{idx:4d}/{total}] [{lg_tag}] {home} vs {away} — timeout ({TIMEOUT}s)", flush=True)
    return None


def print_summary(results: list[dict], total_attempted: int):
    all_leagues = list(dict.fromkeys(r["league"] for r in results))

    print(f"\n{'='*70}", flush=True)
    print(f"  RINGKASAN GLOBAL  ({len(results)}/{total_attempted} matches selesai)", flush=True)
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
            print(f"  {MARKET_LABELS.get(mkt,mkt):<22} —", flush=True)
            continue
        acc = round(d["correct"] / d["evaluable"] * 100)
        bar = "█" * (acc // 5) + "░" * (20 - acc // 5)
        print(f"  {MARKET_LABELS.get(mkt,mkt):<22} {d['correct']:4d}/{d['evaluable']:<4d}  {acc:5d}%  {bar}", flush=True)

    bb_win  = sum(1 for r in results if r["bb_correct"] is True)
    bb_lose = sum(1 for r in results if r["bb_correct"] is False)
    bb_push = sum(1 for r in results if r["bb_correct"] is None)
    bb_eval = bb_win + bb_lose
    bb_acc  = round(bb_win / bb_eval * 100) if bb_eval else 0
    bb_bar  = "█" * (bb_acc // 5) + "░" * (20 - bb_acc // 5)
    print(f"\n  {'★ BEST BET (global)':<22} {bb_win:4d}/{bb_eval:<4d}  {bb_acc:5d}%  {bb_bar}  ({bb_push} push)", flush=True)
    print(f"{'='*70}", flush=True)

    print(f"\n  AKURASI PER LIGA", flush=True)
    print(f"  {'-'*75}", flush=True)
    print(f"  {'Liga':<22}  {'Matches':>7}  {'AH':>5}  {'BTTS':>5}  {'O/U':>5}  {'1X2':>5}  {'EU':>5}  {'BB':>5}", flush=True)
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
            f"  {lg:<22}  {len(lr):>7}  "
            f"{mkt_acc('asian_handicap'):>5}  "
            f"{mkt_acc('btts'):>5}  "
            f"{mkt_acc('over_under'):>5}  "
            f"{mkt_acc('1x2'):>5}  "
            f"{mkt_acc('eu_handicap'):>5}  "
            f"{bb_pct:>5}",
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

    # ── Analisis Confidence Tier ─────────────────────────────────────────────
    print(f"\n  BEST BET — AKURASI PER CONFIDENCE TIER", flush=True)
    print(f"  {'-'*60}", flush=True)
    print(f"  {'Tier':<18} {'n':>5}  {'Win':>5}  {'Acc':>6}  {'ROI@1.90':>9}  {'Yield':>7}", flush=True)
    print(f"  {'-'*60}", flush=True)
    tiers = [
        ("≥0.73 (HIGH)",   lambda c: c >= 0.73),
        ("0.67–0.72",      lambda c: 0.67 <= c < 0.73),
        ("0.62–0.66",      lambda c: 0.62 <= c < 0.67),
        ("0.57–0.61",      lambda c: 0.57 <= c < 0.62),
        ("0.52–0.56 (LOW)",lambda c: 0.52 <= c < 0.57),
    ]
    for tier_name, tier_fn in tiers:
        tw = tl = 0
        for row in results:
            if row["bb_correct"] is None:
                continue
            mkt = row["best_bet_market"]
            md  = row["markets"].get(mkt) if mkt else None
            if not md:
                continue
            conf = float(md.get("confidence") or 0)
            if not tier_fn(conf):
                continue
            if row["bb_correct"] is True:
                tw += 1
            else:
                tl += 1
        te = tw + tl
        if te == 0:
            print(f"  {tier_name:<18} {'—':>5}", flush=True)
            continue
        acc  = tw / te
        roi  = acc * 0.90 - (1 - acc) * 1.00   # profit per unit at odds 1.90
        yld  = roi * 100
        print(
            f"  {tier_name:<18} {te:>5}  {tw:>5}  {acc*100:>5.1f}%  "
            f"{roi:>+8.3f}  {yld:>+6.1f}%",
            flush=True
        )

    # ── Statistik: ROI, Break-even, Signifikansi ─────────────────────────────
    import math
    print(f"\n  ANALISIS PROFITABILITAS (mode: pure Poisson, backtest=True)", flush=True)
    print(f"  {'-'*60}", flush=True)
    p  = bb_win / bb_eval if bb_eval else 0
    be = 1 / 1.90          # break-even win rate at odds 1.90
    roi_per_bet = p * 0.90 - (1 - p) * 1.00
    # z-test: H0: p = break-even (0.5263)
    z  = (p - be) / math.sqrt(be * (1 - be) / bb_eval) if bb_eval else 0
    # Wilson CI 95%
    z95 = 1.96
    wci_lo = (p + z95**2/(2*bb_eval) - z95*math.sqrt(p*(1-p)/bb_eval + z95**2/(4*bb_eval**2))) / (1 + z95**2/bb_eval)
    wci_hi = (p + z95**2/(2*bb_eval) + z95*math.sqrt(p*(1-p)/bb_eval + z95**2/(4*bb_eval**2))) / (1 + z95**2/bb_eval)
    print(f"  Win rate (BB)      : {p*100:.2f}%", flush=True)
    print(f"  Break-even @1.90   : {be*100:.2f}%", flush=True)
    print(f"  Edge vs break-even : {(p-be)*100:+.2f}pp", flush=True)
    print(f"  ROI per bet @1.90  : {roi_per_bet*100:+.2f}%", flush=True)
    print(f"  Wilson CI 95%      : [{wci_lo*100:.2f}%, {wci_hi*100:.2f}%]", flush=True)
    print(f"  Z-score vs BE      : {z:.2f}  ({'SIGNIFICANT p<0.001' if abs(z)>3.09 else 'SIGNIFICANT p<0.01' if abs(z)>2.33 else 'SIGNIFICANT p<0.05' if abs(z)>1.65 else 'NOT significant'})", flush=True)
    print(f"  Kelly fraction     : {max(0,(p*1.90-1)/0.90)*100:.2f}% bankroll/bet (konservatif: /4 = {max(0,(p*1.90-1)/0.90)*100/4:.2f}%)", flush=True)

    print(f"\n{'='*70}\n", flush=True)

    os.makedirs("logs", exist_ok=True)
    out_path = "logs/backtest_full_results.json"
    try:
        with open(out_path, "w") as f:
            json.dump({
                "results":            results,
                "per_market":         per_market,
                "best_bet_global":    {"win": bb_win, "lose": bb_lose, "push": bb_push, "accuracy": bb_acc},
                "best_bet_by_market": bb_by_mkt,
            }, f, indent=2)
        print(f"  Hasil tersimpan di {out_path}", flush=True)
    except Exception as e:
        print(f"  Gagal simpan JSON: {e}", flush=True)


def run():
    print("\nMemuat match IDs dari DB...", flush=True)
    match_list = load_match_ids()
    total      = len(match_list)

    print(f"\n{'='*70}", flush=True)
    _mode = "LLM (Framework B)" if USE_LLM else "Poisson-only"
    print(f"  BACKTEST {total} MATCHES  ({_mode}, 20 workers)", flush=True)
    print(f"{'='*70}\n", flush=True)

    results = []
    indexed = list(enumerate(match_list, 1))

    # Match server predict capacity (2 workers) — hindari timeout dari antrian
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = {
            ex.submit(backtest_one, idx, total, mid, lg): (idx, mid)
            for idx, (mid, lg) in indexed
        }
        for fut in as_completed(futures):
            res = fut.result()
            if res:
                results.append(res)

    print_summary(results, total)


if __name__ == "__main__":
    run()
