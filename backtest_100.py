"""
Backtest 100 matches: 25 per liga (Premier League, La Liga, Serie A, Bundesliga).
Tampilkan 5 market per match + summary akurasi di akhir.

Pakai: python -u backtest_100.py
"""
import time
import json
import threading
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

API           = "http://localhost:8001/api"
POLL_INTERVAL = 3
TIMEOUT       = 180
BATCH_SIZE    = 3

TARGET_LEAGUES     = ["Premier League", "La Liga", "Serie A", "Bundesliga"]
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
    """Ambil 25 match terbaru per liga (finished + ada prediksi AH + best_bet)."""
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

            # Deduplikasi by (home, away, date)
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

            league_ids = [mid for mid, _ in list(seen.values())[:MATCHES_PER_LEAGUE]]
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
        _pprint(f"[{idx:3d}/{total}] ID {mid} — fetch error: {e}\n", flush=True)
        return None

    home       = m.get("home_team", "?")
    away       = m.get("away_team", "?")
    home_score = m.get("home_score") or 0
    away_score = m.get("away_score") or 0
    score      = f"{home_score}-{away_score}"

    _pprint(f"[{idx:3d}/{total}] [{league[:3].upper()}]  {home} vs {away}  |  aktual: {score}", flush=True)

    try:
        r = requests.post(f"{API}/predict/{mid}?backtest=true", timeout=10)
        r.raise_for_status()
        task_id = r.json()["task_id"]
    except Exception as e:
        _pprint(f"[{idx:3d}/{total}] ✗ trigger error: {e}\n", flush=True)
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
                _pprint(f"[{idx:3d}/{total}] Tidak ada backtest data\n", flush=True)
                return None

            markets      = bt.get("markets", {})
            best_bet_mkt = (result or {}).get("best_bet", {}).get("market")
            bb_md        = markets.get(best_bet_mkt) if best_bet_mkt else None
            bb_correct   = bb_md["correct"] if bb_md else None

            lines = []
            for mkt in MARKETS:
                md = markets.get(mkt)
                if not md:
                    continue
                icon   = "✓" if md["correct"] is True else ("✗" if md["correct"] is False else "~")
                label  = MARKET_LABELS.get(mkt, mkt)
                bb_tag = " ★" if mkt == best_bet_mkt else ""
                lines.append(
                    f"            {icon} {label:<8} {str(md['predicted']):<26}"
                    f"conf={int((md['confidence'] or 0)*100)}%{bb_tag}"
                )

            bb_icon  = "✓" if bb_correct is True else ("✗" if bb_correct is False else "~")
            bb_label = MARKET_LABELS.get(best_bet_mkt, best_bet_mkt or "?")
            lines.append(f"            → Best Bet ({bb_label}): {bb_icon}  [{elapsed}s]\n")
            _pprint("\n".join(lines), flush=True)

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
            _pprint(f"[{idx:3d}/{total}] ✗ task error: {s.get('error')}\n", flush=True)
            return None

    _pprint(f"[{idx:3d}/{total}] ✗ timeout ({TIMEOUT}s)\n", flush=True)
    return None


def print_summary(results: list[dict], total_attempted: int):
    print(f"\n{'='*70}", flush=True)
    print(f"  RINGKASAN GLOBAL  ({len(results)}/{total_attempted} matches selesai)", flush=True)
    print(f"{'='*70}", flush=True)

    # Per-market accuracy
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

    # Best Bet global
    bb_win  = sum(1 for r in results if r["bb_correct"] is True)
    bb_lose = sum(1 for r in results if r["bb_correct"] is False)
    bb_push = sum(1 for r in results if r["bb_correct"] is None)
    bb_eval = bb_win + bb_lose
    bb_acc  = round(bb_win / bb_eval * 100) if bb_eval else 0
    bb_bar  = "█" * (bb_acc // 5) + "░" * (20 - bb_acc // 5)
    print(f"\n  {'★ BEST BET (global)':<22} {bb_win:4d}/{bb_eval:<4d}  {bb_acc:5d}%  {bb_bar}  ({bb_push} push)", flush=True)
    print(f"{'='*70}", flush=True)

    # Per-liga breakdown
    print(f"\n  AKURASI PER LIGA", flush=True)
    print(f"  {'-'*70}", flush=True)
    print(f"  {'Liga':<20}  {'Matches':>7}  {'AH':>5}  {'BTTS':>5}  {'O/U':>5}  {'1X2':>5}  {'EU':>5}  {'BB':>5}", flush=True)
    print(f"  {'-'*70}", flush=True)
    for lg in TARGET_LEAGUES:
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
            f"  {lg:<20}  {len(lr):>7}  "
            f"{mkt_acc('asian_handicap'):>5}  "
            f"{mkt_acc('btts'):>5}  "
            f"{mkt_acc('over_under'):>5}  "
            f"{mkt_acc('1x2'):>5}  "
            f"{mkt_acc('eu_handicap'):>5}  "
            f"{bb_pct:>5}",
            flush=True
        )

    # Best Bet per market type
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

    # Simpan JSON
    import os; os.makedirs("logs", exist_ok=True)
    out_path = "logs/backtest_100_results.json"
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
    print(f"  BACKTEST {total} MATCHES  ({MATCHES_PER_LEAGUE} per liga, batch {BATCH_SIZE} paralel)", flush=True)
    print(f"{'='*70}\n", flush=True)

    results = []
    indexed = list(enumerate(match_list, 1))

    for batch_start in range(0, total, BATCH_SIZE):
        batch = indexed[batch_start: batch_start + BATCH_SIZE]
        with ThreadPoolExecutor(max_workers=BATCH_SIZE) as ex:
            futures = {
                ex.submit(backtest_one, idx, total, mid, lg): (idx, mid)
                for idx, (mid, lg) in batch
            }
            for fut in as_completed(futures):
                res = fut.result()
                if res:
                    results.append(res)

    print_summary(results, total)


if __name__ == "__main__":
    run()
