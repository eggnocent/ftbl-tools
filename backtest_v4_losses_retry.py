"""
Re-run hanya BB-loss matches dari v4 dengan reasoning model (o4-mini / o1-mini).

Tujuan: test apakah reasoning model bisa convert BB-loss → win di matches yang
hard-to-call. Sample 26 losses kecil tapi targeted.

Sebelum run:
  1. Set OPENAI_MODEL=o4-mini di .env
  2. Restart backend
"""
import time, json, os, threading, requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from math import sqrt

API, BATCH, POLL_INTERVAL, TIMEOUT = "http://localhost:8001/api", 2, 3, 600  # longer timeout for reasoning

V4_FILE = "logs/backtest_tier1_v4.json"

MARKET_LABELS = {"asian_handicap":"AH","btts":"BTTS","over_under":"O/U","1x2":"1X2","eu_handicap":"EU HDP"}

_print_lock = threading.Lock()
def ppr(*a, **kw):
    with _print_lock: print(*a, **kw, flush=True)

def wilson(k, n, z=1.96):
    if n == 0: return (0.0, 0.0)
    p = k/n; d = 1+z*z/n
    c = (p + z*z/(2*n))/d
    b = (z*sqrt(p*(1-p)/n + z*z/(4*n*n)))/d
    return (max(0,c-b), min(1,c+b))


def load_loss_ids():
    d = json.load(open(V4_FILE))
    losses = [r for r in d['results'] if r.get('bb_correct') is False]
    return losses


def backtest_one(idx, total, original):
    mid = original['match_id']
    try:
        r = requests.post(f"{API}/predict/{mid}?backtest=true&use_llm_turn1=true", timeout=15)
        r.raise_for_status(); task_id = r.json()["task_id"]
    except Exception as e:
        ppr(f"[{idx:3d}/{total}] {mid} trigger err: {e}"); return None
    start = time.time()
    while time.time() - start < TIMEOUT:
        time.sleep(POLL_INTERVAL)
        try: s = requests.get(f"{API}/predict/task/{task_id}", timeout=10).json()
        except: continue
        if s.get("status") == "done":
            result = s.get("result") or {}; bt = result.get("backtest") or {}
            markets = bt.get("markets") or {}; elapsed = round(time.time()-start)
            new_bb_mkt = (result.get("best_bet") or {}).get("market")
            new_bb_md = markets.get(new_bb_mkt) if new_bb_mkt else None
            new_bb_correct = new_bb_md["correct"] if new_bb_md else None

            old_bb_mkt = original['best_bet_market']
            old_lbl = MARKET_LABELS.get(old_bb_mkt, old_bb_mkt or '?')
            new_lbl = MARKET_LABELS.get(new_bb_mkt, new_bb_mkt or '?')

            old_icon = "✗"  # by definition, all are losses
            new_icon = "✓" if new_bb_correct is True else ("✗" if new_bb_correct is False else "~")
            change = "FLIP" if (new_bb_mkt != old_bb_mkt or new_bb_correct != False) else "same"

            ppr(f"[{idx:3d}/{total}] {original['match'][:32]:32} {original['score']:5} | "
                f"v4: {old_lbl}:{old_icon} → o4: {new_lbl}:{new_icon} [{change}] [{elapsed}s]")

            return {
                "match_id": mid, "match": original['match'], "score": original['score'],
                "league": original.get('league'),
                "old_bb_market": old_bb_mkt, "old_correct": False,
                "new_bb_market": new_bb_mkt, "new_correct": new_bb_correct,
                "elapsed": elapsed,
            }
        if s.get("status") == "error":
            ppr(f"[{idx:3d}/{total}] {mid} task err: {s.get('error')}"); return None
    ppr(f"[{idx:3d}/{total}] {mid} TIMEOUT"); return None


def run():
    print(f"\n{'='*78}\n  V4 BB-LOSS RETRY with REASONING MODEL\n{'='*78}\n")
    losses = load_loss_ids()
    total = len(losses)
    print(f"  Total v4 BB-losses: {total}\n")
    print(f"  WARNING: Each o-series prediction ~15-30s — total ~{total*20//BATCH}s estimated\n")

    results = []
    indexed = list(enumerate(losses, 1))
    for start_i in range(0, total, BATCH):
        batch = indexed[start_i: start_i + BATCH]
        with ThreadPoolExecutor(max_workers=BATCH) as ex:
            futures = {ex.submit(backtest_one, i, total, orig): orig['match_id'] for i, orig in batch}
            for fut in as_completed(futures):
                res = fut.result()
                if res: results.append(res)

    print(f"\n{'='*78}\n  RINGKASAN ({len(results)}/{total})\n{'='*78}")
    converted = sum(1 for r in results if r['new_correct'] is True)
    still_lose = sum(1 for r in results if r['new_correct'] is False)
    new_push = sum(1 for r in results if r['new_correct'] is None)
    print(f"\n  Of {total} v4 BB-losses, dengan reasoning model:")
    print(f"    CONVERTED to win: {converted}/{total} = {round(converted/total*100)}%")
    print(f"    Still lost:       {still_lose}/{total}")
    print(f"    Now push (no BB): {new_push}/{total}")

    # If we adopt o4-mini results: how would total v4 BB stack up?
    # Original v4: 52 wins, 26 losses, 22 push (78 eval)
    # New: 52 wins (preserved if winners not affected) + converted - still_lose (no, just count)
    # Net BB after retry on losses: 52 + converted = new wins
    new_total_w = 52 + converted
    new_total_e = 78 - new_push  # push doesn't count in eval
    new_acc = round(new_total_w / new_total_e * 100) if new_total_e else 0
    print(f"\n  Hypothetical v4 BB (if adopt o4 on losses):")
    print(f"    {new_total_w}/{new_total_e} = {new_acc}% (was 52/78 = 67%)")

    # Per-market breakdown of conversions
    print(f"\n  Conversion by old/new market:")
    from collections import Counter
    flip_pat = Counter()
    for r in results:
        old = MARKET_LABELS.get(r['old_bb_market'], r['old_bb_market'] or '?')
        new = MARKET_LABELS.get(r['new_bb_market'], r['new_bb_market'] or '?')
        outcome = 'WIN' if r['new_correct'] else ('LOSS' if r['new_correct'] is False else 'PUSH')
        flip_pat[f'{old}→{new}:{outcome}'] += 1
    for k, v in flip_pat.most_common():
        print(f'    {k}: {v}')

    os.makedirs("logs", exist_ok=True)
    with open("logs/v4_losses_retry.json", "w") as f:
        json.dump({"total":total,"results":results,"converted":converted}, f, indent=2)
    print(f"\n  Tersimpan: logs/v4_losses_retry.json\n{'='*78}\n")


if __name__ == "__main__":
    run()
