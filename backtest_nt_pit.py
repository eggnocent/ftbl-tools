"""
Backtest 100 match NT — POINT-IN-TIME (anti-leakage), flow utama LLM-on.

Beda dari backtest_nt_intl.py: sebelum tiap prediksi, inject baris sentinel
season='NT_PIT' (league=match.league) berisi stats tim yang dihitung HANYA dari
match date < kickoff (lihat nt_pit.py). `_query_team_stats` prefer baris ini.
SEKUENSIAL (1 worker) karena baris NT_PIT shared per-tim. Hapus semua NT_PIT di
akhir → baris produksi utuh.

Match dgn histori < 3 prior (salah satu tim) di-skip (insufficient_history).
Output: logs/backtest_nt_pit.log + logs/backtest_nt_pit_summary.json
"""
import json
import logging
import time

import requests

from backend.models.database import SessionLocal, Match
from nt_pit import compute_pit_stats, upsert_pit_row, clear_pit_rows

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    handlers=[logging.FileHandler("logs/backtest_nt_pit.log", mode="w"), logging.StreamHandler()],
)
log = logging.getLogger(__name__)

API = "http://localhost:8001/api"
TIMEOUT_POLL = 600
POLL_INTERVAL = 3
MIN_MATCHES = 3


def predict_one(match_id: int) -> dict | None:
    try:
        resp = requests.post(f"{API}/predict/{match_id}?backtest=true&use_llm_turn1=true", timeout=15)
        if resp.status_code != 200:
            return {"error": f"HTTP {resp.status_code}"}
        tid = resp.json().get("task_id")
        start = time.time()
        while time.time() - start < TIMEOUT_POLL:
            time.sleep(POLL_INTERVAL)
            d = requests.get(f"{API}/predict/task/{tid}", timeout=15).json()
            if d.get("status") in ("done", "completed"):
                return d.get("result", d)
            if d.get("status") == "error" or d.get("error"):
                return {"error": d.get("error", "unknown")}
        return {"error": "timeout"}
    except Exception as e:
        return {"error": str(e)}


def main():
    ids = json.load(open("logs/nt_intl_ids.json"))
    db = SessionLocal()
    meta = {m.id: m for m in db.query(Match).filter(Match.id.in_(ids)).all()}

    cleared = clear_pit_rows(db)
    log.info(f"Cleared {cleared} stale NT_PIT rows. Backtest {len(ids)} matches — POINT-IN-TIME, LLM ON (sequential)")

    bb_correct = bb_total = errors = skipped = 0
    results = []
    market_stats, league_stats, conf_buckets = {}, {}, {}

    t0 = time.time()
    done = 0
    for mid in ids:
        m = meta[mid]
        # 1. PIT stats both teams (as-of kickoff)
        hs = compute_pit_stats(db, m.home_team, m.match_date, MIN_MATCHES)
        as_ = compute_pit_stats(db, m.away_team, m.match_date, MIN_MATCHES)
        if not hs or not as_:
            skipped += 1
            why = []
            if not hs: why.append(f"{m.home_team}<{MIN_MATCHES}")
            if not as_: why.append(f"{m.away_team}<{MIN_MATCHES}")
            log.info(f"[skip] {m.league[:20]:20s} | {m.home_team[:15]:15s} vs {m.away_team[:15]:15s} | insufficient_history: {','.join(why)}")
            continue
        # 2. inject (commit) before predict
        upsert_pit_row(db, m.home_team, m.league, hs)
        upsert_pit_row(db, m.away_team, m.league, as_)

        # 3. predict via flow utama
        r = predict_one(mid)
        done += 1
        if not r or r.get("error"):
            errors += 1
            log.warning(f"[{done:3d}] match={mid} ERROR: {(r or {}).get('error')}")
            continue

        league = m.league
        bt = r.get("backtest") or {}
        markets = bt.get("markets") or {}
        bb = r.get("best_bet") or {}
        bb_mkt = bb.get("market", "")
        bb_pick = bb.get("selection") or bb.get("line") or ""
        bb_conf = bb.get("confidence", 0)
        scoreline = f"{m.home_score}-{m.away_score}"

        bb_eval = markets.get(bb_mkt, {})
        bb_ok = bb_eval.get("correct")
        bb_tag = "—"
        if bb_ok is not None:
            bb_total += 1
            bb_tag = "✓" if bb_ok else "✗"
            if bb_ok: bb_correct += 1
            league_stats.setdefault(league, {"c": 0, "t": 0})
            league_stats[league]["t"] += 1
            if bb_ok: league_stats[league]["c"] += 1
            b = f"{int(bb_conf*100)//5*5/100:.2f}"
            conf_buckets.setdefault(b, {"c": 0, "t": 0})
            conf_buckets[b]["t"] += 1
            if bb_ok: conf_buckets[b]["c"] += 1

        for mkt, ev in markets.items():
            if ev.get("correct") is not None:
                market_stats.setdefault(mkt, {"c": 0, "t": 0})
                market_stats[mkt]["t"] += 1
                if ev["correct"]: market_stats[mkt]["c"] += 1

        x = markets.get("1x2", {})
        x_tag = "—" if x.get("correct") is None else ("✓" if x["correct"] else "✗")
        results.append(r)
        log.info(
            f"[{done:3d}] {league[:20]:20s} | {m.home_team[:15]:15s} {scoreline:>5s} {m.away_team[:15]:15s} "
            f"| histPIT h={hs['matches_played']} a={as_['matches_played']} "
            f"| BB:{bb_mkt}/{bb_pick}@{bb_conf:.2f} {bb_tag} | 1x2 {x_tag} | run {bb_correct}/{bb_total}"
        )

    cleared2 = clear_pit_rows(db)
    dur = time.time() - t0

    line = "=" * 70
    log.info(f"\n{line}\nNT POINT-IN-TIME BACKTEST — FLOW UTAMA (LLM ON / anti-leakage)\n{line}")
    log.info(f"Predicted: {done} | skipped (insufficient history): {skipped} | errors: {errors} | {dur/60:.1f} mnt")
    log.info(f"Cleaned {cleared2} NT_PIT rows (produksi utuh)")
    if bb_total:
        log.info(f"\nBEST BET: {bb_correct}/{bb_total} = {bb_correct/bb_total*100:.1f}%")
    log.info("\nPer-market accuracy:")
    for mkt in ["1x2", "over_under", "asian_handicap", "btts", "eu_handicap"]:
        s = market_stats.get(mkt)
        if s and s["t"]:
            log.info(f"  {mkt:16s}: {s['c']:3d}/{s['t']:3d} = {s['c']/s['t']*100:.1f}%")
    log.info("\nPer-competition BB accuracy:")
    for lg, s in sorted(league_stats.items(), key=lambda x: -x[1]["t"]):
        if s["t"]:
            log.info(f"  {lg[:26]:26s}: {s['c']:2d}/{s['t']:2d} = {s['c']/s['t']*100:.1f}%")
    log.info("\nBB confidence calibration:")
    for b in sorted(conf_buckets):
        s = conf_buckets[b]
        log.info(f"  conf~{b}: {s['c']:2d}/{s['t']:2d} = {s['c']/s['t']*100:.1f}%")

    summary = {
        "mode": "PIT_LLM_ON_gpt-4o-mini",
        "predicted": done, "skipped_insufficient_history": skipped, "errors": errors,
        "duration_min": round(dur / 60, 1),
        "bb_correct": bb_correct, "bb_total": bb_total,
        "bb_accuracy_pct": round(bb_correct / bb_total * 100, 1) if bb_total else None,
        "market_stats": {k: {"correct": v["c"], "total": v["t"]} for k, v in market_stats.items()},
        "league_stats": {k: {"bb_correct": v["c"], "bb_total": v["t"]} for k, v in league_stats.items()},
        "conf_buckets": {k: {"correct": v["c"], "total": v["t"]} for k, v in conf_buckets.items()},
    }
    json.dump(summary, open("logs/backtest_nt_pit_summary.json", "w"), indent=2)
    log.info("\nSummary → logs/backtest_nt_pit_summary.json | log → logs/backtest_nt_pit.log")


if __name__ == "__main__":
    main()
