"""
Backtest Tier 1 (OpenAI gpt-4o-mini + prompt v2) — 100 matches.

Distribusi:
  - Premier League : 10
  - Championship   : 20
  - La Liga        : 20
  - Bundesliga     : 20
  - 2. Bundesliga  : 30

LLM Turn 1 ON (use_llm_turn1=true). Sampling: match finished terbaru per liga.

Output:
  - logs/backtest_tier1.json
  - Ringkasan per-market, per-liga, BB accuracy, Framework B tag distribution
"""
import time
import json
import os
import re
import threading
import requests
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed

API           = "http://localhost:8001/api"
BATCH         = 3
POLL_INTERVAL = 2
TIMEOUT       = 300

LEAGUE_QUOTA = {
    "Premier League":  10,
    "Championship":    20,
    "La Liga":         20,
    "Bundesliga":      20,
    "2. Bundesliga":   30,
}
MARKETS = ["over_under", "asian_handicap", "btts", "1x2", "eu_handicap"]
MARKET_LABELS = {
    "asian_handicap": "AH", "btts": "BTTS", "over_under": "O/U",
    "1x2": "1X2", "eu_handicap": "EU HDP",
}

_print_lock = threading.Lock()
def ppr(*a, **kw):
    with _print_lock:
        print(*a, **kw, flush=True)


def load_match_ids() -> list[tuple[int, str]]:
    """Ambil N match terbaru per liga (finished, ada skor)."""
    conn = sqlite3.connect("football.db")
    cur  = conn.cursor()
    all_ids: list[tuple[int, str]] = []
    for league, quota in LEAGUE_QUOTA.items():
        cur.execute("""
            SELECT id, league FROM matches
            WHERE league = ?
              AND status = 'finished'
              AND home_score IS NOT NULL
              AND away_score IS NOT NULL
            ORDER BY match_date DESC
            LIMIT ?
        """, (league, quota))
        rows = cur.fetchall()
        ppr(f"  {league:<20} → {len(rows)} match ambil (quota {quota})")
        all_ids.extend(rows)
    conn.close()
    return all_ids


def backtest_one(idx: int, total: int, mid: int, league: str) -> dict | None:
    try:
        m = requests.get(f"{API}/matches/{mid}", timeout=10).json()
    except Exception as e:
        ppr(f"[{idx:3d}/{total}] ID {mid} fetch error: {e}")
        return None

    home       = m.get("home_team", "?")
    away       = m.get("away_team", "?")
    home_score = m.get("home_score") or 0
    away_score = m.get("away_score") or 0
    score      = f"{home_score}-{away_score}"

    try:
        r = requests.post(
            f"{API}/predict/{mid}?backtest=true&use_llm_turn1=true",
            timeout=15,
        )
        r.raise_for_status()
        task_id = r.json()["task_id"]
    except Exception as e:
        ppr(f"[{idx:3d}/{total}] ID {mid} trigger error: {e}")
        return None

    start = time.time()
    while time.time() - start < TIMEOUT:
        time.sleep(POLL_INTERVAL)
        try:
            s = requests.get(f"{API}/predict/task/{task_id}", timeout=10).json()
        except Exception:
            continue

        if s.get("status") == "done":
            result  = s.get("result") or {}
            bt      = result.get("backtest") or {}
            markets = bt.get("markets") or {}
            elapsed = round(time.time() - start)

            bb_mkt     = (result.get("best_bet") or {}).get("market")
            bb_md      = markets.get(bb_mkt) if bb_mkt else None
            bb_correct = bb_md["correct"] if bb_md else None

            # Extract Framework B tag dari AH reasoning (atau 1x2 reasoning)
            fwb_tag = None
            for _mk in ("asian_handicap", "1x2"):
                _r = (markets.get(_mk) or {}).get("reasoning") or ""
                for tag in ("AGREE", "DISAGREE", "SCENARIO_D", "LLM_OFF"):
                    if tag in _r:
                        fwb_tag = tag
                        break
                if fwb_tag:
                    break

            icon_bb = "✓" if bb_correct is True else ("✗" if bb_correct is False else "~")
            bb_label = MARKET_LABELS.get(bb_mkt, bb_mkt or "?")
            ppr(
                f"[{idx:3d}/{total}] {league[:14]:14} | "
                f"{home[:14]:14} vs {away[:14]:14} {score} | "
                f"BB:{bb_label:<5} {icon_bb}  tag={fwb_tag or '-':<10}  [{elapsed}s]"
            )

            return {
                "match_id":        mid,
                "league":          league,
                "match":           f"{home} vs {away}",
                "score":           score,
                "markets":         markets,
                "best_bet_market": bb_mkt,
                "bb_correct":      bb_correct,
                "fwb_tag":         fwb_tag,
            }

        if s.get("status") == "error":
            ppr(f"[{idx:3d}/{total}] ID {mid} task error: {s.get('error')}")
            return None

    ppr(f"[{idx:3d}/{total}] ID {mid} TIMEOUT")
    return None


def run():
    print(f"\n{'='*78}")
    print(f"  BACKTEST TIER 1 (OpenAI gpt-4o-mini + prompt v2) — 100 matches")
    print(f"{'='*78}\n")

    id_pairs = load_match_ids()
    total    = len(id_pairs)
    print(f"\n  Total: {total} matches | batch={BATCH} | LLM=ON (Turn 1)\n")

    results = []
    indexed = [(i, mid, lg) for i, (mid, lg) in enumerate(id_pairs, 1)]

    for batch_start in range(0, total, BATCH):
        batch = indexed[batch_start: batch_start + BATCH]
        with ThreadPoolExecutor(max_workers=BATCH) as ex:
            futures = {ex.submit(backtest_one, idx, total, mid, lg): (mid, lg)
                       for idx, mid, lg in batch}
            for fut in as_completed(futures):
                res = fut.result()
                if res:
                    results.append(res)

    # ── Per-market accuracy ──────────────────────────────────────────────────
    print(f"\n{'='*78}")
    print(f"  RINGKASAN ({len(results)}/{total} selesai)")
    print(f"{'='*78}")

    per_mkt: dict[str, dict] = {}
    for row in results:
        for mkt, md in row["markets"].items():
            per_mkt.setdefault(mkt, {"correct": 0, "eval": 0})
            if md.get("correct") is not None:
                per_mkt[mkt]["eval"] += 1
                if md["correct"]:
                    per_mkt[mkt]["correct"] += 1

    print(f"\n  {'Market':<15} {'Benar':>10}  {'Acc':>5}  Bar")
    print(f"  {'-'*55}")
    for mkt in MARKETS:
        d = per_mkt.get(mkt)
        if not d or d["eval"] == 0:
            continue
        acc = round(d["correct"] / d["eval"] * 100)
        bar = "█" * (acc // 5) + "░" * (20 - acc // 5)
        print(f"  {MARKET_LABELS.get(mkt,mkt):<15} {d['correct']:4d}/{d['eval']:4d}  {acc:3d}%  {bar}")

    # ── Per-liga accuracy ───────────────────────────────────────────────────
    print(f"\n  PER-LIGA accuracy (BB):")
    per_liga: dict[str, dict] = {}
    for row in results:
        lg = row["league"]
        per_liga.setdefault(lg, {"w": 0, "l": 0, "p": 0})
        if row["bb_correct"] is True:   per_liga[lg]["w"] += 1
        elif row["bb_correct"] is False: per_liga[lg]["l"] += 1
        else:                            per_liga[lg]["p"] += 1
    for lg in LEAGUE_QUOTA:
        d = per_liga.get(lg, {"w": 0, "l": 0, "p": 0})
        ev = d["w"] + d["l"]
        acc = round(d["w"] / ev * 100) if ev else 0
        print(f"    {lg:<20} {d['w']:3d}/{ev:3d}  {acc:3d}%  ({d['p']} push)")

    # ── Best Bet global ─────────────────────────────────────────────────────
    bb_w = sum(1 for r in results if r["bb_correct"] is True)
    bb_l = sum(1 for r in results if r["bb_correct"] is False)
    bb_p = sum(1 for r in results if r["bb_correct"] is None)
    bb_e = bb_w + bb_l
    bb_a = round(bb_w / bb_e * 100) if bb_e else 0
    bb_bar = "█" * (bb_a // 5) + "░" * (20 - bb_a // 5)
    print(f"\n  {'BEST BET (global)':<20} {bb_w:3d}/{bb_e:3d}  {bb_a:3d}%  {bb_bar}  ({bb_p} push)")

    # ── BB per market ───────────────────────────────────────────────────────
    print(f"\n  BB per market:")
    bb_mkt_d: dict[str, dict] = {}
    for row in results:
        mkt = row["best_bet_market"] or "unknown"
        bb_mkt_d.setdefault(mkt, {"w": 0, "l": 0, "p": 0})
        if row["bb_correct"] is True:   bb_mkt_d[mkt]["w"] += 1
        elif row["bb_correct"] is False: bb_mkt_d[mkt]["l"] += 1
        else:                            bb_mkt_d[mkt]["p"] += 1
    for mkt, d in sorted(bb_mkt_d.items(), key=lambda x: -(x[1]["w"]+x[1]["l"])):
        ev = d["w"] + d["l"]
        ac = round(d["w"] / ev * 100) if ev else 0
        print(f"    {MARKET_LABELS.get(mkt,mkt):<10} {d['w']:3d}/{ev:3d}  {ac:3d}%  ({d['p']} push)")

    # ── Framework B tag distribution + per-tag 1X2 accuracy ────────────────
    print(f"\n  FRAMEWORK B tag (AH/1X2 reasoning):")
    tag_d: dict[str, dict] = {}
    for row in results:
        tag = row["fwb_tag"] or "NO_TAG"
        md = row["markets"].get("1x2") or {}
        tag_d.setdefault(tag, {"n": 0, "w": 0, "e": 0})
        tag_d[tag]["n"] += 1
        if md.get("correct") is not None:
            tag_d[tag]["e"] += 1
            if md["correct"]:
                tag_d[tag]["w"] += 1
    for tag, d in sorted(tag_d.items(), key=lambda x: -x[1]["n"]):
        acc = round(d["w"]/d["e"]*100) if d["e"] else 0
        pct = round(d["n"]/total*100)
        print(f"    {tag:<12} n={d['n']:3d} ({pct:2d}%)  1X2 acc={d['w']}/{d['e']}={acc}%")

    # ── Save ────────────────────────────────────────────────────────────────
    os.makedirs("logs", exist_ok=True)
    out = "logs/backtest_tier1.json"
    with open(out, "w") as f:
        json.dump({
            "total": total,
            "done":  len(results),
            "per_market": per_mkt,
            "per_liga":   per_liga,
            "best_bet":   {"win": bb_w, "lose": bb_l, "push": bb_p, "acc": bb_a},
            "best_bet_by_market": {
                mkt: {"win": d["w"], "lose": d["l"], "push": d["p"],
                      "acc": round(d["w"]/(d["w"]+d["l"])*100) if (d["w"]+d["l"]) else 0}
                for mkt, d in bb_mkt_d.items()
            },
            "fwb_tag_distribution": tag_d,
            "results": results,
        }, f, indent=2)
    print(f"\n  Tersimpan: {out}\n{'='*78}\n")


if __name__ == "__main__":
    run()
