"""
Backtest NT matches — sample from each competition for speed.
Runs predictions via API with backtest=true, collects accuracy.
"""
import sys, time, json, logging, requests
from concurrent.futures import ThreadPoolExecutor, as_completed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger(__name__)

API = "http://localhost:8001/api"
TIMEOUT_POLL = 300  # 5 min max per match
POLL_INTERVAL = 3
MAX_WORKERS = 2

# Sample: prioritize WC + continental + recent qualifiers
# Take all WC (64), all continental (186), sample from qualifiers/NL
SAMPLE_LIMITS = {
    "FIFA World Cup":           999,   # all (64)
    "Copa America":             999,   # all (32)
    "EURO":                     999,   # all (51)
    "Africa Cup of Nations":    999,   # all (52)
    "AFC Asian Cup":            999,   # all (51)
    "UEFA WC Qualifiers":       80,    # sample
    "CONMEBOL WC Qualifiers":   80,    # sample
    "CONCACAF WC Qualifiers":   80,    # sample
    "AFC WC Qualifiers":        80,    # sample
    "CAF WC Qualifiers":        80,    # sample
    "UEFA Nations League":      60,    # sample
    "CONCACAF Nations League":  40,    # sample
}


def get_match_ids():
    """Get match IDs to backtest, most recent first."""
    from backend.models.database import get_db, Match
    db = next(get_db())

    ids = []
    for league, limit in SAMPLE_LIMITS.items():
        matches = db.query(Match.id).filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
        ).order_by(Match.match_date.desc()).limit(limit).all()
        batch = [m[0] for m in matches]
        ids.extend(batch)
        log.info(f"  {league}: {len(batch)} matches")

    log.info(f"Total: {len(ids)} matches to backtest")
    return ids


def predict_one(match_id: int) -> dict | None:
    """Submit prediction and poll for result."""
    try:
        resp = requests.post(f"{API}/predict/{match_id}?backtest=true", timeout=10)
        if resp.status_code != 200:
            return {"match_id": match_id, "error": f"HTTP {resp.status_code}"}
        task_id = resp.json().get("task_id")
        if not task_id:
            return {"match_id": match_id, "error": "no task_id"}

        # Poll
        start = time.time()
        while time.time() - start < TIMEOUT_POLL:
            time.sleep(POLL_INTERVAL)
            r = requests.get(f"{API}/predict/task/{task_id}", timeout=10)
            d = r.json()
            if d.get("status") in ("done", "completed"):
                return d.get("result", d)
            if d.get("status") == "error" or d.get("error"):
                return {"match_id": match_id, "error": d.get("error", "unknown")}
        return {"match_id": match_id, "error": "timeout"}
    except Exception as e:
        return {"match_id": match_id, "error": str(e)}


def main():
    ids = get_match_ids()

    results = []
    bb_correct = 0
    bb_total = 0
    market_stats = {}  # {market: {"correct": n, "total": n}}
    league_stats = {}  # {league: {"bb_correct": n, "bb_total": n}}
    errors = 0

    log.info(f"\nStarting backtest of {len(ids)} NT matches (workers={MAX_WORKERS})...\n")

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(predict_one, mid): mid for mid in ids}
        done_count = 0

        for future in as_completed(futures):
            done_count += 1
            mid = futures[future]
            try:
                r = future.result()
            except Exception as e:
                log.error(f"  [{done_count}/{len(ids)}] match={mid} EXCEPTION: {e}")
                errors += 1
                continue

            if not r or r.get("error"):
                err = (r or {}).get("error", "unknown")
                # Skip "already finished" silently
                if "already finished" not in str(err):
                    log.warning(f"  [{done_count}/{len(ids)}] match={mid} ERROR: {err}")
                errors += 1
                continue

            bt = r.get("backtest", {})
            league = r.get("league", "?")
            bb = r.get("best_bet", {})
            bb_conf = bb.get("confidence", 0)
            markets = bt.get("markets", {})

            # BB accuracy
            bb_mkt = bb.get("market", "")
            bb_eval = markets.get(bb_mkt, {})
            if bb_eval.get("correct") is not None:
                bb_total += 1
                if bb_eval["correct"]:
                    bb_correct += 1
                league_stats.setdefault(league, {"bb_correct": 0, "bb_total": 0})
                league_stats[league]["bb_total"] += 1
                if bb_eval["correct"]:
                    league_stats[league]["bb_correct"] += 1

            # Per-market accuracy
            for mkt, ev in markets.items():
                if ev.get("correct") is not None:
                    market_stats.setdefault(mkt, {"correct": 0, "total": 0})
                    market_stats[mkt]["total"] += 1
                    if ev["correct"]:
                        market_stats[mkt]["correct"] += 1

            results.append(r)

            if done_count % 20 == 0:
                pct = f"{bb_correct}/{bb_total} ({bb_correct/bb_total*100:.1f}%)" if bb_total else "0/0"
                log.info(f"  [{done_count}/{len(ids)}] BB so far: {pct} | errors={errors}")

    # Final report
    print(f"\n{'='*60}")
    print(f"NT BACKTEST RESULTS ({len(results)} predictions, {errors} errors)")
    print(f"{'='*60}")

    if bb_total:
        print(f"\nBest Bet: {bb_correct}/{bb_total} = {bb_correct/bb_total*100:.1f}%")
    else:
        print("\nNo BB results")

    print(f"\nPer-market accuracy:")
    for mkt in ["1x2", "over_under", "asian_handicap", "btts", "eu_handicap"]:
        s = market_stats.get(mkt, {"correct": 0, "total": 0})
        if s["total"]:
            print(f"  {mkt}: {s['correct']}/{s['total']} = {s['correct']/s['total']*100:.1f}%")

    print(f"\nPer-league BB accuracy:")
    for league, s in sorted(league_stats.items(), key=lambda x: -x[1]["bb_total"]):
        if s["bb_total"]:
            print(f"  {league}: {s['bb_correct']}/{s['bb_total']} = {s['bb_correct']/s['bb_total']*100:.1f}%")

    # Save results
    with open("logs/backtest_nt_results.json", "w") as f:
        json.dump({
            "bb_correct": bb_correct, "bb_total": bb_total,
            "market_stats": market_stats,
            "league_stats": league_stats,
            "errors": errors,
            "n_predictions": len(results),
        }, f, indent=2)
    print(f"\nResults saved to logs/backtest_nt_results.json")


if __name__ == "__main__":
    main()
