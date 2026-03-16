"""
Backtest runner — kirim 3 prediksi paralel, tunggu selesai, lanjut batch berikutnya.
Usage:
    python backtest_run.py                        # 71 PL matches (default)
    python backtest_run.py --league "Premier League" --limit 30
    python backtest_run.py --ids 6615,6616,6617   # match ID spesifik
    python backtest_run.py --all --limit 100      # semua liga, maks 100 match
"""

import argparse
import json
import time
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

BASE_URL = "http://localhost:8001/api"
BATCH_SIZE = 2       # paralel per batch (SQLite single-writer: 2 aman, 3+ rawan lock)
POLL_INTERVAL = 10   # detik antar poll
BATCH_PAUSE = 5      # detik setelah satu batch selesai (beri napas ke Ollama)
MAX_RETRY = 2        # retry task yang gagal karena DB lock


def get_candidates(league=None, limit=71, include_done=False):
    params = {"limit": limit, "include_done": include_done}
    if league:
        params["league"] = league
    r = requests.get(f"{BASE_URL}/predict/backtest/candidates", params=params, timeout=30)
    r.raise_for_status()
    data = r.json()
    return data if isinstance(data, list) else data.get("candidates", [])


def submit_predict(match_id: int) -> str | None:
    """Submit prediksi backtest, return task_id atau None jika gagal."""
    try:
        r = requests.post(
            f"{BASE_URL}/predict/{match_id}",
            params={"backtest": "true"},
            timeout=30,
        )
        if r.status_code == 200:
            return r.json().get("task_id")
        else:
            print(f"  [SUBMIT ERROR] match {match_id}: HTTP {r.status_code} — {r.text[:120]}")
            return None
    except Exception as e:
        print(f"  [SUBMIT EXCEPTION] match {match_id}: {e}")
        return None


def poll_until_done(task_id: str, match_label: str, timeout: int = 1800) -> dict | None:
    """Poll task sampai done/error, return result dict atau raise RuntimeError jika DB lock."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = requests.get(f"{BASE_URL}/predict/task/{task_id}", timeout=15)
            data = r.json()
            status = data.get("status")
            if status == "done":
                return data.get("result", {})
            elif status == "error":
                err_msg = str(data.get("error", ""))
                if "database is locked" in err_msg or "OperationalError" in err_msg:
                    raise RuntimeError(f"db_lock: {err_msg[:100]}")
                print(f"  [ERROR] {match_label}: {err_msg[:150]}")
                return None
            # masih processing
            time.sleep(POLL_INTERVAL)
        except RuntimeError:
            raise
        except Exception as e:
            print(f"  [POLL EXCEPTION] {match_label}: {e}")
            time.sleep(POLL_INTERVAL)
    print(f"  [TIMEOUT] {match_label} ({task_id})")
    return None


def run_batch(batch: list[dict]) -> list[dict]:
    """Submit + poll satu batch (maks BATCH_SIZE match), return hasil."""
    task_map = {}  # task_id → match info
    for m in batch:
        mid = m.get("match_id") or m.get("id")
        label = f"{m.get('home_team','?')} vs {m.get('away_team','?')}"
        task_id = submit_predict(mid)
        if task_id:
            task_map[task_id] = {"match_id": mid, "label": label, "meta": m}
            print(f"  Submitted [{mid}] {label} → task {task_id}", flush=True)
        time.sleep(0.5)  # kecil delay antar submit

    if not task_map:
        return []

    # Poll semua task secara paralel
    results = []
    retry_queue = []  # match info yang perlu di-retry
    with ThreadPoolExecutor(max_workers=BATCH_SIZE) as poll_pool:
        futures = {
            poll_pool.submit(poll_until_done, tid, info["label"]): (tid, info)
            for tid, info in task_map.items()
        }
        for future in as_completed(futures):
            tid, info = futures[future]
            try:
                result = future.result()
            except RuntimeError as e:
                if "db_lock" in str(e):
                    print(f"  [DB LOCK] {info['label']} → retry scheduled", flush=True)
                    retry_queue.append(info["meta"])
                    continue
                result = None
            if result:
                bt = result.get("backtest") or {}
                markets = bt.get("markets", {}) if isinstance(bt, dict) else {}
                correct = bt.get("correct", 0) or sum(1 for v in markets.values() if v.get("correct") is True)
                total   = bt.get("evaluable", 0) or sum(1 for v in markets.values() if v.get("correct") is not None)
                score_str = f"{correct}/{total}" if total else "n/a"
                print(f"  Done [{info['match_id']}] {info['label']} → {score_str} correct", flush=True)
                results.append({"id": info["match_id"], "label": info["label"], "correct": correct, "total": total})
            else:
                results.append({"id": info["match_id"], "label": info["label"], "correct": 0, "total": 0, "failed": True})

    # Retry DB-lock failures satu per satu
    for meta in retry_queue:
        mid = meta.get("id") or meta.get("match_id")
        label = f"{meta.get('home_team','?')} vs {meta.get('away_team','?')}"
        print(f"  [RETRY] [{mid}] {label}")
        time.sleep(5)
        tid2 = submit_predict(mid)
        if tid2:
            result = poll_until_done(tid2, label)
            if result:
                bt = result.get("backtest") or {}
                markets = bt.get("markets", {}) if isinstance(bt, dict) else {}
                correct = bt.get("correct", 0) or sum(1 for v in markets.values() if v.get("correct") is True)
                total   = bt.get("evaluable", 0) or sum(1 for v in markets.values() if v.get("correct") is not None)
                print(f"  Retry Done [{mid}] {label} → {correct}/{total} correct")
                results.append({"id": mid, "label": label, "correct": correct, "total": total})
            else:
                results.append({"id": mid, "label": label, "correct": 0, "total": 0, "failed": True})

    return results


def get_summary():
    r = requests.get(f"{BASE_URL}/predict/backtest/summary", timeout=60)
    r.raise_for_status()
    return r.json()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--league", default=None, help="Filter liga (e.g. 'Premier League')")
    parser.add_argument("--limit", type=int, default=71)
    parser.add_argument("--ids", default=None, help="Comma-separated match IDs")
    parser.add_argument("--all", action="store_true", help="Semua liga")
    parser.add_argument("--batch-size", type=int, default=3)
    parser.add_argument("--include-done", action="store_true", help="Re-predict matches yang sudah ada prediksinya")
    args = parser.parse_args()

    global BATCH_SIZE
    BATCH_SIZE = args.batch_size

    # Ambil kandidat
    if args.ids:
        id_list = [int(x.strip()) for x in args.ids.split(",")]
        candidates = [{"id": i, "home_team": "?", "away_team": "?"} for i in id_list]
    elif args.all:
        candidates = get_candidates(league=None, limit=args.limit, include_done=args.include_done)
    else:
        league = args.league or "Premier League"
        candidates = get_candidates(league=league, limit=args.limit, include_done=args.include_done)

    print(f"\n=== Backtest: {len(candidates)} matches, batch size={BATCH_SIZE} ===\n", flush=True)
    if not candidates:
        print("Tidak ada kandidat. Coba --all atau ubah --league.")
        sys.exit(1)

    all_results = []
    batches = [candidates[i:i+BATCH_SIZE] for i in range(0, len(candidates), BATCH_SIZE)]

    for i, batch in enumerate(batches):
        labels = [f"[{m.get('id') or m.get('match_id')}] {m.get('home_team','?')} vs {m.get('away_team','?')}" for m in batch]
        print(f"--- Batch {i+1}/{len(batches)}: {', '.join(labels)} ---", flush=True)
        batch_results = run_batch(batch)
        all_results.extend(batch_results)

        done = len(all_results)
        succeeded = [r for r in all_results if not r.get("failed")]
        total_correct = sum(r["correct"] for r in succeeded)
        total_markets = sum(r["total"] for r in succeeded)
        if total_markets:
            running_acc = total_correct / total_markets * 100
            print(f"  Running accuracy: {total_correct}/{total_markets} = {running_acc:.1f}%  ({done} matches done)\n", flush=True)

        if i < len(batches) - 1:
            time.sleep(BATCH_PAUSE)

    # Summary akhir dari endpoint
    print("\n=== FINAL SUMMARY (dari DB) ===")
    try:
        summary = get_summary()
        per_market = summary.get("per_market", {})
        for mkt, stats in per_market.items():
            acc = stats.get("accuracy_pct") or 0
            n = stats.get("evaluable", 0)
            print(f"  {mkt:<18}: {acc:.1f}%  ({n} evaluated)")
        print(f"\n  Overall: {summary.get('overall_accuracy_pct') or 0:.1f}%  ({summary.get('total_evaluable', 0)} total)")
    except Exception as e:
        print(f"  Gagal ambil summary: {e}")

    print("\nDone.")


if __name__ == "__main__":
    main()
