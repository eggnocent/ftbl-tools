"""
Sprint 4 — Fresh 200-match out-of-sample validation.

Exclude SEMUA IDs yang sudah dipakai (v4 in-sample + OOS 100).
Target: BB global ≥68% = ship-ready confident.

Distribusi scaled 2x:
  Premier League : 20
  Championship   : 40
  La Liga        : 40
  Bundesliga     : 40
  2. Bundesliga  : 60
"""
import time, json, os, re, threading, requests, sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from math import sqrt

API, BATCH, POLL_INTERVAL, TIMEOUT = "http://localhost:8001/api", 3, 2, 300

LEAGUE_QUOTA = {
    "Premier League": 20, "Championship": 40, "La Liga": 40,
    "Bundesliga": 40, "2. Bundesliga": 60,
}
MARKETS = ["over_under", "asian_handicap", "btts", "1x2", "eu_handicap"]
MARKET_LABELS = {"asian_handicap":"AH","btts":"BTTS","over_under":"O/U","1x2":"1X2","eu_handicap":"EU HDP"}

_print_lock = threading.Lock()
def ppr(*a, **kw):
    with _print_lock: print(*a, **kw, flush=True)


def wilson(k, n, z=1.96):
    if n == 0: return (0.0, 0.0)
    p = k / n
    denom = 1 + z*z/n
    center = (p + z*z/(2*n)) / denom
    band = (z*sqrt(p*(1-p)/n + z*z/(4*n*n))) / denom
    return (max(0, center-band), min(1, center+band))


def load_match_ids() -> list[tuple[int, str]]:
    # Exclude all known previously-used IDs
    used = set()
    for f in [
        "logs/backtest_tier1_v4.json",
        "logs/backtest_tier1_v3_flip.json",
        "logs/backtest_tier1_v2_relaxed.json",
        "logs/backtest_tier1_oos.json",
        "logs/backtest_tier1_oos_v4flip.json",
        "logs/backtest_tier1_oos_v4_2bfix.json",
        "logs/backtest_tier1_oos_sprint1_run1.json",
        "logs/backtest_tier1_oos_sprint1_run2.json",
        "logs/backtest_tier1_oos_sprint1_run3.json",
        "logs/backtest_tier1_oos_sprint2_v1.json",
        "logs/backtest_tier1_oos_sprint2_final.json",
    ]:
        try:
            used.update(r["match_id"] for r in json.load(open(f))["results"])
        except (FileNotFoundError, KeyError, json.JSONDecodeError):
            pass
    ppr(f"  Excluded IDs dari semua run sebelumnya: {len(used)}")

    conn = sqlite3.connect("football.db")
    cur = conn.cursor()
    all_ids = []
    placeholders = ",".join("?" * len(used)) if used else "NULL"
    for league, quota in LEAGUE_QUOTA.items():
        q = f"""
            SELECT m.id, m.league FROM matches m
            WHERE m.league = ?
              AND m.status = 'finished'
              AND m.home_score IS NOT NULL AND m.away_score IS NOT NULL
              AND m.id NOT IN ({placeholders})
              AND EXISTS(SELECT 1 FROM team_stats ts WHERE ts.team_name=m.home_team AND ts.league=m.league AND ts.xg_per_match IS NOT NULL)
              AND EXISTS(SELECT 1 FROM team_stats ts WHERE ts.team_name=m.away_team AND ts.league=m.league AND ts.xg_per_match IS NOT NULL)
              AND EXISTS(SELECT 1 FROM match_lineups ml WHERE ml.match_id=m.id AND ml.sofascore_event_id IS NOT NULL)
            ORDER BY m.match_date DESC
            LIMIT ?
        """
        params = [league] + list(used) + [quota]
        cur.execute(q, params)
        rows = cur.fetchall()
        ppr(f"  {league:<20} → {len(rows)} fresh match (target {quota})")
        all_ids.extend(rows)
    conn.close()
    return all_ids


def backtest_one(idx, total, mid, league):
    try:
        m = requests.get(f"{API}/matches/{mid}", timeout=10).json()
    except Exception as e:
        ppr(f"[{idx:3d}/{total}] ID {mid} fetch err: {e}"); return None
    home, away = m.get("home_team","?"), m.get("away_team","?")
    score = f"{m.get('home_score') or 0}-{m.get('away_score') or 0}"
    try:
        r = requests.post(f"{API}/predict/{mid}?backtest=true&use_llm_turn1=true", timeout=15)
        r.raise_for_status(); task_id = r.json()["task_id"]
    except Exception as e:
        ppr(f"[{idx:3d}/{total}] ID {mid} trigger err: {e}"); return None
    start = time.time()
    while time.time() - start < TIMEOUT:
        time.sleep(POLL_INTERVAL)
        try: s = requests.get(f"{API}/predict/task/{task_id}", timeout=10).json()
        except: continue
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
            ppr(f"[{idx:3d}/{total}] {league[:14]:14} | {home[:14]:14} vs {away[:14]:14} {score} | BB:{lbl:<5} {icon} tag={fwb_tag or '-':<10} [{elapsed}s]")
            return {"match_id":mid,"league":league,"match":f"{home} vs {away}","score":score,
                    "markets":markets,"best_bet_market":bb_mkt,"bb_correct":bb_correct,"fwb_tag":fwb_tag}
        if s.get("status") == "error":
            ppr(f"[{idx:3d}/{total}] ID {mid} task err: {s.get('error')}"); return None
    ppr(f"[{idx:3d}/{total}] ID {mid} TIMEOUT"); return None


def run():
    print(f"\n{'='*78}\n  SPRINT 4 — FRESH 200-MATCH OOS VALIDATION\n{'='*78}\n")
    id_pairs = load_match_ids()
    total = len(id_pairs)
    print(f"\n  Total: {total} fresh matches | batch={BATCH}\n")
    results = []
    indexed = [(i, mid, lg) for i, (mid, lg) in enumerate(id_pairs, 1)]
    for start_i in range(0, total, BATCH):
        batch = indexed[start_i: start_i + BATCH]
        with ThreadPoolExecutor(max_workers=BATCH) as ex:
            futures = {ex.submit(backtest_one, i, total, mid, lg): (mid,lg) for i,mid,lg in batch}
            for fut in as_completed(futures):
                res = fut.result()
                if res: results.append(res)

    print(f"\n{'='*78}\n  RINGKASAN Sprint 4 ({len(results)}/{total})\n{'='*78}")
    per_mkt = {}
    for row in results:
        for mkt, md in row["markets"].items():
            per_mkt.setdefault(mkt, {"correct":0,"eval":0})
            if md.get("correct") is not None:
                per_mkt[mkt]["eval"] += 1
                if md["correct"]: per_mkt[mkt]["correct"] += 1
    print(f"\n  {'Market':<15} {'Benar':>10}  {'Acc':>5}  CI95")
    for mkt in MARKETS:
        d = per_mkt.get(mkt)
        if not d or d["eval"]==0: continue
        acc = round(d["correct"]/d["eval"]*100)
        lo, hi = wilson(d["correct"], d["eval"])
        print(f"  {MARKET_LABELS.get(mkt,mkt):<15} {d['correct']:4d}/{d['eval']:4d}  {acc:3d}%  [{round(lo*100)}%-{round(hi*100)}%]")

    print(f"\n  PER-LIGA BB:")
    per_liga = {}
    for row in results:
        lg = row["league"]; per_liga.setdefault(lg, {"w":0,"l":0,"p":0})
        if row["bb_correct"] is True: per_liga[lg]["w"] += 1
        elif row["bb_correct"] is False: per_liga[lg]["l"] += 1
        else: per_liga[lg]["p"] += 1
    for lg in LEAGUE_QUOTA:
        d = per_liga.get(lg, {"w":0,"l":0,"p":0})
        ev = d["w"]+d["l"]; ac = round(d["w"]/ev*100) if ev else 0
        lo, hi = wilson(d["w"], ev)
        print(f"    {lg:<20} {d['w']:3d}/{ev:3d}  {ac:3d}%  CI95=[{round(lo*100)}%-{round(hi*100)}%]  ({d['p']} push)")

    bb_w = sum(1 for r in results if r["bb_correct"] is True)
    bb_l = sum(1 for r in results if r["bb_correct"] is False)
    bb_p = sum(1 for r in results if r["bb_correct"] is None)
    bb_e = bb_w+bb_l; bb_a = round(bb_w/bb_e*100) if bb_e else 0
    lo, hi = wilson(bb_w, bb_e)
    print(f"\n  BB global       {bb_w:3d}/{bb_e:3d}  {bb_a:3d}%  CI95=[{round(lo*100)}%-{round(hi*100)}%]  ({bb_p} push)")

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
        print(f"    {MARKET_LABELS.get(mkt,mkt):<10} {d['w']:3d}/{ev:3d}  {ac:3d}%  ({d['p']} push)")

    os.makedirs("logs", exist_ok=True)
    out = "logs/backtest_sprint4_fresh200.json"
    with open(out, "w") as f:
        json.dump({"total":total,"done":len(results),"per_market":per_mkt,"per_liga":per_liga,
                   "best_bet":{"win":bb_w,"lose":bb_l,"push":bb_p,"acc":bb_a},
                   "best_bet_by_market":bb_by_mkt,"results":results}, f, indent=2)
    print(f"\n  Tersimpan: {out}\n{'='*78}\n")


if __name__ == "__main__":
    run()
