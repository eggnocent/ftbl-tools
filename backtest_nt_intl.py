"""
Backtest 100 international (NT) matches via FLOW UTAMA (LLM ON, gpt-4o-mini).

- IDs dari logs/nt_intl_ids.json (100 match tier-rich: kedua tim punya
  xg_per_match + goals + possession; stratified tournament-weighted).
- Hit /api/predict/{id}?backtest=true&use_llm_turn1=true → Framework B penuh
  (LLM-primary 1x2 + ensemble Poisson + market_service terkalibrasi), lalu
  evaluasi vs hasil aktual. Backtest mode skip odds fetch → nol live-scrape.
- Output: log per-match (stdout + logs/backtest_nt_intl.log) + summary JSON.
"""
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    handlers=[
        logging.FileHandler("logs/backtest_nt_intl.log", mode="w"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)

API = "http://localhost:8001/api"
TIMEOUT_POLL = 600      # 10 min max/match (LLM ReAct)
POLL_INTERVAL = 3
MAX_WORKERS = 2         # = _predict_executor limit di routes.py


def predict_one(match_id: int) -> dict | None:
    try:
        resp = requests.post(
            f"{API}/predict/{match_id}?backtest=true&use_llm_turn1=true", timeout=15
        )
        if resp.status_code != 200:
            return {"match_id": match_id, "error": f"HTTP {resp.status_code}"}
        task_id = resp.json().get("task_id")
        if not task_id:
            return {"match_id": match_id, "error": "no task_id"}
        start = time.time()
        while time.time() - start < TIMEOUT_POLL:
            time.sleep(POLL_INTERVAL)
            r = requests.get(f"{API}/predict/task/{task_id}", timeout=15)
            d = r.json()
            if d.get("status") in ("done", "completed"):
                return d.get("result", d)
            if d.get("status") == "error" or d.get("error"):
                return {"match_id": match_id, "error": d.get("error", "unknown")}
        return {"match_id": match_id, "error": "timeout"}
    except Exception as e:
        return {"match_id": match_id, "error": str(e)}


def _load_meta(ids):
    """Map id → (league, home, away, scoreline) dari DB (result top-level skornya None)."""
    from backend.models.database import SessionLocal, Match
    db = SessionLocal()
    meta = {}
    for m in db.query(Match).filter(Match.id.in_(ids)).all():
        meta[m.id] = (m.league, m.home_team, m.away_team, f"{m.home_score}-{m.away_score}")
    db.close()
    return meta


def main():
    ids = json.load(open("logs/nt_intl_ids.json"))
    meta = _load_meta(ids)
    log.info(f"Loaded {len(ids)} match IDs (LLM ON, gpt-4o-mini, workers={MAX_WORKERS})")

    results = []
    bb_correct = bb_total = errors = 0
    market_stats = {}   # market → {correct, total}
    league_stats = {}   # league → {bb_correct, bb_total}
    conf_buckets = {}   # bucket → {correct, total}  (BB confidence calibration)

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(predict_one, mid): mid for mid in ids}
        done = 0
        for fut in as_completed(futures):
            done += 1
            mid = futures[fut]
            r = fut.result()

            if not r or r.get("error"):
                err = (r or {}).get("error", "unknown")
                log.warning(f"[{done:3d}/{len(ids)}] match={mid} ERROR: {err}")
                errors += 1
                continue

            mlg, mhome, maway, mscore = meta.get(mid, (r.get("league", "?"), r.get("home_team", "?"), r.get("away_team", "?"), "?-?"))
            league = r.get("league") or mlg
            home, away, scoreline = mhome, maway, mscore
            bt = r.get("backtest") or {}
            markets = bt.get("markets") or {}
            bb = r.get("best_bet") or {}
            bb_mkt = bb.get("market", "")
            bb_pick = bb.get("selection") or bb.get("pick") or bb.get("line") or ""
            bb_conf = bb.get("confidence", 0)

            # BB accuracy
            bb_eval = markets.get(bb_mkt, {})
            bb_ok = bb_eval.get("correct")
            bb_tag = "—"
            if bb_ok is not None:
                bb_total += 1
                bb_tag = "✓" if bb_ok else "✗"
                if bb_ok:
                    bb_correct += 1
                league_stats.setdefault(league, {"bb_correct": 0, "bb_total": 0})
                league_stats[league]["bb_total"] += 1
                if bb_ok:
                    league_stats[league]["bb_correct"] += 1
                # confidence calibration bucket
                b = f"{int(bb_conf*100)//5*5/100:.2f}"
                conf_buckets.setdefault(b, {"correct": 0, "total": 0})
                conf_buckets[b]["total"] += 1
                if bb_ok:
                    conf_buckets[b]["correct"] += 1

            # per-market accuracy
            for mkt, ev in markets.items():
                if ev.get("correct") is not None:
                    market_stats.setdefault(mkt, {"correct": 0, "total": 0})
                    market_stats[mkt]["total"] += 1
                    if ev["correct"]:
                        market_stats[mkt]["correct"] += 1

            x = markets.get("1x2", {})
            x_tag = "—" if x.get("correct") is None else ("✓" if x["correct"] else "✗")
            results.append(r)
            log.info(
                f"[{done:3d}/{len(ids)}] {league[:22]:22s} | {home[:15]:15s} {scoreline:>5s} {away[:15]:15s} "
                f"| BB:{bb_mkt}/{bb_pick}@{bb_conf:.2f} {bb_tag} | 1x2 {x_tag} "
                f"| run {bb_correct}/{bb_total}"
            )

    # ── Summary ───────────────────────────────────────────────────────────────
    dur = time.time() - t0
    line = "=" * 70
    log.info(f"\n{line}\nNT INTERNATIONAL BACKTEST — FLOW UTAMA (LLM ON / gpt-4o-mini)\n{line}")
    log.info(f"Predictions OK: {len(results)} | errors: {errors} | durasi: {dur/60:.1f} mnt")
    if bb_total:
        log.info(f"\nBEST BET: {bb_correct}/{bb_total} = {bb_correct/bb_total*100:.1f}%")

    log.info("\nPer-market accuracy:")
    for mkt in ["1x2", "over_under", "asian_handicap", "btts", "eu_handicap"]:
        s = market_stats.get(mkt)
        if s and s["total"]:
            log.info(f"  {mkt:16s}: {s['correct']:3d}/{s['total']:3d} = {s['correct']/s['total']*100:.1f}%")

    log.info("\nPer-competition BB accuracy:")
    for lg, s in sorted(league_stats.items(), key=lambda x: -x[1]["bb_total"]):
        if s["bb_total"]:
            log.info(f"  {lg[:26]:26s}: {s['bb_correct']:2d}/{s['bb_total']:2d} = {s['bb_correct']/s['bb_total']*100:.1f}%")

    log.info("\nBB confidence calibration (bucket → hit-rate):")
    for b in sorted(conf_buckets):
        s = conf_buckets[b]
        log.info(f"  conf~{b}: {s['correct']:2d}/{s['total']:2d} = {s['correct']/s['total']*100:.1f}%")

    summary = {
        "mode": "LLM_ON_gpt-4o-mini",
        "n_predictions": len(results),
        "errors": errors,
        "duration_min": round(dur / 60, 1),
        "bb_correct": bb_correct,
        "bb_total": bb_total,
        "bb_accuracy_pct": round(bb_correct / bb_total * 100, 1) if bb_total else None,
        "market_stats": market_stats,
        "league_stats": league_stats,
        "conf_buckets": conf_buckets,
    }
    json.dump(summary, open("logs/backtest_nt_intl_summary.json", "w"), indent=2)
    log.info("\nSummary → logs/backtest_nt_intl_summary.json | full log → logs/backtest_nt_intl.log")


if __name__ == "__main__":
    main()
