"""
League PIT vs LEAKED — paired backtest di match identik (domestik, ber-odds).

Per match (sorted by league,date): inject PIT semua tim liga as-of cutoff (cache per
league,date) → jalanin DUA predict di match yg SAMA:
  LEAKED = backtest normal (baca TeamStats agregat-musim, season=canonical)
  PIT    = ?season=PIT (baca baris PIT point-in-time)
Baris PIT & asli koeksis (filter beda season) → perbandingan paired bersih.

Kumpulkan per market (yg punya odds nyata): edge=model−implied, correct. Bucket per
edge → win% vs implied% (breakeven) + Wilson95. Jawab: apakah MvM +8pp bertahan PIT?
"""
import re, time, math
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import requests

from backend.models.database import SessionLocal, Match, MatchOdds
from backend.scraper.espn import NT_COMPETITIONS
from league_pit import compute_pit_stats, inject_league_pit, clear_pit_rows

API = "http://localhost:8001/api"
_RE = re.compile(r"model=([\d.]+)%\s*vs\s*implied=([\d.]+)%")
_MKT = {"spreads": "asian_handicap", "totals": "over_under", "btts": "btts"}
_NT = set(NT_COMPETITIONS)


def wilson(k, n, z=1.96):
    if n == 0: return (None, None, None)
    p = k / n; den = 1 + z*z/n
    c = (p + z*z/(2*n)) / den
    h = z*math.sqrt(p*(1-p)/n + z*z/(4*n*n)) / den
    return (round(p*100,1), round((c-h)*100,1), round((c+h)*100,1))


def predict(mid, season=None, dc_w=None):
    try:
        q = f"?backtest=true" + (f"&season={season}" if season else "") \
            + (f"&dc_w={dc_w}" if dc_w is not None else "")
        r = requests.post(f"{API}/predict/{mid}{q}", timeout=15)
        tid = r.json().get("task_id"); t = time.time()
        while time.time()-t < 200:
            time.sleep(1.5)
            d = requests.get(f"{API}/predict/task/{tid}", timeout=15).json()
            if d.get("status") in ("done","completed"): return d.get("result", d)
            if d.get("error"): return None
    except Exception: return None
    return None


def collect(res, has_mk, sink):
    if not res: return
    bm = (res.get("backtest") or {}).get("markets") or {}
    for mk in ("over_under","asian_handicap","btts"):
        if mk not in has_mk: continue
        ev = bm.get(mk) or {}
        if ev.get("correct") is None: continue
        m = _RE.search(ev.get("reasoning") or "")
        if not m: continue
        model, implied = float(m.group(1)), float(m.group(2))
        sink.append((mk, model-implied, implied, bool(ev["correct"])))


def report(name, picks):
    print(f"\n══ {name} ({len(picks)} picks) ══")
    print(f"{'edge bucket':12s} {'n':>5s} {'win%':>8s} {'implied%':>9s} {'realized':>9s} {'Wilson95':>14s}")
    for lo, hi in [(-99,0),(0,3),(3,5),(5,8),(8,12),(12,99)]:
        sub = [p for p in picks if lo <= p[1] < hi]
        n = len(sub)
        if not n: continue
        k = sum(1 for p in sub if p[3]); wp,wl,wh = wilson(k,n)
        imp = sum(p[2] for p in sub)/n
        print(f"[{lo:>3},{hi:>3})  {n:>5} {wp:>7}% {imp:>8.1f}% {wp-imp:>+8.1f}pp  ({wl}-{wh}%)")
    for T in (5, 8, 12):
        sub = [p for p in picks if p[1] >= T]; n=len(sub)
        if n:
            wr = sum(1 for p in sub if p[3])/n*100; imp = sum(p[2] for p in sub)/n
            k = sum(1 for p in sub if p[3]); _,wl,_ = wilson(k,n)
            print(f"  edge≥{T:>2}%: n={n:>4} win={wr:.1f}% implied={imp:.1f}% realized={wr-imp:+.1f}pp (W95 LB={wl}%)")


def main():
    db = SessionLocal()
    ids = [r[0] for r in db.query(MatchOdds.match_id).join(Match, MatchOdds.match_id==Match.id)
           .filter(Match.status=='finished', Match.home_score.isnot(None),
                   MatchOdds.market.in_(['spreads','totals','btts'])).distinct().all()]
    oms = [m for m in db.query(Match).filter(Match.id.in_(ids)).all() if m.league not in _NT and m.match_date]
    has = defaultdict(set)
    for mid, mk in db.query(MatchOdds.match_id, MatchOdds.market).filter(
            MatchOdds.match_id.in_(ids), MatchOdds.market.in_(['spreads','totals','btts'])).distinct().all():
        has[mid].add(_MKT[mk])
    oms.sort(key=lambda m: (m.league, m.match_date))
    clear_pit_rows(db)
    print(f"Domestic odds-matches: {len(oms)}. Paired LEAKED vs PIT (LLM off)...")

    leaked, pit = [], []
    cur_key = None; used = skipped = 0; t0 = time.time()
    for i, m in enumerate(oms):
        key = (m.league, m.match_date.strftime("%Y-%m-%d"))
        if key != cur_key:
            clear_pit_rows(db)
            inject_league_pit(db, m.league, m.match_date)
            cur_key = key
        # match teams butuh ≥5 prior
        if not compute_pit_stats(db, m.home_team, m.league, m.match_date, 5) \
           or not compute_pit_stats(db, m.away_team, m.league, m.match_date, 5):
            skipped += 1; continue
        collect(predict(m.id, None),  has[m.id], leaked)
        collect(predict(m.id, "PIT"), has[m.id], pit)
        used += 1
        if used % 100 == 0:
            print(f"  [{i+1}/{len(oms)}] used={used} skipped={skipped} leaked={len(leaked)} pit={len(pit)} ({(time.time()-t0)/60:.1f}m)")
    clear_pit_rows(db)
    print(f"\nDONE: used={used} skipped={skipped} | {(time.time()-t0)/60:.1f} min")
    report("LEAKED (season-aggregate)", leaked)
    report("PIT (point-in-time, goals-only)", pit)


if __name__ == "__main__":
    main()
