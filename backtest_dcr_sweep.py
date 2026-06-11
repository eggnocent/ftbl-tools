"""
DC-ratings PIT sweep — apakah opponent-adjusted λ mengangkat edge PIT?

Jalankan PIT arm saja (?season=PIT) dengan DC_RATINGS_WEIGHT di-set via runtime
toggle. Bandingkan vs baseline PIT w=0 (edge≥5% → +3.2pp, tak signifikan).

Usage: venv/bin/python backtest_dcr_sweep.py <weight>     (mis. 1.0 / 0.5)
"""
import sys, time
import requests

from backend.models.database import SessionLocal, Match, MatchOdds
from backend.scraper.espn import NT_COMPETITIONS
from league_pit import compute_pit_stats, inject_league_pit, clear_pit_rows
from backtest_league_pit import predict, collect, report, wilson  # reuse
from collections import defaultdict

API = "http://localhost:8001/api"
_MKT = {"spreads": "asian_handicap", "totals": "over_under", "btts": "btts"}
_NT = set(NT_COMPETITIONS)


def main():
    W = float(sys.argv[1])
    # dc_w per-request (bukan toggle global) — kebal reload server & tak bocor ke
    # predict produksi yang concurrent (audit #2)
    print(f"per-request dc_w={W}")

    db = SessionLocal()
    ids = [r2[0] for r2 in db.query(MatchOdds.match_id).join(Match, MatchOdds.match_id == Match.id)
           .filter(Match.status == 'finished', Match.home_score.isnot(None),
                   MatchOdds.market.in_(['spreads', 'totals', 'btts'])).distinct().all()]
    oms = [m for m in db.query(Match).filter(Match.id.in_(ids)).all() if m.league not in _NT and m.match_date]
    has = defaultdict(set)
    for mid, mk in db.query(MatchOdds.match_id, MatchOdds.market).filter(
            MatchOdds.match_id.in_(ids), MatchOdds.market.in_(['spreads', 'totals', 'btts'])).distinct().all():
        has[mid].add(_MKT[mk])
    oms.sort(key=lambda m: (m.league, m.match_date))
    clear_pit_rows(db)
    print(f"PIT sweep w={W}: {len(oms)} domestic odds-matches (LLM off)...")

    picks = []
    x12 = [0, 0]
    cur = None; used = skipped = 0; t0 = time.time()
    for i, m in enumerate(oms):
        key = (m.league, m.match_date.strftime("%Y-%m-%d"))
        if key != cur:
            clear_pit_rows(db)
            inject_league_pit(db, m.league, m.match_date)
            cur = key
        if not compute_pit_stats(db, m.home_team, m.league, m.match_date, 5) \
           or not compute_pit_stats(db, m.away_team, m.league, m.match_date, 5):
            skipped += 1; continue
        res = predict(m.id, "PIT", dc_w=W)
        collect(res, has[m.id], picks)
        ev1 = ((res or {}).get("backtest") or {}).get("markets", {}).get("1x2", {})
        if ev1.get("correct") is not None:
            x12[1] += 1; x12[0] += bool(ev1["correct"])
        used += 1
        if used % 100 == 0:
            print(f"  [{i+1}/{len(oms)}] used={used} picks={len(picks)} 1x2={x12[0]}/{x12[1]} ({(time.time()-t0)/60:.1f}m)")
    clear_pit_rows(db)
    print(f"\nDONE w={W}: used={used} skipped={skipped} | {(time.time()-t0)/60:.1f} min")
    p, lo, hi = wilson(x12[0], x12[1])
    print(f"1x2 accuracy: {x12[0]}/{x12[1]} = {p}% (W95 {lo}-{hi}%)")
    report(f"PIT + DC-ratings w={W}", picks)
    # per-request dc_w: tidak ada state global yang perlu di-reset


if __name__ == "__main__":
    main()
