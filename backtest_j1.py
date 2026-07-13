"""
Backtest fokus J1 League — 359 matches data-lengkap.

Sample raksasa, CI Wilson ±5pp. Kalau hasil >65% = Asian Handicap territory
yang biasanya dimention syndicates pro karena less efficient market.
"""
import time, json, os, threading, requests, sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from math import sqrt

API, BATCH, POLL_INTERVAL, TIMEOUT = "http://localhost:8001/api", 3, 2, 300
LEAGUE = "J1 League"

MARKETS = ["over_under", "asian_handicap", "btts", "1x2", "eu_handicap"]
MARKET_LABELS = {"asian_handicap":"AH","btts":"BTTS","over_under":"O/U","1x2":"1X2","eu_handicap":"EU HDP"}

_print_lock = threading.Lock()
def ppr(*a, **kw):
    with _print_lock: print(*a, **kw, flush=True)

def wilson(k, n, z=1.96):
    if n == 0: return (0.0, 0.0)
    p = k/n; d = 1+z*z/n
    c = (p + z*z/(2*n))/d
    b = (z*sqrt(p*(1-p)/n + z*z/(4*n*n)))/d
    return (max(0, c-b), min(1, c+b))


def load_match_ids(limit: int | None = None):
    conn = sqlite3.connect("football.db")
    cur = conn.cursor()
    q = f"""
        SELECT m.id FROM matches m
        WHERE m.league = ?
          AND m.status = 'finished'
          AND m.home_score IS NOT NULL AND m.away_score IS NOT NULL
          AND EXISTS(SELECT 1 FROM team_stats ts WHERE ts.team_name=m.home_team AND ts.league=m.league AND ts.xg_per_match IS NOT NULL)
          AND EXISTS(SELECT 1 FROM team_stats ts WHERE ts.team_name=m.away_team AND ts.league=m.league AND ts.xg_per_match IS NOT NULL)
          AND EXISTS(SELECT 1 FROM match_lineups ml WHERE ml.match_id=m.id AND ml.sofascore_event_id IS NOT NULL)
        ORDER BY m.match_date DESC
    """
    if limit: q += f" LIMIT {limit}"
    cur.execute(q, (LEAGUE,))
    ids = [r[0] for r in cur.fetchall()]
    conn.close()
    return ids


def backtest_one(idx, total, mid):
    try:
        m = requests.get(f"{API}/matches/{mid}", timeout=10).json()
    except Exception as e:
        ppr(f"[{idx:3d}/{total}] {mid} fetch err: {e}"); return None
    home, away = m.get("home_team","?"), m.get("away_team","?")
    score = f"{m.get('home_score') or 0}-{m.get('away_score') or 0}"
    try:
        r = requests.post(f"{API}/predict/{mid}?backtest=true&use_llm_turn1=true", timeout=15)
        r.raise_for_status(); task_id = r.json()["task_id"]
    except Exception as e:
        ppr(f"[{idx:3d}/{total}] {mid} trigger err: {e}"); return None
    start = time.time()
    while time.time() - start < TIMEOUT:
        time.sleep(POLL_INTERVAL)
        try: s = requests.get(f"{API}/predict/task/{task_id}", timeout=10).json()
        except Exception: continue
        if s.get("status") == "done":
            result = s.get("result") or {}; bt = result.get("backtest") or {}
            markets = bt.get("markets") or {}; elapsed = round(time.time()-start)
            bb_mkt = (result.get("best_bet") or {}).get("market")
            bb_md = markets.get(bb_mkt) if bb_mkt else None
            bb_correct = bb_md["correct"] if bb_md else None
            fwb_tag = None
            for _mk in ("asian_handicap","1x2"):
                _r = (markets.get(_mk) or {}).get("reasoning") or ""
                for t in ("SCENARIO_D","DISAGREE","LLM_OFF","AGREE"):
                    if f"[{t}]" in _r: fwb_tag = t; break
                if fwb_tag: break
            icon = "✓" if bb_correct is True else ("✗" if bb_correct is False else "~")
            lbl = MARKET_LABELS.get(bb_mkt, bb_mkt or "?")
            ppr(f"[{idx:3d}/{total}] {home[:18]:18} vs {away[:18]:18} {score} | BB:{lbl:<6} {icon} tag={fwb_tag or '-':<10} [{elapsed}s]")
            return {"match_id":mid,"match":f"{home} vs {away}","score":score,
                    "markets":markets,"best_bet_market":bb_mkt,"bb_correct":bb_correct,"fwb_tag":fwb_tag}
        if s.get("status") == "error":
            ppr(f"[{idx:3d}/{total}] {mid} err: {s.get('error')}"); return None
    ppr(f"[{idx:3d}/{total}] {mid} TIMEOUT"); return None


def run(limit=None):
    print(f"\n{'='*78}\n  J1 LEAGUE FOCUSED BACKTEST\n{'='*78}\n")
    ids = load_match_ids(limit=limit)
    total = len(ids)
    print(f"  Total J1 matches data-lengkap: {total}\n")

    results = []
    indexed = list(enumerate(ids, 1))
    for start_i in range(0, total, BATCH):
        batch = indexed[start_i: start_i + BATCH]
        with ThreadPoolExecutor(max_workers=BATCH) as ex:
            futures = {ex.submit(backtest_one, i, total, mid): mid for i, mid in batch}
            for fut in as_completed(futures):
                res = fut.result()
                if res: results.append(res)

    print(f"\n{'='*78}\n  RINGKASAN J1 ({len(results)}/{total})\n{'='*78}")
    per_mkt = {}
    for row in results:
        for mkt, md in row["markets"].items():
            per_mkt.setdefault(mkt, {"correct":0,"eval":0})
            if md.get("correct") is not None:
                per_mkt[mkt]["eval"] += 1
                if md["correct"]: per_mkt[mkt]["correct"] += 1
    print(f"\n  Market acc:")
    for mkt in MARKETS:
        d = per_mkt.get(mkt)
        if not d or d["eval"]==0: continue
        acc = round(d["correct"]/d["eval"]*100)
        lo, hi = wilson(d["correct"], d["eval"])
        print(f"  {MARKET_LABELS.get(mkt,mkt):<10} {d['correct']:3d}/{d['eval']:3d}  {acc:3d}%  CI95=[{round(lo*100)}%-{round(hi*100)}%]")

    bb_w = sum(1 for r in results if r["bb_correct"] is True)
    bb_l = sum(1 for r in results if r["bb_correct"] is False)
    bb_p = sum(1 for r in results if r["bb_correct"] is None)
    bb_e = bb_w+bb_l; bb_a = round(bb_w/bb_e*100) if bb_e else 0
    lo, hi = wilson(bb_w, bb_e)
    print(f"\n  BB global J1    {bb_w:3d}/{bb_e:3d}  {bb_a:3d}%  CI95=[{round(lo*100)}%-{round(hi*100)}%]  ({bb_p} push)")

    print(f"\n  BB per market:")
    bb_by_mkt = {}
    for row in results:
        mkt = row["best_bet_market"] or "unknown"
        bb_by_mkt.setdefault(mkt, {"w":0,"l":0,"p":0})
        if row["bb_correct"] is True: bb_by_mkt[mkt]["w"] += 1
        elif row["bb_correct"] is False: bb_by_mkt[mkt]["l"] += 1
        else: bb_by_mkt[mkt]["p"] += 1
    for mkt, d in sorted(bb_by_mkt.items(), key=lambda x: -(x[1]["w"]+x[1]["l"])):
        ev = d["w"]+d["l"]; ac = round(d["w"]/ev*100) if ev else 0
        lo, hi = wilson(d["w"], ev)
        print(f"    {MARKET_LABELS.get(mkt,mkt):<10} {d['w']:3d}/{ev:3d}  {ac:3d}%  CI95=[{round(lo*100)}%-{round(hi*100)}%]")

    print(f"\n  Tag distribution (BB):")
    tag_d = {}
    for row in results:
        t = row.get("fwb_tag") or "NO_TAG"
        tag_d.setdefault(t, {"w":0,"l":0,"p":0})
        if row["bb_correct"] is True: tag_d[t]["w"] += 1
        elif row["bb_correct"] is False: tag_d[t]["l"] += 1
        else: tag_d[t]["p"] += 1
    for t, d in tag_d.items():
        ev = d["w"]+d["l"]; ac = round(d["w"]/ev*100) if ev else 0
        print(f"    {t:<12} {d['w']:3d}/{ev:3d} = {ac}%  ({d['p']} push)")

    os.makedirs("logs", exist_ok=True)
    out = "logs/backtest_j1_focused.json"
    with open(out, "w") as f:
        json.dump({"total":total,"done":len(results),"per_market":per_mkt,
                   "best_bet":{"win":bb_w,"lose":bb_l,"push":bb_p,"acc":bb_a},
                   "best_bet_by_market":bb_by_mkt,"results":results}, f, indent=2)
    print(f"\n  Tersimpan: {out}\n{'='*78}\n")


if __name__ == "__main__":
    import sys
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else None
    run(limit=limit)
