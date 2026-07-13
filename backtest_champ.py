"""
Backtest Championship — ALL finished matches.

Mode:
  --llm    Aktifkan LLM Turn 1 (AGREE/DISAGREE, draw detection). Lebih lambat ~40-60 menit.
  default  Tanpa LLM (Poisson-only). Cepat ~5 menit.

Fokus analisis:
  1. Per-market accuracy (O/U, AH, BTTS, 1x2)
  2. 1x2 breakdown per LLM tag (AGREE/DISAGREE/SCENARIO_D) — jika --llm
  3. O/U breakdown per λ_sum bucket
  4. Best Bet accuracy keseluruhan dan per market

Run: python -u backtest_champ.py [--batch 4] [--limit N] [--llm]
"""
import argparse
import time
import json
import threading
import requests
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed

parser = argparse.ArgumentParser()
parser.add_argument("--batch", type=int, default=None, help="Parallel workers (default: 3 no-LLM, 2 LLM)")
parser.add_argument("--limit", type=int, default=None, help="Batasi N match pertama (debug)")
parser.add_argument("--llm",   action="store_true",   help="Aktifkan LLM Turn 1")
args = parser.parse_args()

USE_LLM       = args.llm
BATCH         = args.batch or (2 if USE_LLM else 3)
API           = "http://localhost:8001/api"
POLL_INTERVAL = 2
TIMEOUT       = 300 if USE_LLM else 120  # LLM butuh lebih lama

MARKETS = ["over_under", "asian_handicap", "btts", "1x2", "eu_handicap"]
MARKET_LABELS = {
    "asian_handicap": "AH",
    "btts":           "BTTS",
    "over_under":     "O/U",
    "1x2":            "1X2",
    "eu_handicap":    "EU HDP",
}

_print_lock = threading.Lock()
def ppr(*a, **kw):
    with _print_lock:
        print(*a, **kw)


def load_match_ids() -> list[int]:
    conn = sqlite3.connect("football.db")
    cur = conn.cursor()
    cur.execute("""
        SELECT id FROM matches
        WHERE league = 'Championship'
          AND status = 'finished'
          AND home_score IS NOT NULL
          AND away_score IS NOT NULL
        ORDER BY match_date
    """)
    ids = [r[0] for r in cur.fetchall()]
    conn.close()
    return ids


def backtest_one(idx: int, total: int, mid: int) -> dict | None:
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
        llm_param = "&use_llm_turn1=true" if USE_LLM else ""
        r = requests.post(f"{API}/predict/{mid}?backtest=true{llm_param}", timeout=15)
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

            ou_md = markets.get("over_under") or {}
            ou_pred      = ou_md.get("predicted", "?")
            ou_correct   = ou_md.get("correct")
            ou_conf      = ou_md.get("confidence") or 0
            ou_model_pct = ou_md.get("model_pct") or 0
            _reasoning   = ou_md.get("reasoning") or ""

            # Parse edge dan lam_sum dari reasoning string (tersimpan di DB)
            import re
            _m_edge = re.search(r"edge=([+\-][\d.]+)%", _reasoning)
            ou_edge_val = float(_m_edge.group(1)) if _m_edge else float("nan")
            _m_lam = re.search(r"λ_sum=([\d.]+)", _reasoning)
            lam_sum = float(_m_lam.group(1)) if _m_lam else None

            # edge_floored: cek field langsung (baru) ATAU flag [FLOORED] di reasoning (fallback)
            edge_floored = bool(ou_md.get("edge_floored")) or "[FLOORED]" in _reasoning

            icon_bb = "✓" if bb_correct is True else ("✗" if bb_correct is False else "~")
            icon_ou = "✓" if ou_correct is True else ("✗" if ou_correct is False else "~")
            bb_label = MARKET_LABELS.get(bb_mkt, bb_mkt or "?")

            edge_str = f"{ou_edge_val:+.1f}%" if _m_edge else "n/a"
            ppr(
                f"[{idx:3d}/{total}] {home[:16]:16} vs {away[:16]:16} {score} | "
                f"O/U: {icon_ou} {str(ou_pred):<18} conf={int(ou_conf*100):3d}% edge={edge_str}"
                + (" [FLOORED]" if edge_floored else "")
                + f" | BB:{bb_label} {icon_bb} [{elapsed}s]",
                flush=True
            )

            return {
                "match_id":    mid,
                "match":       f"{home} vs {away}",
                "score":       score,
                "markets":     markets,
                "best_bet_market": bb_mkt,
                "bb_correct":  bb_correct,
                "ou": {
                    "predicted":   ou_pred,
                    "correct":     ou_correct,
                    "confidence":  ou_conf,
                    "edge":        ou_edge_val,
                    "model_pct":   float(ou_model_pct),
                    "lam_sum":     lam_sum,
                    "edge_floored": edge_floored,
                },
            }

        if s.get("status") == "error":
            ppr(f"[{idx:3d}/{total}] ID {mid} task error: {s.get('error')}")
            return None

    ppr(f"[{idx:3d}/{total}] ID {mid} TIMEOUT")
    return None


def run():
    ids = load_match_ids()
    if args.limit:
        ids = ids[:args.limit]
    total = len(ids)
    print(f"\n{'='*70}")
    llm_label = f"LLM ON (qwen3.5:4b)" if USE_LLM else "NO LLM"
    print(f"  BACKTEST CHAMPIONSHIP — {total} matches — {llm_label} — batch={BATCH}")
    print(f"{'='*70}\n")

    results = []
    indexed = list(enumerate(ids, 1))

    for batch_start in range(0, total, BATCH):
        batch = indexed[batch_start: batch_start + BATCH]
        with ThreadPoolExecutor(max_workers=BATCH) as ex:
            futures = {ex.submit(backtest_one, idx, total, mid): mid for idx, mid in batch}

            for fut in as_completed(futures):
                res = fut.result()
                if res:
                    results.append(res)

    # ── Per-market accuracy ──────────────────────────────────────────────────
    print(f"\n{'='*70}")
    print(f"  RINGKASAN ({len(results)}/{total} selesai)")
    print(f"{'='*70}")

    per_mkt: dict[str, dict] = {}
    for row in results:
        for mkt, md in row["markets"].items():
            if mkt not in per_mkt:
                per_mkt[mkt] = {"correct": 0, "eval": 0}
            if md.get("correct") is not None:
                per_mkt[mkt]["eval"] += 1
                if md["correct"]:
                    per_mkt[mkt]["correct"] += 1

    print(f"\n  {'Market':<20} {'Benar':>9}  {'Acc':>5}  Bar")
    print(f"  {'-'*58}")
    for mkt in MARKETS:
        d = per_mkt.get(mkt)
        if not d or d["eval"] == 0:
            print(f"  {MARKET_LABELS.get(mkt,mkt):<20} —")
            continue
        acc = round(d["correct"] / d["eval"] * 100)
        bar = "█" * (acc // 5) + "░" * (20 - acc // 5)
        print(f"  {MARKET_LABELS.get(mkt,mkt):<20} {d['correct']:4d}/{d['eval']:4d}  {acc:3d}%  {bar}")

    # ── Best Bet ─────────────────────────────────────────────────────────────
    bb_w = sum(1 for r in results if r["bb_correct"] is True)
    bb_l = sum(1 for r in results if r["bb_correct"] is False)
    bb_p = sum(1 for r in results if r["bb_correct"] is None)
    bb_e = bb_w + bb_l
    bb_a = round(bb_w / bb_e * 100) if bb_e else 0
    bb_bar = "█" * (bb_a // 5) + "░" * (20 - bb_a // 5)
    print(f"\n  {'BEST BET (1/match)':<20} {bb_w:4d}/{bb_e:4d}  {bb_a:3d}%  {bb_bar}  ({bb_p} push)")

    # Best Bet per market
    print(f"\n  BEST BET per market:")
    bb_mkt_d: dict[str, dict] = {}
    for row in results:
        mkt = row["best_bet_market"] or "unknown"
        if mkt not in bb_mkt_d:
            bb_mkt_d[mkt] = {"w": 0, "l": 0, "p": 0}
        if row["bb_correct"] is True:   bb_mkt_d[mkt]["w"] += 1
        elif row["bb_correct"] is False: bb_mkt_d[mkt]["l"] += 1
        else:                            bb_mkt_d[mkt]["p"] += 1
    for mkt, d in sorted(bb_mkt_d.items(), key=lambda x: -(x[1]["w"]+x[1]["l"])):
        ev = d["w"] + d["l"]
        ac = round(d["w"] / ev * 100) if ev else 0
        print(f"    {MARKET_LABELS.get(mkt,mkt):<10} {d['w']:3d}/{ev:3d}  {ac:3d}%  ({d['p']} push)")

    # ── O/U Deep Dive ────────────────────────────────────────────────────────
    print(f"\n{'='*70}")
    print(f"  O/U DEEP DIVE")
    print(f"{'='*70}")

    ou_rows = [r["ou"] for r in results if r.get("ou")]
    floored = [o for o in ou_rows if o["edge_floored"]]
    not_floored = [o for o in ou_rows if not o["edge_floored"]]

    def acc_str(rows):
        if not rows:
            return "n/a"
        ev  = [r for r in rows if r["correct"] is not None]
        cor = [r for r in ev if r["correct"]]
        if not ev:
            return "n/a"
        return f"{len(cor)}/{len(ev)} = {round(len(cor)/len(ev)*100)}%"

    print(f"\n  Edge floor KENA (conf capped 0.52): {len(floored)} match")
    print(f"    Akurasi O/U untuk floored picks: {acc_str(floored)}")
    print(f"  Edge floor TIDAK kena:             {len(not_floored)} match")
    print(f"    Akurasi O/U:                     {acc_str(not_floored)}")
    print(f"  Keseluruhan O/U akurasi:           {acc_str(ou_rows)}")

    def avg_edge_str(rows):
        vals = [o["edge"] for o in rows if o["edge"] is not None and not (o["edge"] != o["edge"])]
        return f"{round(sum(vals)/len(vals),1):+.1f}%" if vals else "n/a"

    # Breakdown per prediction type
    print(f"\n  O/U per tipe prediksi:")
    for pred_type in ["Under 3.5", "Over 2.5", "Under 2.5", "Over 3.5"]:
        subset = [o for o in ou_rows if str(o["predicted"]).strip() == pred_type]
        if subset:
            fl = sum(1 for o in subset if o["edge_floored"])
            print(f"    {pred_type:<12} {acc_str(subset):<18} avg_edge={avg_edge_str(subset)}  floored={fl}/{len(subset)}")

    # Breakdown per λ_sum bucket
    print(f"\n  O/U per λ_sum bucket:")
    buckets = [
        ("<2.0",    lambda x: x < 2.0),
        ("2.0-2.4", lambda x: 2.0 <= x < 2.4),
        ("2.4-2.65",lambda x: 2.4 <= x < 2.65),
        ("2.65-3.0",lambda x: 2.65 <= x < 3.0),
        ("3.0-3.5", lambda x: 3.0 <= x < 3.5),
        (">=3.5",   lambda x: x >= 3.5),
    ]
    lam_rows = [o for o in ou_rows if o["lam_sum"] is not None]
    for label, fn in buckets:
        sub = [o for o in lam_rows if fn(o["lam_sum"])]
        if not sub:
            continue
        fl_count = sum(1 for o in sub if o["edge_floored"])
        print(f"    λ_sum {label:<10} {acc_str(sub):<18} avg_edge={avg_edge_str(sub)}  floored={fl_count}/{len(sub)}")

    # ── Simpan JSON ──────────────────────────────────────────────────────────
    out = "logs/backtest_champ_llm.json" if USE_LLM else "logs/backtest_champ.json"
    try:
        import os
        os.makedirs("logs", exist_ok=True)
        ou_floored_n = sum(1 for r in results if r.get("ou", {}).get("edge_floored"))
        bb_by_mkt_out = {}
        for mkt, d in bb_mkt_d.items():
            ev = d["w"] + d["l"]
            bb_by_mkt_out[mkt] = {"win": d["w"], "lose": d["l"], "push": d["p"],
                                   "acc": round(d["w"] / ev * 100) if ev else 0}
        with open(out, "w") as f:
            json.dump({
                "total": total,
                "done":  len(results),
                "per_market": per_mkt,
                "best_bet": {"win": bb_w, "lose": bb_l, "push": bb_p, "acc": bb_a},
                "best_bet_by_market": bb_by_mkt_out,
                "ou_floored": ou_floored_n,
                "results": results,
            }, f, indent=2)
        print(f"\n  Tersimpan: {out}")
    except Exception as e:
        print(f"  JSON save error: {e}")

    print(f"\n{'='*70}\n")


if __name__ == "__main__":
    run()
